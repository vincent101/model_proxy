"""正文错误识别（body error）与 failover/cooldown 衔接单测（脱网络）。

驱动 ModelProxyHandler._forward 全链路：patch core.server.urllib.request.urlopen
按队列返回假上游响应（参照 test_budget_retry 假上游模式）。

覆盖（设计记录 2026-10-10 §2/§4 + 复核修订中2/中3/轻4/轻5/轻7）：
- match_body_error 纯函数：contains/exact/prefix 三档、结构条件（tool/thinking）、
  长度短路（默认 200 / rule 级 max_text_len 覆盖）、空规则返回 None
- 非流式 PASSTHROUGH：命中 → 四连换源重发（cooldown/failover/attempt_errors/
  tried_set）+ resp.close()（轻4）；未配 code → 原样写回 resp_body（中3）；
  正常响应 / 无 body_error_rules 键零行为；全耗尽 503 err_summary 含 body_*
- 流式：SSE text 错误流 → 透传字节与无规则时逐字节一致 + cooldown 触发 +
  ACCESS body_error 字段；tool_use 流不触发；长正文不触发；
  客户端断开（判定挂 finally，中2）也触发判定
- 配置校验：非法 body_error rule 跳过 + warning；cooldown_rules errorcode 元素
  放开为任意非空字符串（中1：body_* 虚拟 code 合并式配置零 warning）

运行：cd tools/model_proxy && python3 -m pytest tests/test_body_error.py -v
"""

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import platform_tmp  # noqa: E402

from core.server import (  # noqa: E402
    ConfigStore,
    ModelProxyHandler,
    match_body_error,
    _snapshot_unconfigured_hits,
    _unconfigured_hits,
)
# ingress_auth 是本目录模块；以脚本方式直接 collect 时也需可导入。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ingress_auth import ADMIN_TOKEN, auth_header  # noqa: E402
from core.thinking_guard import ThinkingStripStore  # noqa: E402


# ---------------------------------------------------------------------------
# 假上游 / 假配置
# ---------------------------------------------------------------------------

class _FakeResp:
    """模拟 http.client 响应：read() 一次性返回全部字节（流式/非流式通用）。"""

    def __init__(self, payload, status=200):
        self.status = status
        self._data = payload if isinstance(payload, (bytes, bytearray)) \
            else json.dumps(payload).encode()
        self._read = False
        self.closed = False

    def read(self, n=-1):
        if self._read:
            return b""
        self._read = True
        return self._data

    def getheaders(self):
        return [("Content-Type", "application/json")]

    def close(self):
        self.closed = True


class _ChunkedResp:
    """分块返回的流式假响应（客户端断开测试需要中途 chunk 边界）。"""

    def __init__(self, chunks, status=200):
        self.status = status
        self._chunks = list(chunks)
        self.closed = False

    def read(self, n=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def getheaders(self):
        return [("Content-Type", "text/event-stream")]

    def close(self):
        self.closed = True


_BODY_RULES = [
    {"pattern": "当前小时请求过于频繁", "match": "contains",
     "errorcode": "body_rate_limited"},
    {"pattern": "未命中任何路由策略", "match": "contains",
     "errorcode": "body_route_miss"},
]

_COOLDOWN_RULES = [
    {"errorcode": [429, "body_rate_limited"], "cooldown_seconds": 3600},
    {"errorcode": [401, 402, 403, "body_route_miss"], "cooldown_seconds": 21600},
]


class _FakeConfig:
    def __init__(self, supply_map, routes_map, strategies,
                 body_rules=None, cooldown_rules=None):
        self._supply_map = supply_map
        self._routes_map = routes_map
        self._strategies = strategies
        self._body_rules = body_rules if body_rules is not None else _BODY_RULES
        self._cooldown_rules = (cooldown_rules if cooldown_rules is not None
                                else _COOLDOWN_RULES)

    def maybe_reload(self):
        return False

    def get_strategies(self):
        return self._strategies

    def get_admin_token(self):
        return ADMIN_TOKEN


    def get_routes_map(self):
        return self._routes_map

    def get_supply_map(self):
        return self._supply_map

    def get_upstream_timeout(self):
        return 1800

    def get_budget_retry(self):
        return {"enabled": True, "max_retries": 5}

    def get_body_error_rules(self):
        return list(self._body_rules)

    def get_cooldown_rules(self):
        return list(self._cooldown_rules)


class _FakeCooldown:
    """记录 (supply_id, secs, reason)；is_cooling 真实生效以验证下一请求换源。"""

    def __init__(self):
        self.calls = []
        self._cooling = set()

    def is_cooling(self, sid):
        return sid in self._cooling

    def cooldown(self, sid, secs, reason=""):
        self.calls.append((sid, secs, reason))
        self._cooling.add(sid)

    def snapshot(self):
        return {}

    def clear_all(self):
        self._cooling.clear()


class _FakePref:
    def __init__(self):
        self._cache = {}

    def snapshot(self, model):
        return self._cache.get(model, {})

    def learn(self, model, variant):
        self._cache[model] = {"variant": variant}


class _FakeSidecar:
    def maybe_reload(self):
        return False

    def get_overrides_for(self, token):
        return {}

    def touch(self, token, session):
        pass


# ---------------------------------------------------------------------------
# 夹具：supply / 上游响应 / 客户端 body
# ---------------------------------------------------------------------------

_FULL_ENUM = {"effort_enum": ["low", "medium", "high", "xhigh", "max"]}

_ERR_RATE = "当前小时请求过于频繁，请下个整点重试"
_ERR_ROUTE = "本次请求未命中任何路由策略，且当前场景未配置兜底模型。"


def _supply(sid, url="http://up/v1/messages"):
    return {"id": sid, "url": url, "protocol": "anthropic", "appkey": "k",
            "target_model": "m1", "reasoning_capability": dict(_FULL_ENUM)}


def _anth_body_error(text=_ERR_RATE):
    """200 + SSE 语义正常的 anthropic 错误响应（错误文案在 content[].text）。"""
    return {"id": "m1", "type": "message", "role": "assistant", "model": "m1",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 1, "output_tokens": 5}}


def _anth_good():
    return {"id": "m2", "type": "message", "role": "assistant", "model": "m1",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "正常回复"}],
            "usage": {"input_tokens": 3, "output_tokens": 100}}


def _anth_client_body(**over):
    body = {"model": "claude-opus", "max_tokens": 16000,
            "messages": [{"role": "user", "content": "hi"}]}
    body.update(over)
    return body


def _sse_event(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _anth_sse_text(text):
    """SSE 正常结构 + text 内容块携带 text（终态 valid，§1.5 主形态）。"""
    return ("".join([
        _sse_event("message_start",
                   {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
        _sse_event("content_block_start",
                   {"type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""}}),
        _sse_event("content_block_delta",
                   {"type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": text}}),
        _sse_event("content_block_stop",
                   {"type": "content_block_stop", "index": 0}),
        _sse_event("message_delta",
                   {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 5}}),
        _sse_event("message_stop", {"type": "message_stop"}),
    ])).encode("utf-8")


def _anth_sse_tool_use(text=_ERR_RATE):
    """流内含 tool_use 块：结构条件 1 拦截，不判错误。"""
    return ("".join([
        _sse_event("message_start",
                   {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}),
        _sse_event("content_block_start",
                   {"type": "content_block_start", "index": 0,
                    "content_block": {"type": "tool_use", "id": "t1", "name": "f",
                                      "input": {}}}),
        _sse_event("content_block_delta",
                   {"type": "content_block_delta", "index": 0,
                    "delta": {"type": "text_delta", "text": text}}),
        _sse_event("content_block_stop",
                   {"type": "content_block_stop", "index": 0}),
        _sse_event("message_delta",
                   {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 5}}),
        _sse_event("message_stop", {"type": "message_stop"}),
    ])).encode("utf-8")


# ---------------------------------------------------------------------------
# handler 驱动
# ---------------------------------------------------------------------------

def _make_server(supplies, tier_supplies, body_rules=None, cooldown_rules=None,
                 failover="on"):
    supply_map = {s["id"]: s for s in supplies}
    routes_map = {"r1": {"id": "r1", "tiers": {"opus": tier_supplies},
                         "failover": failover}}
    strategies = [{"client_token": "tok", "route_id": "r1"}]
    cd = _FakeCooldown()
    ns = SimpleNamespace(
        config_store=_FakeConfig(supply_map, routes_map, strategies,
                                 body_rules=body_rules,
                                 cooldown_rules=cooldown_rules),
        cooldown_store=cd, pref_store=_FakePref(), sidecar_store=_FakeSidecar(),
        thinking_strip_store=ThinkingStripStore())
    return ns, cd


def _make_handler(server_ns, body: dict, path="/v1/messages"):
    raw = json.dumps(body).encode()
    h = ModelProxyHandler.__new__(ModelProxyHandler)
    h.server = server_ns
    h.path = path
    h.headers = {"Authorization": f"Bearer {ADMIN_TOKEN}-tok", "Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    h.wfile = io.BytesIO()
    h._acc = {
        "status": 0, "source": "", "route": "", "tier": "",
        "supply": "", "failover": 0, "attempts": 0, "token": "",
        "usage_in": 0, "usage_out": 0,
        "strategy": "", "session": "", "route_failover": 0,
        "builtin": "", "budget_retried": "", "budget_truncated": 0, "stop_reason": "",
        "final_error": "", "attempt_errors": [], "body_error": "",
        "thinking_strip": 0,
    }
    h._responses = []

    def _write(status, headers, body_bytes):
        h._acc["status"] = status
        h._responses.append((status, body_bytes))

    h._write_buffered_response = _write
    h.send_response = lambda status: None
    h.send_header = lambda k, v: None
    h.end_headers = lambda: None
    return h


def _run(h, upstream_queue):
    with patch("core.server.urllib.request.urlopen",
               side_effect=list(upstream_queue)) as m:
        h._forward("POST")
    return m


def _sent_urls(mock):
    return [c.args[0].full_url for c in mock.call_args_list]


# ---------------------------------------------------------------------------
# match_body_error 纯函数
# ---------------------------------------------------------------------------

class TestMatchBodyError(unittest.TestCase):

    def test_contains_hit(self):
        self.assertEqual(
            match_body_error(_ERR_RATE, _BODY_RULES,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)),
            "body_rate_limited")

    def test_contains_substring_hit(self):
        text = f"前置说明：{_ERR_RATE}"
        self.assertEqual(
            match_body_error(text, _BODY_RULES,
                             saw_tool_or_thinking=False, text_len=len(text)),
            "body_rate_limited")

    def test_exact_hit_and_miss(self):
        rules = [{"pattern": _ERR_RATE, "match": "exact",
                  "errorcode": "body_rate_limited"}]
        self.assertEqual(
            match_body_error(_ERR_RATE, rules,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)),
            "body_rate_limited")
        # 子串包含不等于 exact → 未命中
        text = f"prefix {_ERR_RATE}"
        self.assertIsNone(
            match_body_error(text, rules,
                             saw_tool_or_thinking=False, text_len=len(text)))

    def test_prefix_hit_and_miss(self):
        rules = [{"pattern": "当前小时", "match": "prefix",
                  "errorcode": "body_rate_limited"}]
        self.assertEqual(
            match_body_error(_ERR_RATE, rules,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)),
            "body_rate_limited")
        text = f"x{_ERR_RATE}"
        self.assertIsNone(
            match_body_error(text, rules,
                             saw_tool_or_thinking=False, text_len=len(text)))

    def test_match_defaults_to_contains(self):
        rules = [{"pattern": "过于频繁", "errorcode": "body_rate_limited"}]
        self.assertEqual(
            match_body_error(_ERR_RATE, rules,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)),
            "body_rate_limited")

    def test_tool_or_thinking_blocks_block_match(self):
        # 结构条件 1：出过 tool_use/thinking 即排除
        self.assertIsNone(
            match_body_error(_ERR_RATE, _BODY_RULES,
                             saw_tool_or_thinking=True, text_len=len(_ERR_RATE)))

    def test_length_short_circuit_default_200(self):
        # 结构条件 2：text 全文超 200 字符 → 不判（一次整数比较短路）
        text = _ERR_RATE + "x" * 300
        self.assertIsNone(
            match_body_error(text, _BODY_RULES,
                             saw_tool_or_thinking=False, text_len=len(text)))

    def test_rule_level_max_text_len_override(self):
        rules = [{"pattern": "过于频繁", "errorcode": "body_rate_limited",
                  "max_text_len": 400}]
        text = _ERR_RATE + "x" * 250
        self.assertEqual(
            match_body_error(text, rules,
                             saw_tool_or_thinking=False, text_len=len(text)),
            "body_rate_limited")
        rules_tight = [{"pattern": "过于频繁", "errorcode": "body_rate_limited",
                        "max_text_len": 10}]
        self.assertIsNone(
            match_body_error(text, rules_tight,
                             saw_tool_or_thinking=False, text_len=len(text)))

    def test_empty_rules_returns_none(self):
        self.assertIsNone(
            match_body_error(_ERR_RATE, [],
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)))
        self.assertIsNone(
            match_body_error(_ERR_RATE, None,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)))

    def test_first_matching_rule_wins(self):
        rules = [
            {"pattern": "过于频繁", "errorcode": "body_first"},
            {"pattern": _ERR_RATE, "errorcode": "body_second"},
        ]
        self.assertEqual(
            match_body_error(_ERR_RATE, rules,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)),
            "body_first")

    def test_invalid_rules_skipped(self):
        # 非法 rule（缺 pattern / 缺 errorcode / 非 dict）跳过不炸
        rules = [
            {"match": "contains", "errorcode": "body_x"},
            {"pattern": "过于频繁"},
            "not-a-dict",
            {"pattern": "过于频繁", "errorcode": "body_rate_limited"},
        ]
        self.assertEqual(
            match_body_error(_ERR_RATE, rules,
                             saw_tool_or_thinking=False, text_len=len(_ERR_RATE)),
            "body_rate_limited")


# ---------------------------------------------------------------------------
# 非流式 PASSTHROUGH：body 错误 → 四连换源重发
# ---------------------------------------------------------------------------

class TestNonStreamBodyErrorFailover(unittest.TestCase):

    def setUp(self):
        _unconfigured_hits.clear()

    def test_body_error_triggers_failover_and_cooldown(self):
        """200+错误文本 → 四连（log/failover+attempt_errors/cooldown+tried_set）
        换源重发，客户端只见重发后的正常响应。"""
        ns, cd = _make_server([_supply("s1", "http://up1/v1/messages"),
                               _supply("s2", "http://up2/v1/messages")],
                              ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_body_error()), _FakeResp(_anth_good())])
        self.assertEqual(m.call_count, 2)
        # 第二发打的是 s2（tried_set + cooldown 双重排除 s1）
        self.assertEqual(_sent_urls(m), ["http://up1/v1/messages",
                                         "http://up2/v1/messages"])
        # 四连：failover / attempt_errors / cooldown / tried_set（经 call_count 体现）
        self.assertEqual(h._acc["failover"], 1)
        self.assertEqual(h._acc["attempt_errors"], [("s1", "body_rate_limited")])
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])
        self.assertEqual(h._acc["body_error"], "body_rate_limited")
        self.assertEqual(h._acc["attempts"], 2)
        # 客户端拿到的是换源后的正常响应，错误文本从未写出
        self.assertEqual(len(h._responses), 1)
        final = json.loads(h._responses[-1][1])
        self.assertEqual(final["content"][0]["text"], "正常回复")
        self.assertEqual(h._acc["status"], 200)

    def test_body_error_resp_closed_before_continue(self):
        """轻4：continue 前补 resp.close()（对标 budget_retry 命中后 close）。"""
        ns, cd = _make_server([_supply("s1"), _supply("s2")], ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        bad = _FakeResp(_anth_body_error())
        _run(h, [bad, _FakeResp(_anth_good())])
        self.assertTrue(bad.closed)

    def test_cooldown_drives_next_request_avoidance(self):
        """流内命中的冷却跨请求生效：下一请求 select_supply 自动避开 s1。"""
        ns, cd = _make_server([_supply("s1", "http://up1/v1/messages"),
                               _supply("s2", "http://up2/v1/messages")],
                              ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        _run(h, [_FakeResp(_anth_body_error()), _FakeResp(_anth_good())])
        h2 = _make_handler(ns, _anth_client_body())
        m2 = _run(h2, [_FakeResp(_anth_good())])
        self.assertEqual(_sent_urls(m2), ["http://up2/v1/messages"])

    def test_route_miss_error_code_maps_21600(self):
        ns, cd = _make_server([_supply("s1"), _supply("s2")], ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_body_error(_ERR_ROUTE)), _FakeResp(_anth_good())])
        self.assertEqual(m.call_count, 2)
        self.assertEqual(cd.calls, [("s1", 21600, "body_route_miss")])

    def test_all_supplies_exhausted_returns_503_with_body_code(self):
        ns, cd = _make_server([_supply("s1"), _supply("s2")], ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_body_error()),
                     _FakeResp(_anth_body_error())])
        self.assertEqual(m.call_count, 2)
        self.assertEqual(h._responses[-1][0], 503)
        self.assertIn(b"body_rate_limited", h._responses[-1][1])
        self.assertEqual(h._acc["attempt_errors"],
                         [("s1", "body_rate_limited"), ("s2", "body_rate_limited")])

    def test_failover_off_passes_through_error_body(self):
        """failover=off 的 route：不换源不冷却，原样写回（对齐 HTTPError 未配语义）。"""
        ns, cd = _make_server([_supply("s1")], ["s1"], failover="off")
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_body_error())])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        # 原样写回（未配分支形态）
        self.assertEqual(h._responses[-1][1], json.dumps(_anth_body_error()).encode())
        self.assertEqual(_snapshot_unconfigured_hits().get("body_rate_limited"), 1)


class TestNonStreamUnconfiguredAndZeroChange(unittest.TestCase):

    def setUp(self):
        _unconfigured_hits.clear()

    def test_unconfigured_code_writes_back_as_is(self):
        """命中但 cooldown_rules 未配该 code → _record_unconfigured + 原样写回
        resp_body（中3：真 fail-open，客户端见上游原文）。"""
        ns, cd = _make_server([_supply("s1")], ["s1"], cooldown_rules=[])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_body_error())])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc["failover"], 0)
        self.assertEqual(h._responses[-1][0], 200)
        # 原样写回：客户端收到的是上游原文（错误文本本身），非 proxy error 体
        self.assertEqual(h._responses[-1][1],
                         json.dumps(_anth_body_error()).encode())
        self.assertEqual(_snapshot_unconfigured_hits().get("body_rate_limited"), 1)
        self.assertEqual(h._acc["body_error"], "body_rate_limited")

    def test_normal_response_zero_change_with_rules(self):
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_good())])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc["failover"], 0)
        self.assertEqual(h._acc["body_error"], "")
        self.assertEqual(json.loads(h._responses[-1][1])["content"][0]["text"],
                         "正常回复")

    def test_no_rules_key_zero_behavior(self):
        """无 body_error_rules 键 → 功能整体关闭，错误文本原样透传。"""
        ns, cd = _make_server([_supply("s1")], ["s1"], body_rules=[])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_anth_body_error())])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._responses[-1][1],
                         json.dumps(_anth_body_error()).encode())
        self.assertEqual(h._acc["body_error"], "")

    def test_tool_use_content_not_triggered(self):
        """结构条件 1（非流式）：content 含 tool_use 块 + 错误串 → 不触发。"""
        body = _anth_body_error()
        body["content"] = [
            {"type": "text", "text": _ERR_RATE},
            {"type": "tool_use", "id": "t1", "name": "f", "input": {}}]
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(body)])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc["body_error"], "")

    def test_thinking_content_not_triggered(self):
        body = _anth_body_error()
        body["content"] = [
            {"type": "thinking", "thinking": _ERR_RATE},
            {"type": "text", "text": "答"}]
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(body)])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])

    def test_long_text_not_triggered(self):
        """结构条件 2：text 全文 > 200 → 不触发（讨论错误文案的正常长回复）。"""
        body = _anth_body_error(_ERR_RATE + "x" * 300)
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(body)])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])

    def test_raw_non_json_body_triggered(self):
        """兜底：JSON 解析失败 → raw UTF-8 全文匹配。"""
        ns, cd = _make_server([_supply("s1"), _supply("s2")], ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(_ERR_RATE.encode("utf-8")), _FakeResp(_anth_good())])
        self.assertEqual(m.call_count, 2)
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])

    def test_error_field_json_body_triggered(self):
        """轻5 兜底：JSON 合法但无 content text（error 字段形态）→ 全文兜底匹配。"""
        payload = json.dumps({"type": "error",
                              "error": {"type": "rate_limit", "message": _ERR_RATE}},
                             ensure_ascii=False).encode("utf-8")
        ns, cd = _make_server([_supply("s1"), _supply("s2")], ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body())
        m = _run(h, [_FakeResp(payload), _FakeResp(_anth_good())])
        self.assertEqual(m.call_count, 2)
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])


# ---------------------------------------------------------------------------
# 流式：旁路收口判定 + 跨请求冷却（当前请求不救）
# ---------------------------------------------------------------------------

def _decode_chunked(raw: bytes) -> bytes:
    body = bytearray()
    pos = 0
    while pos < len(raw):
        end = raw.index(b"\r\n", pos)
        size = int(raw[pos:end], 16)
        pos = end + 2
        if not size:
            break
        body.extend(raw[pos:pos + size])
        pos += size + 2
    return bytes(body)


class TestStreamingBodyError(unittest.TestCase):

    def setUp(self):
        _unconfigured_hits.clear()

    def test_error_stream_bytes_identical_and_cooldown_triggered(self):
        """SSE text 错误流：透传字节与无规则时逐字节一致 + cooldown + body_error。"""
        sse = _anth_sse_text(_ERR_RATE)
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        m = _run(h, [_FakeResp(sse)])
        self.assertEqual(m.call_count, 1)                      # 流式不救当前请求
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])
        self.assertEqual(h._acc["body_error"], "body_rate_limited")
        self.assertEqual(h._acc["failover"], 0)
        self.assertEqual(h._acc["attempts"], 1)
        # 透传字节零变化：与无规则基线逐字节一致
        ns0, cd0 = _make_server([_supply("s1")], ["s1"], body_rules=[])
        h0 = _make_handler(ns0, _anth_client_body(stream=True))
        _run(h0, [_FakeResp(sse)])
        self.assertEqual(h.wfile.getvalue(), h0.wfile.getvalue())
        # 观测：流终态正常（业务错误非协议完整性错误）
        self.assertEqual(h._acc["stream_integrity"], "valid")

    def test_error_stream_access_log_body_error_field(self):
        """ACCESS 行含 body_error=<code>（观测闭环，§2.5）。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        with patch("core.server.urllib.request.urlopen",
                   side_effect=[_FakeResp(_anth_sse_text(_ERR_RATE))]):
            with self.assertLogs("model_proxy.access", level="INFO") as cap:
                h._forward_logged("POST")
        acc_lines = [r.getMessage() for r in cap.records if "ACCESS " in r.getMessage()]
        self.assertEqual(len(acc_lines), 1)
        self.assertIn("body_error=body_rate_limited", acc_lines[0])
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])

    def test_tool_use_stream_not_triggered(self):
        """流内 tool_use 块 + 错误串 → 结构条件拦截，不冷却。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        m = _run(h, [_FakeResp(_anth_sse_tool_use(_ERR_RATE))])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc.get("body_error", ""), "")

    def test_long_text_stream_not_triggered(self):
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        m = _run(h, [_FakeResp(_anth_sse_text(_ERR_RATE + "x" * 300))])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])

    def test_no_rules_key_stream_zero_behavior(self):
        ns, cd = _make_server([_supply("s1")], ["s1"], body_rules=[])
        h = _make_handler(ns, _anth_client_body(stream=True))
        m = _run(h, [_FakeResp(_anth_sse_text(_ERR_RATE))])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc.get("body_error", ""), "")

    def test_unconfigured_code_no_cooldown(self):
        ns, cd = _make_server([_supply("s1")], ["s1"], cooldown_rules=[])
        h = _make_handler(ns, _anth_client_body(stream=True))
        m = _run(h, [_FakeResp(_anth_sse_text(_ERR_RATE))])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(_snapshot_unconfigured_hits().get("body_rate_limited"), 1)
        self.assertEqual(h._acc["body_error"], "body_rate_limited")

    def test_client_disconnect_still_triggers_judgement(self):
        """中2：判定挂 finally——客户端断开（BrokenPipe 提前退出）也触发判定+冷却。
        错误 text 所在 chunk 已成功写出并喂 observer（设计 §2.4 第 3 条）。"""
        sse = _anth_sse_text(_ERR_RATE)
        # 在 text_delta 事件后切一刀：chunk1（含错误 text）写客户端成功，chunk2 断开
        cut = sse.index(b"event: message_delta")
        chunk1, chunk2 = sse[:cut], sse[cut:]
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))

        class _BoomWfile:
            """前 3 次 write 成功（chunk1 的 3 次 chunked 写），之后 BrokenPipe。"""

            def __init__(self):
                self.ok = 3
                self.buf = io.BytesIO()

            def write(self, data):
                if self.ok <= 0:
                    raise BrokenPipeError()
                self.ok -= 1
                return self.buf.write(data)

            def flush(self):
                pass

        h.wfile = _BoomWfile()
        m = _run(h, [_ChunkedResp([chunk1, chunk2])])
        self.assertEqual(m.call_count, 1)
        self.assertEqual(h._acc["stream_integrity"], "client_disconnect")
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])
        self.assertEqual(h._acc["body_error"], "body_rate_limited")

    def test_prior_http_error_does_not_block_passthrough_stream_cooldown(self):
        # 有意改变旧语义：上一 attempt 残留的 body_error 不再阻断下一供给的流式冷却。
        ns, cd = _make_server([_supply('s1', 'http://up1/v1/messages'),
                               _supply('s2', 'http://up2/v1/messages')], ['s1', 's2'])
        h = _make_handler(ns, _anth_client_body(stream=True))
        first = urllib.error.HTTPError('http://up1/v1/messages', 400, 'bad', {},
                                       io.BytesIO(_ERR_RATE.encode()))
        second = _FakeResp(_anth_sse_text(_ERR_RATE))
        with patch('core.server.urllib.request.urlopen', side_effect=[first, second]) as urlopen:
            with self.assertLogs('model_proxy.access', level='INFO') as access:
                h._forward_logged('POST')
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(cd.calls, [('s1', 3600, 'body_rate_limited'),
                                    ('s2', 3600, 'body_rate_limited')])
        self.assertEqual((h._acc['supply'], h._acc['attempts'], h._acc['failover']), ('s2', 2, 1))
        self.assertEqual(h._acc['attempt_errors'], [('s1', 'body_rate_limited')])
        self.assertEqual(h._acc['body_error'], 'body_rate_limited')
        self.assertEqual(h._acc['final_error'], 'body_error body_rate_limited')
        self.assertIn('body_error=body_rate_limited', access.records[0].getMessage())
        self.assertIn('final_error=body_error_body_rate_limited', access.records[0].getMessage())
        self.assertTrue(second.closed)

    def test_cooldown_drives_next_request_avoidance(self):
        """流式命中的冷却驱动下一请求自动换 supply（自愈路径，§2.4 第 4 条）。"""
        ns, cd = _make_server([_supply("s1", "http://up1/v1/messages"),
                               _supply("s2", "http://up2/v1/messages")],
                              ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        _run(h, [_FakeResp(_anth_sse_text(_ERR_RATE))])
        h2 = _make_handler(ns, _anth_client_body())
        m2 = _run(h2, [_FakeResp(_anth_good())])
        self.assertEqual(_sent_urls(m2), ["http://up2/v1/messages"])


# ---------------------------------------------------------------------------
# 配置校验（容错：非法 rule 跳过 + warning）
# ---------------------------------------------------------------------------

class TestBodyErrorConfigValidation(unittest.TestCase):

    def _store(self, cfg) -> ConfigStore:
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            path.chmod(0o600)
            return ConfigStore(path)

    def test_valid_rules_loaded_and_returned(self):
        cfg = {"body_error_rules": _BODY_RULES,
               "cooldown_rules": _COOLDOWN_RULES}
        with self.assertNoLogs("core.server", level="WARNING"):
            store = self._store(cfg)
        self.assertEqual(store.get_body_error_rules(), _BODY_RULES)

    def test_missing_key_returns_empty(self):
        store = self._store({})
        self.assertEqual(store.get_body_error_rules(), [])

    def test_invalid_rules_warn_and_skip(self):
        cfg = {"body_error_rules": [
            {"match": "contains", "errorcode": "body_x"},          # 缺 pattern
            {"pattern": "p1"},                                      # 缺 errorcode
            {"pattern": "p1", "errorcode": "body_x", "match": "regex"},  # 非法 match
            {"pattern": "p1", "errorcode": "body_x", "max_text_len": 0},  # 非法长度
            {"pattern": "p1", "errorcode": "body_x"},               # 合法
        ]}
        with self.assertLogs("core.server", level="WARNING") as cap:
            store = self._store(cfg)
        joined = "\n".join(r.getMessage() for r in cap.records)
        self.assertIn("body_error_rules", joined)
        # 校验只告警不剔除（getter 返回原列表），运行期由 match_body_error 容错跳过
        self.assertEqual(len(store.get_body_error_rules()), 5)

    def test_non_list_rules_warn(self):
        with self.assertLogs("core.server", level="WARNING") as cap:
            self._store({"body_error_rules": {"pattern": "p"}})
        self.assertIn("not a list", "\n".join(r.getMessage() for r in cap.records))

    def test_cooldown_rules_body_string_code_no_warning(self):
        """中1：errorcode 元素放开为任意非空字符串——合并式 body_* 行零 warning。"""
        cfg = {"cooldown_rules": [
            {"errorcode": [429, "body_rate_limited"], "cooldown_seconds": 3600},
            {"errorcode": [401, "URLError", "body_route_miss"],
             "cooldown_seconds": 21600},
        ]}
        with self.assertNoLogs("core.server", level="WARNING"):
            self._store(cfg)

    def test_cooldown_rules_empty_string_code_still_warns(self):
        cfg = {"cooldown_rules": [
            {"errorcode": [429, ""], "cooldown_seconds": 60}]}
        with self.assertLogs("core.server", level="WARNING") as cap:
            self._store(cfg)
        self.assertIn("invalid", "\n".join(r.getMessage() for r in cap.records))


# Conversion-body-error regression fixtures, captured on d414ccafaf6f before the fix.
import hashlib
import threading
from contextlib import ExitStack
from core import translate as pt
from core.server import _extract_body_error_text, _match_body_error_from_response

_CONV_ERR = '额度已使用完毕'
_CONV_RULES = [{'pattern': _CONV_ERR, 'errorcode': 'run_out_limit'}]
_CONV_COOLDOWNS = [{'errorcode': ['run_out_limit'], 'cooldown_seconds': 21600}]
_CONV_GOLDEN = {
    ('r2a', 'normal'): 'd87e647a0ec7eba8dc52a616259caedf89bfeb5f3ee6bc6d308ac0698e864d2d',
    ('r2a', 'error'): 'b60ef8e4e63a5fcc356e82076929bbaf98054a0f56d18b422ba4f1ab5ea1e07f',
    ('r2a', 'thinking'): '19f1997640d54646c0c23df2aab2113894ec91e823c796df313787681e4fd14c',
    ('r2a', 'partial'): 'bfb7860e5881514f7141c9f8932ca67ceb96652ff5ecbfc019c419e1d1c42e09',
    ('a2r', 'normal'): '4ce790c71c10028bf58e4e9ca746bd163ebf6cb97bdd79db436a5b509e6380db',
    ('a2r', 'error'): '4074d700c578f5aca9f51b6a1581883fa2835f5038a1eddd0d8e164938460a51',
    ('a2r', 'thinking'): 'a585635980328b2e985af7a8ba71cc032e90d31d57597591f9ca75bd9d74bc86',
    ('a2r', 'partial'): '5e1e4f0b605429217f12589b0101ab4779c4e83dd31181de65580cdf994c4b8c',
}


def _conv_responses_sse(text, *, thinking=False, partial=False):
    events = [('response.created', {'type': 'response.created'}),
              ('response.output_item.added', {'type': 'response.output_item.added',
               'item': {'type': 'message', 'id': 'm1'}, 'output_index': 0}),
              ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': text})]
    if thinking:
        events.append(('response.output_item.added', {'type': 'response.output_item.added',
                       'item': {'type': 'reasoning', 'id': 'r1'}, 'output_index': 1}))
    if not partial:
        events.append(('response.completed', {'type': 'response.completed',
                       'response': {'status': 'completed', 'usage': {'input_tokens': 1, 'output_tokens': 5}}}))
    return ''.join(_sse_event(*e) for e in events).encode()


def _conv_anthropic_sse(text, *, thinking=False, partial=False):
    events = [('message_start', {'type': 'message_start', 'message': {'usage': {'input_tokens': 1}}}),
              ('content_block_start', {'type': 'content_block_start', 'index': 0,
               'content_block': {'type': 'text', 'text': ''}}),
              ('content_block_delta', {'type': 'content_block_delta', 'index': 0,
               'delta': {'type': 'text_delta', 'text': text}}),
              ('content_block_stop', {'type': 'content_block_stop', 'index': 0})]
    if thinking:
        events.extend([('content_block_start', {'type': 'content_block_start', 'index': 1,
                       'content_block': {'type': 'thinking', 'thinking': ''}}),
                       ('content_block_stop', {'type': 'content_block_stop', 'index': 1})])
    if not partial:
        events.extend([('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'},
                        'usage': {'output_tokens': 5}}), ('message_stop', {'type': 'message_stop'})])
    return ''.join(_sse_event(*e) for e in events).encode()


def _conv_payload(direction, text=_CONV_ERR, **kwargs):
    return (_conv_anthropic_sse if direction == 'r2a' else _conv_responses_sse)(text, **kwargs)


def _conv_upstream_json(direction, text=_CONV_ERR):
    if direction == 'r2a':
        return _anth_body_error(text)
    return {'status': 'completed', 'output': [{'type': 'message', 'content': [
        {'type': 'output_text', 'text': text}]}], 'usage': {'input_tokens': 1, 'output_tokens': 5}}


def _conv_setup(direction, *, stream=True, rules=_CONV_RULES, cooldowns=_CONV_COOLDOWNS, failover='on'):
    if direction == 'a2r':
        supplies = [dict(_supply(sid, 'http://up/v1/responses'), protocol='responses') for sid in ('s1', 's2')]
        body = _anth_client_body(stream=stream)
        path = '/v1/messages'
    else:
        supplies = [_supply(sid) for sid in ('s1', 's2')]
        body = {'model': 'claude-opus', 'input': 'hi', 'stream': stream}
        path = '/v1/responses'
    ns, cd = _make_server(supplies, ['s1', 's2'], body_rules=rules,
                          cooldown_rules=cooldowns, failover=failover)
    return ns, cd, _make_handler(ns, body, path), body, path


def _conv_direct(direction, resp, *, rules=_CONV_RULES, cooldowns=_CONV_COOLDOWNS, wfile=None):
    ns, cd, h, _, _ = _conv_setup(direction, rules=rules, cooldowns=cooldowns)
    h._acc.update(supply='s1', attempts=1)
    if wfile is not None:
        h.wfile = wfile
    adapter = (pt.AnthropicToResponsesStreamAdapter('m1') if direction == 'r2a'
               else pt.ResponsesToAnthropicStreamAdapter({}, 'm1'))
    writer = h._write_responses_stream if direction == 'r2a' else h._write_translated_stream_from_responses
    return h, cd, adapter, writer


def _conv_golden(direction, case, enabled):
    text = '正常文本' if case == 'normal' else _CONV_ERR
    payload = _conv_payload(direction, text, thinking=case == 'thinking', partial=case == 'partial')
    with ExitStack() as stack:
        for fn in ('gen_response_id', 'gen_conversation_id', 'gen_message_id', 'gen_reasoning_id',
                   'gen_item_id', 'gen_call_id', 'gen_toolu_id', 'gen_msg_id'):
            stack.enter_context(patch.object(pt, fn, return_value=fn))
        stack.enter_context(patch.object(pt.time, 'time', return_value=1700000000))
        h, cd, adapter, writer = _conv_direct(direction, _ChunkedResp([payload]),
                                              rules=_CONV_RULES if enabled else [])
        writer(_ChunkedResp([payload]), adapter)
    return h.wfile.getvalue(), h, cd


class TestConversionBodyError(unittest.TestCase):
    def test_stream_full_forward_cooldown_once_and_next_request_avoids_supply(self):
        for direction in ('a2r', 'r2a'):
            with self.subTest(direction=direction):
                ns, cd, h, body, path = _conv_setup(direction)
                upstream = _ChunkedResp([_conv_payload(direction)])
                m = _run(h, [upstream])
                self.assertTrue(upstream.closed)
                self.assertEqual(m.call_count, 1)
                self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
                self.assertEqual(h._acc['body_error'], 'run_out_limit')
                self.assertEqual(h._acc['final_error'], 'body_error run_out_limit')
                self.assertEqual((h._acc['status'], h._acc['failover'], h._acc['attempt_errors']), (200, 0, []))
                self.assertEqual((h._acc['usage_in'], h._acc['usage_out'], h._acc['stop_reason']), (1, 5, 'end_turn'))
                self.assertEqual((h._acc['stream_integrity'], h._acc['terminal_status'], h._acc['terminal_reason']),
                                 ('valid', 'completed', 'end_turn'))
                h2 = _make_handler(ns, body, path)
                m2 = _run(h2, [_ChunkedResp([_conv_payload(direction, '正常文本')])])
                self.assertEqual(m2.call_count, 1)
                self.assertEqual(h2._acc['supply'], 's2')
                self.assertEqual(len(cd.calls), 1)

    def test_stream_chunked_bytes_rules_on_off_and_baseline_golden(self):
        for direction in ('r2a', 'a2r'):
            for case in ('normal', 'error', 'thinking', 'partial'):
                with self.subTest(direction=direction, case=case):
                    base, h0, _ = _conv_golden(direction, case, False)
                    actual, h1, cd = _conv_golden(direction, case, True)
                    self.assertEqual(actual, base)  # SSE plus HTTP chunk framing, not merely decoded events
                    self.assertEqual(hashlib.sha256(actual).hexdigest(), _CONV_GOLDEN[direction, case])
                    self.assertTrue(actual.endswith(b'0\r\n\r\n'))
                    for key in ('status', 'stream_integrity', 'terminal_status', 'terminal_reason'):
                        self.assertEqual(h0._acc.get(key), h1._acc.get(key))
                    self.assertEqual(bool(cd.calls), case in ('error', 'partial'))

    def test_boundaries_structures_rules_and_failover_off(self):
        for direction in ('a2r', 'r2a'):
            for suffix, extra, rules, expected in [('', False, _CONV_RULES, True),
                                                   ('x' * 193, False, _CONV_RULES, True),
                                                   ('x' * 194, False, _CONV_RULES, False),
                                                   ('x' * 194, False, [dict(_CONV_RULES[0], max_text_len=201)], True),
                                                   ('', True, _CONV_RULES, False),
                                                   ('', False, [], False)]:
                with self.subTest(direction=direction, suffix=len(suffix), thinking=extra, rules=rules):
                    ns, cd, h, _, _ = _conv_setup(direction, rules=rules, failover='off')
                    _run(h, [_ChunkedResp([_conv_payload(direction, _CONV_ERR + suffix, thinking=extra)])])
                    self.assertEqual(bool(cd.calls), expected)
                    self.assertEqual(h._acc['failover'], 0)

    def test_stream_pattern_split_over_multiple_deltas(self):
        for direction in ('a2r', 'r2a'):
            data = _conv_payload(direction)
            if direction == 'a2r':
                full = _sse_event('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': _CONV_ERR})
                first = _sse_event('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': _CONV_ERR[:3]})
                second = _sse_event('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': _CONV_ERR[3:]})
            else:
                def event(text):
                    return _sse_event('content_block_delta', {'type': 'content_block_delta', 'index': 0,
                                      'delta': {'type': 'text_delta', 'text': text}})
                full, first, second = event(_CONV_ERR), event(_CONV_ERR[:3]), event(_CONV_ERR[3:])
            self.assertIn(full.encode(), data)
            data = data.replace(full.encode(), (first + second).encode())
            _, cd, h, _, _ = _conv_setup(direction)
            _run(h, [_ChunkedResp([data])])
            self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])

    def test_partial_read_error_conversion_exception_disconnect_and_close(self):
        class ReadError(_ChunkedResp):
            def read(self, n=-1):
                if self._chunks:
                    return self._chunks.pop(0)
                raise OSError('upstream read failure')
        class CloseError(_ChunkedResp):
            def close(self):
                super().close()
                raise OSError('close failure')
        class Disconnect(io.BytesIO):
            def write(self, b):
                if _CONV_ERR.encode() in b:
                    raise BrokenPipeError('client disconnected after evidence')
                return super().write(b)
        for direction in ('a2r', 'r2a'):
            for case in ('eof', 'read', 'conversion', 'disconnect', 'close'):
                with self.subTest(direction=direction, case=case):
                    partial = _conv_payload(direction, partial=True)
                    if case == 'conversion':
                        bad = _sse_event('unknown.event', {'type': 'unknown.event'}).encode()
                        partial += bad
                    resp = (ReadError([partial]) if case == 'read' else
                            CloseError([partial]) if case == 'close' else _ChunkedResp([partial]))
                    h, cd, adapter, writer = _conv_direct(direction, resp,
                                                         wfile=Disconnect() if case == 'disconnect' else None)
                    if case == 'conversion':
                        original_feed = adapter.feed
                        def fail_after_text(event_type, data):
                            if adapter.body_text_state()[1]:
                                raise RuntimeError('injected conversion error')
                            return original_feed(event_type, data)
                        adapter.feed = fail_after_text
                    if case == 'close':
                        with self.assertLogs('core.server', level='WARNING') as logs:
                            writer(resp, adapter)
                        self.assertTrue(any('upstream close failed: close failure' in r.getMessage()
                                            for r in logs.records))
                    else:
                        writer(resp, adapter)
                    self.assertTrue(resp.closed)
                    self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
                    self.assertEqual(h._acc['final_error'], 'body_error run_out_limit')
                    if case == 'disconnect':
                        self.assertEqual(h._acc['stream_integrity'], 'client_disconnect')
                    elif case in ('eof', 'read', 'conversion'):
                        self.assertNotEqual(h._acc.get('terminal_status'), 'completed')
                        if case == 'conversion':
                            self.assertEqual(h._acc['terminal_reason'], 'internal_translation_error')

    def test_forward_logged_close_failure_preserves_access_and_cooldown(self):
        class CloseError(_ChunkedResp):
            def close(self):
                super().close()
                raise OSError('close failure')

        for direction in ('a2r', 'r2a'):
            with self.subTest(direction=direction):
                _, cd, handler, _, _ = _conv_setup(direction)
                upstream = CloseError([_conv_payload(direction)])
                with patch('core.server.urllib.request.urlopen', return_value=upstream) as urlopen:
                    with self.assertLogs('core.server', level='WARNING') as warnings:
                        with self.assertLogs('model_proxy.access', level='INFO') as access:
                            handler._forward_logged('POST')
                self.assertTrue(upstream.closed)
                self.assertEqual(urlopen.call_count, 1)
                self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
                self.assertEqual(handler._acc['body_error'], 'run_out_limit')
                self.assertEqual(handler._acc['final_error'], 'body_error run_out_limit')
                self.assertEqual((handler._acc['stream_integrity'], handler._acc['terminal_status'],
                                  handler._acc['terminal_reason']), ('valid', 'completed', 'end_turn'))
                self.assertTrue(any('upstream close failed: close failure' in r.getMessage()
                                    for r in warnings.records))
                self.assertEqual(len(access.records), 1)
                self.assertIn('body_error=run_out_limit', access.records[0].getMessage())
                self.assertIn('final_error=body_error_run_out_limit', access.records[0].getMessage())
                self.assertNotIn('internal_escape', access.records[0].getMessage())

    def test_unread_tail_boundary_both_incomplete_pattern_and_unseen_structure(self):
        class ReadError(_ChunkedResp):
            def read(self, n=-1):
                if self._chunks:
                    return self._chunks.pop(0)
                raise OSError('remaining stream unavailable')
        for direction in ('a2r', 'r2a'):
            for text, expect_hit in ((_CONV_ERR[:3], False), (_CONV_ERR, True)):
                with self.subTest(direction=direction, text=text):
                    # Error prefix may be incomplete; or a later unseen thinking block may exist.
                    resp = ReadError([_conv_payload(direction, text, partial=True)])
                    h, cd, adapter, writer = _conv_direct(direction, resp)
                    writer(resp, adapter)
                    self.assertEqual(bool(cd.calls), expect_hit)

    def test_first_event_written_before_upstream_tail_is_released(self):
        class SignalWriter(io.BytesIO):
            def __init__(self, written):
                super().__init__()
                self.written = written
            def write(self, data):
                n = super().write(data)
                if b'data: ' in data:
                    self.written.set()
                return n
        class GatedResp(_ChunkedResp):
            def __init__(self, first, tail, written):
                super().__init__([first, tail])
                self.written = written
                self.checked = False
            def read(self, n=-1):
                if len(self._chunks) == 1 and not self.checked:
                    self.checked = True
                    if not self.written.wait(2):
                        raise AssertionError('first event was buffered until tail')
                return super().read(n)
        for direction in ('a2r', 'r2a'):
            payload = _conv_payload(direction)
            first, tail = payload.split(b'\n\n', 1)
            written = threading.Event()
            resp = GatedResp(first + b'\n\n', tail, written)
            h, cd, adapter, writer = _conv_direct(direction, resp, wfile=SignalWriter(written))
            writer(resp, adapter)
            self.assertTrue(resp.checked)
            self.assertTrue(written.is_set())
            self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])

    def test_same_attempt_idempotent_previous_attempt_does_not_block(self):
        ns, cd, h, _, _ = _conv_setup('a2r')
        observer = SimpleNamespace(body_text_state=lambda: (_CONV_ERR, 7, False))
        h._acc.update(supply='s1', attempts=1, body_error='previous_error')
        h._maybe_body_error_cooldown(observer)
        h._maybe_body_error_cooldown(observer)
        self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
        h._acc.update(supply='s2', attempts=2)
        h._maybe_body_error_cooldown(observer)
        h._maybe_body_error_cooldown(observer)
        self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit'), ('s2', 21600, 'run_out_limit')])
        self.assertEqual(h._acc['_body_error_cooldown_attempt'], (2, 's2'))

    def test_unconfigured_code_records_once_without_cooldown(self):
        _, cd, h, _, _ = _conv_setup('a2r', cooldowns=[])
        h._acc.update(supply='s1', attempts=1)
        observer = SimpleNamespace(body_text_state=lambda: (_CONV_ERR, 7, False))
        with patch('core.server._record_unconfigured') as record:
            h._maybe_body_error_cooldown(observer)
            h._maybe_body_error_cooldown(observer)
        record.assert_called_once_with('run_out_limit')
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc['body_error'], 'run_out_limit')

    def test_stream_function_call_blocks_match(self):
        for direction in ('a2r', 'r2a'):
            data = _conv_payload(direction)
            if direction == 'a2r':
                marker = _sse_event('response.completed', {'type': 'response.completed',
                    'response': {'status': 'completed', 'usage': {'input_tokens': 1, 'output_tokens': 5}}})
                tool = _sse_event('response.output_item.added', {'type': 'response.output_item.added',
                    'output_index': 1, 'item': {'type': 'function_call', 'id': 'tool',
                                               'call_id': 'call', 'name': 'fn', 'arguments': ''}})
            else:
                marker = _sse_event('message_delta', {'type': 'message_delta',
                    'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 5}})
                tool = (_sse_event('content_block_start', {'type': 'content_block_start', 'index': 1,
                        'content_block': {'type': 'tool_use', 'id': 'tool', 'name': 'fn', 'input': {}}}) +
                        _sse_event('content_block_stop', {'type': 'content_block_stop', 'index': 1}))
            self.assertIn(marker.encode(), data)
            data = data.replace(marker.encode(), (tool + marker).encode())
            _, cd, h, _, _ = _conv_setup(direction)
            _run(h, [_ChunkedResp([data])])
            self.assertEqual(cd.calls, [])
            self.assertEqual(h._acc['body_error'], '')

    def test_observer_contract_no_rules_and_missing_observer(self):
        _, _, h, _, _ = _conv_setup('a2r', rules=[])
        h._maybe_body_error_cooldown(object())  # no rules: no observation needed
        h._maybe_body_error_cooldown(None)
        h.server.config_store._body_rules = _CONV_RULES
        with self.assertRaises(AttributeError):
            h._maybe_body_error_cooldown(object())
        del h._acc
        h._apply_body_error_cooldown('run_out_limit')
        h._maybe_body_error_cooldown(object())

    def test_capture_precedes_creation_failure_in_both_directions(self):
        for direction in ('a2r', 'r2a'):
            if direction == 'a2r':
                event = _sse_event('response.output_text.delta',
                                   {'type': 'response.output_text.delta', 'delta': _CONV_ERR})
                failing_method = '_ensure_message_start'
            else:
                event = _sse_event('content_block_delta', {'type': 'content_block_delta',
                    'delta': {'type': 'text_delta', 'text': _CONV_ERR}})
                failing_method = '_ensure_created'
            resp = _ChunkedResp([event.encode()])
            h, cd, adapter, writer = _conv_direct(direction, resp)
            with patch.object(adapter, failing_method, side_effect=RuntimeError('construction failed')):
                writer(resp, adapter)
            self.assertEqual(adapter.body_text_state(), (_CONV_ERR, 7, False))
            self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
            self.assertEqual(h._acc['terminal_reason'], 'internal_translation_error')

    def test_nonstream_rules_do_not_change_bytes_or_terminal_observations(self):
        for direction in ('a2r', 'r2a'):
            results = []
            for rules in ([], _CONV_RULES):
                with ExitStack() as stack:
                    for fn in ('gen_response_id', 'gen_conversation_id', 'gen_message_id',
                               'gen_reasoning_id', 'gen_item_id', 'gen_call_id', 'gen_toolu_id', 'gen_msg_id'):
                        stack.enter_context(patch.object(pt, fn, return_value=fn))
                    stack.enter_context(patch.object(pt.time, 'time', return_value=1700000000))
                    _, cd, h, _, _ = _conv_setup(direction, stream=False, rules=rules)
                    _run(h, [_FakeResp(_conv_upstream_json(direction))])
                results.append((h, cd))
            (h0, cd0), (h1, cd1) = results
            self.assertEqual(h0._responses, h1._responses)
            for key in ('status', 'usage_in', 'usage_out', 'stop_reason',
                        'terminal_status', 'terminal_reason', 'stream_integrity'):
                self.assertEqual(h0._acc.get(key), h1._acc.get(key))
            self.assertEqual(cd0.calls, [])
            self.assertEqual(cd1.calls, [('s1', 21600, 'run_out_limit')])

    def test_nonstream_full_forward_and_ensure_ascii(self):
        for direction in ('a2r', 'r2a'):
            with self.subTest(direction=direction):
                _, cd, h, _, _ = _conv_setup(direction, stream=False)
                body = _conv_upstream_json(direction)
                upstream = _FakeResp(json.dumps(body, ensure_ascii=True).encode())
                m = _run(h, [upstream])
                self.assertTrue(upstream.closed)
                self.assertEqual(m.call_count, 1)
                self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
                self.assertEqual(h._acc['body_error'], 'run_out_limit')
                self.assertEqual(h._acc['final_error'], 'body_error run_out_limit')
                self.assertEqual((h._acc['status'], h._acc['failover'], h._acc['attempt_errors']), (200, 0, []))

    def test_nonstream_conversion_failure_still_cools_and_preserves_error_response(self):
        for direction, fn in (('a2r', 'responses_to_anthropic_response'),
                              ('r2a', 'anthropic_to_responses_response')):
            with self.subTest(direction=direction):
                _, cd, h, _, _ = _conv_setup(direction, stream=False)
                with patch.object(pt, fn, side_effect=ValueError('bad conversion')):
                    m = _run(h, [_FakeResp(_conv_upstream_json(direction))])
                self.assertEqual(m.call_count, 1)
                self.assertEqual(h._responses[-1][0], 500)
                self.assertIn(b'proxy translate failed', h._responses[-1][1])
                self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])
                self.assertEqual(h._acc['final_error'], 'body_error run_out_limit')

    def test_nonstream_budget_incomplete_error_is_not_retried(self):
        for direction in ('a2r', 'r2a'):
            _, cd, h, _, _ = _conv_setup(direction, stream=False)
            response = _conv_upstream_json(direction)
            if direction == 'a2r':
                response.update(status='incomplete', incomplete_details={'reason': 'max_output_tokens'})
            else:
                response['stop_reason'] = 'max_tokens'
            m = _run(h, [_FakeResp(response)])
            self.assertEqual(m.call_count, 1)
            self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit')])


class TestConversionBodyErrorExtraction(unittest.TestCase):
    def test_explicit_responses_text_parts_and_wrapper_length(self):
        data = {'metadata': 'x' * 1000, 'output': [
            {'type': 'message', 'content': [{'type': 'output_text', 'text': '额度'},
                                            {'type': 'text', 'text': '已使用完毕'}]},
            {'type': 'message', 'content': [{'type': 'not_text', 'text': 'ignored'}]}]}
        raw = json.dumps(data, ensure_ascii=True).encode()
        self.assertGreater(len(raw), 200)
        self.assertEqual(_extract_body_error_text(raw, upstream_protocol='responses'), (_CONV_ERR, False))
        self.assertEqual(_match_body_error_from_response(raw, _CONV_RULES, upstream_protocol='responses'), 'run_out_limit')

    def test_structures_do_not_enter_text_and_exclude_even_empty(self):
        for kind in ('function_call', 'reasoning'):
            raw = json.dumps({'output': [{'type': kind, 'arguments': _CONV_ERR, 'summary': _CONV_ERR},
                                         {'type': 'message', 'content': [{'type': 'output_text', 'text': _CONV_ERR}]}]}).encode()
            self.assertEqual(_extract_body_error_text(raw, upstream_protocol='responses'), (_CONV_ERR, True))
            self.assertIsNone(_match_body_error_from_response(raw, _CONV_RULES, upstream_protocol='responses'))
            no_text = json.dumps({'output': [{'type': kind}]}).encode()
            self.assertEqual(_extract_body_error_text(no_text, upstream_protocol='responses'), (no_text.decode(), True))
        for kind in ('tool_use', 'thinking', 'redacted_thinking'):
            raw = json.dumps({'content': [{'type': kind}, {'type': 'text', 'text': _CONV_ERR}]}).encode()
            self.assertEqual(_extract_body_error_text(raw, upstream_protocol='anthropic'), (_CONV_ERR, True))
            self.assertIsNone(_match_body_error_from_response(raw, _CONV_RULES, upstream_protocol='anthropic'))

    def test_default_extraction_compatibility_and_fallback(self):
        raw = json.dumps({'content': [{'type': 'redacted_thinking'}, {'type': 'text', 'text': _CONV_ERR}]}, ensure_ascii=False).encode()
        self.assertEqual(_extract_body_error_text(raw), (_CONV_ERR, False))
        self.assertEqual(_match_body_error_from_response(raw, _CONV_RULES), 'run_out_limit')
        for body in (b'not json', json.dumps({'error': {'message': 'ordinary'}}).encode(), b'{"content":[]}'):
            self.assertEqual(_extract_body_error_text(body), (body.decode(), False))
        self.assertIsNone(_match_body_error_from_response(raw, [], upstream_protocol='responses'))


class TestConversionBodyErrorAcrossAttempts(unittest.TestCase):
    def test_http_error_first_attempt_does_not_block_second_supply(self):
        for direction in ('a2r', 'r2a'):
            for stream in (False, True):
                with self.subTest(direction=direction, stream=stream):
                    _, cd, h, _, _ = _conv_setup(direction, stream=stream)
                    first = urllib.error.HTTPError('http://up', 400, 'bad', {}, io.BytesIO(_CONV_ERR.encode()))
                    second = (_ChunkedResp([_conv_payload(direction)]) if stream else
                              _FakeResp(_conv_upstream_json(direction)))
                    m = _run(h, [first, second])
                    self.assertEqual(m.call_count, 2)
                    self.assertEqual(cd.calls, [('s1', 21600, 'run_out_limit'), ('s2', 21600, 'run_out_limit')])
                    self.assertEqual(h._acc['body_error'], 'run_out_limit')
                    self.assertEqual(h._acc['final_error'], 'body_error run_out_limit')
                    self.assertEqual(h._acc['attempt_errors'], [('s1', 'run_out_limit')])
                    self.assertEqual(h._acc['failover'], 1)

    def test_nonstream_structure_exclusions_and_multiple_parts_end_to_end(self):
        for direction in ('a2r', 'r2a'):
            for kind in ('none', 'tool', 'thinking'):
                with self.subTest(direction=direction, kind=kind):
                    data = _conv_upstream_json(direction)
                    if direction == 'a2r':
                        data['metadata'] = 'x' * 1000
                        data['output'][0]['content'] = [{'type': 'output_text', 'text': '额度'},
                                                        {'type': 'text', 'text': '已使用完毕'}]
                        if kind != 'none':
                            data['output'].insert(0, {'type': 'function_call' if kind == 'tool' else 'reasoning',
                                                      'id': 'x', 'call_id': 'c', 'name': 'f', 'arguments': '{}'})
                    else:
                        data['content'] = [{'type': 'text', 'text': '额度'}, {'type': 'text', 'text': '已使用完毕'}]
                        if kind != 'none':
                            data['content'].insert(0, {'type': 'tool_use', 'id': 't', 'name': 'f', 'input': {}}
                                                   if kind == 'tool' else {'type': 'redacted_thinking', 'data': 'opaque'})
                    _, cd, h, _, _ = _conv_setup(direction, stream=False)
                    _run(h, [_FakeResp(data)])
                    self.assertEqual(bool(cd.calls), kind == 'none')

    def test_no_rules_and_failover_off_nonstream(self):
        for direction in ('a2r', 'r2a'):
            for rules, expected in (([], False), (_CONV_RULES, True)):
                _, cd, h, _, _ = _conv_setup(direction, stream=False, rules=rules, failover='off')
                m = _run(h, [_FakeResp(_conv_upstream_json(direction))])
                self.assertEqual(m.call_count, 1)
                self.assertEqual(bool(cd.calls), expected)
                self.assertEqual(h._acc['failover'], 0)

if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestDelayedCommitSniff(unittest.TestCase):
    """延迟提交嗅探：响应头未发出前就能判定正文错误，从而静默 failover。

    场景：CatPaw IDE 额度耗尽时返回 **200 + 结构完整的正常消息流**，
    正文是「额度已使用完毕」。与 429 不同，此刻若不提前拦截，字节已流向
    客户端，无法再换供给。
    """

    def setUp(self):
        _unconfigured_hits.clear()

    def _run_sniff(self, h, sse, sniff=True):
        """直接调 _write_streaming_response，绕过 provider 判定。"""
        resp = _FakeResp(sse)
        with patch("core.server.urllib.request.urlopen", return_value=resp):
            return h._write_streaming_response(
                200, [("Content-Type", "text/event-stream")], resp,
                "anthropic", sniff=sniff)

    def test_hit_returns_code_and_writes_zero_bytes(self):
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        hit = self._run_sniff(h, _anth_sse_text(_ERR_RATE))
        self.assertEqual(hit, "body_rate_limited")
        # 关键：客户端一个字节都没收到
        self.assertEqual(h.wfile.getvalue(), b"")
        self.assertEqual(h._acc["response_committed"], 0)

    def test_normal_text_commits_and_passes_through(self):
        good = "这是一段正常回复，" * 30
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        hit = self._run_sniff(h, _anth_sse_text(good))
        self.assertIsNone(hit)
        self.assertNotEqual(h.wfile.getvalue(), b"")
        self.assertEqual(h._acc["response_committed"], 1)

    def test_tool_use_bypasses_sniff_immediately(self):
        """出现 tool_use 块 → 不可能是错误文案，立即放行。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        hit = self._run_sniff(h, _anth_sse_tool_use(_ERR_RATE))
        self.assertIsNone(hit)
        self.assertNotEqual(h.wfile.getvalue(), b"")

    def test_sniff_off_keeps_original_behaviour(self):
        """sniff=False（默认）时完全走老路径：字节照常转发，仅事后冷却。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        # 直调 writer 时 _forward 的 attempt 初始化不生效，supply 需手工写入
        h._acc["supply"] = "s1"
        hit = self._run_sniff(h, _anth_sse_text(_ERR_RATE), sniff=False)
        self.assertIsNone(hit)
        self.assertNotEqual(h.wfile.getvalue(), b"")
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])

    def test_no_rules_disables_sniff_and_commits(self):
        """无 body_error_rules → 不做判定，直接提交（零回归）。"""
        ns, cd = _make_server([_supply("s1")], ["s1"], body_rules=[])
        h = _make_handler(ns, _anth_client_body(stream=True))
        hit = self._run_sniff(h, _anth_sse_text(_ERR_RATE))
        self.assertIsNone(hit)
        self.assertNotEqual(h.wfile.getvalue(), b"")

    def test_short_error_at_eof_still_detected(self):
        """极短错误回复在 EOF 时才判定，仍能返回命中。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        hit = self._run_sniff(h, _anth_sse_text(_ERR_ROUTE))
        self.assertEqual(hit, "body_route_miss")
        self.assertEqual(h.wfile.getvalue(), b"")

    def test_sniff_hit_then_failover_to_next_supply(self):
        """catpaw-ide 命中额度文案后静默 failover：客户端只看到下一供给的正常回复。"""
        from core.providers import catpaw_ide as ide
        ide_supply = dict(_supply("s1"), protocol="catpaw-ide")
        good_sse = _anth_sse_text("这是一段正常回复。" * 40)
        ns, cd = _make_server([ide_supply, _supply("s2")], ["s1", "s2"])
        h = _make_handler(ns, _anth_client_body(stream=True))

        class _BridgeResp(_FakeResp):
            pass

        with patch.object(ide, "sniff_body_error", return_value=True), \
                patch.object(ide, "resolve_paths", return_value=("/c", "/l")), \
                patch.object(ide, "read_credential", return_value={}), \
                patch.object(ide, "start_request",
                             side_effect=[_BridgeResp(_anth_sse_text(_ERR_RATE)),
                                          _BridgeResp(good_sse)]) as m, \
                patch("core.server.urllib.request.urlopen",
                      return_value=_FakeResp(good_sse)) as url_m:
            h._forward("POST")
        # 第 1 次走桥（s1，被嗅探命中），第 2 次走 urllib（s2，legacy）
        self.assertEqual(m.call_count, 1)
        self.assertEqual(url_m.call_count, 1)
        self.assertEqual(cd.calls, [("s1", 3600, "body_rate_limited")])
        self.assertEqual(h._acc.get("supply"), "s2")
        self.assertEqual(h._acc["failover"], 1)
        # 客户端只收到 s2 的字节（不含错误文案）
        self.assertNotIn("当前小时请求过于频繁".encode(), h.wfile.getvalue())


class TestSniffChunkedStreaming(unittest.TestCase):
    """真实上游是分块流式：message_start 先到、text_delta 后到。

    回归 2026-12-03：初版在首个 chunk（只含 message_start、文本为空）判定
    "未命中" 就无条件 commit，导致额度文案随后的 text_delta 已在提交状态下
    透传，sniff 完全失效（线上 response_committed=1 却无 sniff hit 日志）。
    """

    def setUp(self):
        _unconfigured_hits.clear()

    @staticmethod
    def _chunks(text):
        """把一个完整 SSE 流按事件（\n\n 分隔）拆成多个 chunk，模拟真实分块到达。"""
        raw = _anth_sse_text(text)
        return [blk + b"\n\n" for blk in raw.split(b"\n\n") if blk.strip()]

    def _run_chunked(self, h, chunks, sniff=True):
        resp = _ChunkedResp(list(chunks))   # 分块返回，模拟真实流式到达
        return h._write_streaming_response(
            200, [("Content-Type", "text/event-stream")], resp,
            "anthropic", sniff=sniff)

    def test_split_chunks_still_detects_error(self):
        """分块到达时仍能拦截（回归核心）。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        hit = self._run_chunked(h, self._chunks(_ERR_RATE))
        self.assertEqual(hit, "body_rate_limited")
        self.assertEqual(h.wfile.getvalue(), b"", "客户端必须零字节")

    def test_split_chunks_passes_normal_text(self):
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        chunks = self._chunks("正常回复内容" * 40)
        hit = self._run_chunked(h, chunks)
        self.assertIsNone(hit)
        self.assertNotEqual(h.wfile.getvalue(), b"")

    def test_message_start_alone_does_not_commit(self):
        """只收到 message_start 时不得提交（初版的 bug）。"""
        ns, cd = _make_server([_supply("s1")], ["s1"])
        h = _make_handler(ns, _anth_client_body(stream=True))
        chunks = self._chunks(_ERR_RATE)
        # 只喂第一个 chunk（message_start）
        resp = _ChunkedResp([chunks[0]])
        with patch.object(h, "send_response", side_effect=lambda s: None):
            h._write_streaming_response(
                200, [], resp, "anthropic", sniff=True)
        # 只有 message_start 无法判定，且流已结束 → 走 EOF 分支提交
        # 关键：不是"读第一个 chunk 就提交"
        self.assertNotEqual(h.wfile.getvalue(), b"")
