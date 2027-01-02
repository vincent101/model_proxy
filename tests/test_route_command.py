"""$route in-band 命令层 + sidecar 单测（脱网络，纯标准库 unittest）。

对应设计文档 docs/designs/2026-08-04-in-band-route-command-design.md §8 验证项：
- V5  写路径无别名污染（deepcopy 生效，ConfigStore._config 不被就地改动）
- V9  fail-open 反例集（已在 test_command_match_rules.py 覆盖匹配规则本身，这里
      补覆盖端到端场景：非命令消息一律照常转发，不进入命令层）
- V10 旧式纯字符串 override 不被清理逻辑误删（人工手改 sidecar 纯字符串不被清理）
- V11 清理判据正确（6 天/8 天边界、当前 session 永不清理）
- V12 清理与变更同一次原子写（一次 $route 只产生一次 os.replace）
- V13 last_seen 不写热路径（命中 override 的普通请求只改内存，不触发写盘 IO）

运行：cd tools/model_proxy && python3 -m unittest tests.test_route_command -v
"""

import copy
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import platform_tmp  # noqa: E402

from core.commands import (  # noqa: E402
    CommandContext,
    SessionOverridesSidecar,
    extract_last_user_message_content,
    handle_route_command,
    normalize_override_entry,
)
from core.server import (  # noqa: E402
    ConfigStore,
    CooldownStore,
    ModelProxyHandler,
    SyntaxPreferenceStore,
)
from core.thinking_guard import ThinkingStripStore  # noqa: E402  # noqa: E402


def _routes_map():
    return {
        "claude": {"id": "claude", "tiers": {"opus": ["claude-opus-k0"]}},
        "nation": {"id": "nation", "tiers": {"opus": ["nation-opus-k0"]}},
        "deepseek": {"id": "deepseek", "tiers": {"opus": ["deepseek-opus-k0"]}},
    }


def _make_handler():
    h = ModelProxyHandler.__new__(ModelProxyHandler)
    h.wfile = io.BytesIO()
    h._acc = {"status": 0, "route": "", "builtin": "", "supply": ""}
    h.send_response = lambda status: None
    h.send_header = lambda k, v: None
    h.end_headers = lambda: None
    return h


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 匹配/提取辅助
# ---------------------------------------------------------------------------

class TestExtractLastUserMessageContent(unittest.TestCase):

    def test_only_last_user_message_considered(self):
        body = {
            "messages": [
                {"role": "user", "content": "$route nation"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "hello"},
            ]
        }
        self.assertEqual(extract_last_user_message_content(body), "hello")

    def test_no_messages_key(self):
        self.assertIsNone(extract_last_user_message_content({}))

    def test_messages_not_list(self):
        self.assertIsNone(extract_last_user_message_content({"messages": "x"}))

    def test_no_user_role(self):
        body = {"messages": [{"role": "assistant", "content": "x"}]}
        self.assertIsNone(extract_last_user_message_content(body))


class TestNormalizeOverrideEntry(unittest.TestCase):

    def test_legacy_string(self):
        self.assertEqual(normalize_override_entry("nation"), "nation")

    def test_new_dict(self):
        self.assertEqual(
            normalize_override_entry({"route_id": "nation", "last_seen": "x"}), "nation")

    def test_empty_string(self):
        self.assertIsNone(normalize_override_entry(""))

    def test_dict_without_route_id(self):
        self.assertIsNone(normalize_override_entry({"last_seen": "x"}))

    def test_other_type(self):
        self.assertIsNone(normalize_override_entry(123))
        self.assertIsNone(normalize_override_entry(None))


# ---------------------------------------------------------------------------
# sidecar 基础读写
# ---------------------------------------------------------------------------

class TestSidecarBasics(unittest.TestCase):

    def test_missing_file_is_empty_dict(self):
        with platform_tmp.TemporaryDirectory() as d:
            sc = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            self.assertEqual(sc.get_overrides_for("cc"), {})

    def test_corrupt_json_keeps_last_known_value(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            sc.apply_command("cc", "sess-1", "set", target_route_id="nation")
            self.assertEqual(sc.get_overrides_for("cc"), {"sess-1": "nation"})

            # 手工写入非法 JSON，模拟外部损坏
            path.write_text("{not valid json", encoding="utf-8")
            sc.maybe_reload()
            # 保留上一次成功加载的内存值，不中断
            self.assertEqual(sc.get_overrides_for("cc"), {"sess-1": "nation"})

    def test_mtime_reload_picks_up_external_valid_write(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            self.assertEqual(sc.get_overrides_for("cc"), {})
            # 外部（模拟人工）写入合法内容
            path.write_text(json.dumps({"cc": {"sess-x": {"route_id": "nation"}}}), encoding="utf-8")
            os.utime(path, (time.time() + 5, time.time() + 5))
            sc.maybe_reload()
            self.assertEqual(sc.get_overrides_for("cc"), {"sess-x": "nation"})

    def test_sidecar_file_deleted_clears_memory(self):
        """sidecar 文件被删除后，内存数据必须清空（视为 {}）。
        回归 bug：_maybe_reload_locked 在 FileNotFoundError 时直接 return，
        导致已删除的 sidecar 数据残留在内存里（曾导致 status 误报 +6）。
        """
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            # 用 apply_command 种一条记录（同时创建文件）
            sc.apply_command("cc", "sess-1", "set", target_route_id="nation")
            self.assertEqual(sc.get_overrides_for("cc"), {"sess-1": "nation"})
            self.assertTrue(path.exists())

            # 删 sidecar 文件
            path.unlink()
            # 调对外入口 maybe_reload（不是 _maybe_reload_locked）
            sc.maybe_reload()
            # 内存数据必须清空
            self.assertEqual(sc.get_overrides_for("cc"), {})

    def test_persistent_missing_file_no_repeated_clear(self):
        """文件持续不存在时，连续调 maybe_reload 不会反复清空（守卫生效）。
        _maybe_reload_locked 内的 `if self._data or self._mtime` 守卫确保
        只有"内存非空且文件消失"时才清一次，后续调用内存已空、守卫短路。
        """
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            sc.apply_command("cc", "sess-1", "set", target_route_id="nation")
            path.unlink()

            # 第一次清空
            sc.maybe_reload()
            self.assertEqual(sc.get_overrides_for("cc"), {})
            self.assertEqual(sc._mtime, 0.0)

            # 连续调多次，守卫应短路，不做无意义重置
            for _ in range(5):
                sc.maybe_reload()
            self.assertEqual(sc._data, {})
            self.assertEqual(sc._mtime, 0.0)


# ---------------------------------------------------------------------------
# 回归：apply_command 不得在外部改动 sidecar mtime 后死锁（bug 报告见
# docs/designs/2026-08-04-in-band-route-command-design.md 相关 review：
# apply_command 持锁期间调用 maybe_reload，maybe_reload 判定需要重载时会再次
# 获取同一把非可重入 Lock，导致永久阻塞）。
# ---------------------------------------------------------------------------

class TestApplyCommandNoDeadlockOnExternalMtimeBump(unittest.TestCase):

    def test_apply_command_after_external_mtime_bump_does_not_deadlock(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            sc.apply_command("cc", "sess-1", "set", target_route_id="nation")

            # 外部（模拟人工手改）改动 sidecar 文件内容并推进 mtime，制造
            # apply_command 内部 maybe_reload 判定"需要重载"的条件。
            path.write_text(
                json.dumps({"cc": {"sess-1": {"route_id": "nation"}, "sess-x": {"route_id": "claude"}}}),
                encoding="utf-8",
            )
            os.utime(path, (time.time() + 5, time.time() + 5))

            result_holder: dict = {}
            error_holder: dict = {}

            def _run():
                try:
                    result_holder["result"] = sc.apply_command(
                        "cc", "sess-1", "set", target_route_id="deepseek")
                except Exception as e:  # noqa: BLE001
                    error_holder["error"] = e

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            t.join(timeout=5)

            self.assertFalse(
                t.is_alive(),
                "apply_command 在外部改动 sidecar mtime 后死锁：线程 5 秒内未返回"
                "（maybe_reload 在已持锁状态下被 apply_command 再次调用，非可重入"
                "Lock 导致永久阻塞）",
            )
            if "error" in error_holder:
                raise error_holder["error"]
            self.assertIn("result", result_holder)
            self.assertEqual(
                sc.get_overrides_for("cc"),
                {"sess-1": "deepseek", "sess-x": "claude"},
            )


# ---------------------------------------------------------------------------
# V12：一次 $route 只产生一次 os.replace（清理与变更同一次原子写）
# ---------------------------------------------------------------------------

class TestSingleAtomicWrite(unittest.TestCase):

    def test_apply_command_triggers_exactly_one_replace(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            with patch("os.replace", wraps=os.replace) as mock_replace:
                sc.apply_command("cc", "sess-1", "set", target_route_id="nation")
                self.assertEqual(mock_replace.call_count, 1)

    def test_reset_triggers_exactly_one_replace(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            sc.apply_command("cc", "sess-1", "set", target_route_id="nation")
            with patch("os.replace", wraps=os.replace) as mock_replace:
                sc.apply_command("cc", "sess-1", "reset")
                self.assertEqual(mock_replace.call_count, 1)


# ---------------------------------------------------------------------------
# V11：清理判据正确性
# ---------------------------------------------------------------------------

class TestCleanupThreshold(unittest.TestCase):

    def _seed(self, path, entries):
        """entries: {client_token: {session_id: last_seen_iso_or_None}}"""
        data = {}
        for ct, sessions in entries.items():
            data[ct] = {}
            for sid, ls in sessions.items():
                data[ct][sid] = {"route_id": "nation", "last_seen": ls, "created": ls}
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_only_expired_beyond_7_days_removed(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            now = datetime.now(timezone.utc)
            six_days_ago = _iso(now - timedelta(days=6))
            eight_days_ago = _iso(now - timedelta(days=8))
            self._seed(path, {
                "cc": {
                    "sess-6d": six_days_ago,
                    "sess-8d": eight_days_ago,
                }
            })
            sc = SessionOverridesSidecar(path)
            # 用一个无关的当前 session 触发写操作（不是 sess-6d/sess-8d 自己）
            result = sc.apply_command("cc", "sess-current", "set", target_route_id="claude")
            cleaned_sids = {sid for _ct, sid in result["cleaned"]}
            self.assertIn("sess-8d", cleaned_sids)
            self.assertNotIn("sess-6d", cleaned_sids)
            remaining = sc.get_overrides_for("cc")
            self.assertIn("sess-6d", remaining)
            self.assertNotIn("sess-8d", remaining)

    def test_current_session_never_cleaned_even_if_expired(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            now = datetime.now(timezone.utc)
            ten_days_ago = _iso(now - timedelta(days=10))
            self._seed(path, {"cc": {"sess-old": ten_days_ago}})
            sc = SessionOverridesSidecar(path)
            # 当前操作的 session 恰好就是这个已过期的 sess-old（例如它自己重新发了 $route）
            sc.apply_command("cc", "sess-old", "set", target_route_id="claude")
            remaining = sc.get_overrides_for("cc")
            self.assertIn("sess-old", remaining)
            self.assertEqual(remaining["sess-old"], "claude")

    def test_no_last_seen_never_cleaned(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            # 手工塞入 sidecar 的旧式字符串条目（无 last_seen）
            path.write_text(json.dumps({"cc": {"sess-legacy": "nation"}}), encoding="utf-8")
            sc = SessionOverridesSidecar(path)
            result = sc.apply_command("cc", "sess-current", "set", target_route_id="claude")
            cleaned_sids = {sid for _ct, sid in result["cleaned"]}
            self.assertNotIn("sess-legacy", cleaned_sids)
            self.assertIn("sess-legacy", sc.get_overrides_for("cc"))


# ---------------------------------------------------------------------------
# V5：写路径无别名污染（deepcopy 生效，ConfigStore._config 不被就地改动）
# ---------------------------------------------------------------------------

class TestNoAliasPollution(unittest.TestCase):

    def setUp(self):
        # Synthetic config only; native Mac config security is tested separately.
        p = patch("core.server._mac_business_enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_config_store_internal_dict_untouched_after_switch(self):
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = Path(d) / "model_proxy_config.json"
            cfg = {
                "admin_token": "x",
                "supplies": [],
                "routes": [{"id": "claude", "tiers": {}}, {"id": "nation", "tiers": {}}],
                "strategies": [{
                    "client_token": "cc",
                    "route_pool": [{"route_id": "claude", "weight": 1}],
                }],
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            cfg_path.chmod(0o600)
            cs = ConfigStore(cfg_path)
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")

            # 拍一份深拷贝快照，作为"改动前"基线比对（避免依赖 cs 私有属性名之外的假设）
            before_strategies = copy.deepcopy(cs.get_strategies())

            strategy = cs.get_strategies()[0]
            routes_map = cs.get_routes_map()

            # 模拟 server.py 的读路径：读 sidecar 构造浅拷贝视图（不得改动 strategy 本身）
            overrides = sidecar.get_overrides_for(strategy.get("client_token", ""))
            view = dict(strategy)
            view_dispatch = dict(strategy.get("dispatch") or {})
            view_dispatch["session_overrides"] = overrides
            view["dispatch"] = view_dispatch
            self.assertIsNot(view, strategy)
            self.assertIsNot(view.get("dispatch"), strategy.get("dispatch"))

            # 模拟写路径：$route 切换
            ctx = CommandContext(
                arg="nation", client_token="cc", session_key="sess-b",
                strategy=strategy, routes_map=routes_map, sidecar=sidecar,
                resolved_route_id="nation",
            )
            handle_route_command(ctx)

            # ConfigStore 内部配置必须与写操作前完全一致（未被就地改动）
            after_strategies = cs.get_strategies()
            self.assertEqual(before_strategies, after_strategies)


# ---------------------------------------------------------------------------
# V13：last_seen 不写热路径（命中 override 的普通请求只改内存，不触发写盘 IO）
# ---------------------------------------------------------------------------

class TestHotPathNoDiskIO(unittest.TestCase):

    def test_touch_does_not_write_disk(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sc = SessionOverridesSidecar(path)
            self.assertFalse(path.exists())
            with patch("os.replace") as mock_replace, \
                 patch("tempfile.mkstemp") as mock_mkstemp:
                for _ in range(50):
                    sc.touch("cc", "sess-hot")
                mock_replace.assert_not_called()
                mock_mkstemp.assert_not_called()
            # 命中期间文件仍不存在（纯内存记账）
            self.assertFalse(path.exists())


# ---------------------------------------------------------------------------
# V9（端到端补充）：非命令消息一律照常转发，不进入命令层
# ---------------------------------------------------------------------------

class TestFailOpenEndToEnd(unittest.TestCase):

    def test_non_command_message_is_not_intercepted(self):
        body = {"messages": [{"role": "user", "content": "帮我看看这段代码"}]}
        content = extract_last_user_message_content(body)
        from core.commands import parse_route_command
        is_cmd, _ = parse_route_command(content)
        self.assertFalse(is_cmd)

    def test_multiline_containing_command_is_not_intercepted(self):
        body = {"messages": [{"role": "user", "content": "帮我看下\n$route nation\n这个"}]}
        content = extract_last_user_message_content(body)
        from core.commands import parse_route_command
        is_cmd, _ = parse_route_command(content)
        self.assertFalse(is_cmd)


# ---------------------------------------------------------------------------
# 命令层骨架：切换/查询/reset 的基本行为 + 合法性校验 + sidecar 读取
# ---------------------------------------------------------------------------

class TestRouteCommandHandler(unittest.TestCase):

    def _strategy(self):
        return {
            "client_token": "cc",
            "route_pool": [{"route_id": "claude", "weight": 1}],
        }

    def test_legacy_route_id_strategy_rejects_switch_no_write(self):
        """旧式单值 route_id（无 route_pool）：extract_route_candidates 不读取
        session_overrides，写入 override 不会产生任何效果，必须拒绝而非假成功。
        """
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            legacy_strategy = {"client_token": "cc", "route_id": "claude"}
            ctx = CommandContext(
                arg="nation", client_token="cc", session_key="sess-x",
                strategy=legacy_strategy, routes_map=_routes_map(), sidecar=sidecar,
            )
            result = handle_route_command(ctx)
            self.assertFalse(result.wrote)
            self.assertEqual(sidecar.get_overrides_for("cc"), {})

    def test_legacy_route_id_strategy_rejects_reset_no_write(self):
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            legacy_strategy = {"client_token": "cc", "route_id": "claude"}
            ctx = CommandContext(
                arg="reset", client_token="cc", session_key="sess-x",
                strategy=legacy_strategy, routes_map=_routes_map(), sidecar=sidecar,
            )
            result = handle_route_command(ctx)
            self.assertFalse(result.wrote)

    def test_switch_to_nonexistent_route_rejected_no_write(self):
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            ctx = CommandContext(
                arg="not-a-route", client_token="cc", session_key="sess-x",
                strategy=self._strategy(), routes_map=_routes_map(), sidecar=sidecar,
            )
            result = handle_route_command(ctx)
            self.assertFalse(result.wrote)
            self.assertIn("不存在", result.receipt_text)
            self.assertEqual(sidecar.get_overrides_for("cc"), {})

    def test_switch_allows_target_outside_route_pool(self):
        """§5.3：允许切到 route_pool 之外的 route（现网 5 条全部指向 pool 外的 nation）。"""
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            ctx = CommandContext(
                arg="deepseek", client_token="cc", session_key="sess-x",
                strategy=self._strategy(), routes_map=_routes_map(), sidecar=sidecar,
            )
            result = handle_route_command(ctx)
            self.assertTrue(result.wrote)
            self.assertEqual(sidecar.get_overrides_for("cc")["sess-x"], "deepseek")

    def test_reset_removes_sidecar_entry(self):
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            sidecar.apply_command("cc", "sess-x", "set", target_route_id="deepseek")
            ctx = CommandContext(
                arg="reset", client_token="cc", session_key="sess-x",
                strategy=self._strategy(), routes_map=_routes_map(), sidecar=sidecar,
            )
            result = handle_route_command(ctx)
            self.assertTrue(result.wrote)
            self.assertNotIn("sess-x", sidecar.get_overrides_for("cc"))

    def test_query_does_not_write(self):
        with platform_tmp.TemporaryDirectory() as d:
            path = Path(d) / "session_overrides.json"
            sidecar = SessionOverridesSidecar(path)
            ctx = CommandContext(
                arg=None, client_token="cc", session_key="sess-legacy",
                strategy=self._strategy(), routes_map=_routes_map(), sidecar=sidecar,
                resolved_route_id="claude",
            )
            result = handle_route_command(ctx)
            self.assertFalse(result.wrote)
            self.assertFalse(path.exists())  # 纯读零副作用，不触发清理/落盘

    def test_query_on_legacy_route_id_strategy_does_not_show_misleading_route(self):
        """回归：strategy 无 route_pool（旧式单值 route_id）时，即便 sidecar
        里有该 session 的残留 override 记录，查询也不能展示为"生效
        route"——extract_route_candidates 对这种 strategy 完全不读取
        session_overrides，真实生效路由永远是 strategy["route_id"]。
        """
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            sidecar.apply_command("cc", "sess-x", "set", target_route_id="nation")
            legacy_strategy = {"client_token": "cc", "route_id": "claude"}
            ctx = CommandContext(
                arg=None, client_token="cc", session_key="sess-x",
                strategy=legacy_strategy, routes_map=_routes_map(), sidecar=sidecar,
                resolved_route_id="claude",
            )
            result = handle_route_command(ctx)
            self.assertFalse(result.wrote)
            # 不能展示 "生效 route: nation"（实际转发固定打到 claude）
            self.assertNotIn("生效 route: nation", result.receipt_text)
            self.assertIn("route_pool", result.receipt_text)
            self.assertIn("claude", result.receipt_text)
            self.assertIn("不生效", result.receipt_text)

    def test_query_total_overrides_counts_sidecar_only(self):
        """sidecar 是唯一来源，总条数即 sidecar 条数。"""
        with platform_tmp.TemporaryDirectory() as d:
            sidecar = SessionOverridesSidecar(Path(d) / "session_overrides.json")
            sidecar.apply_command("cc", "sess-legacy", "set", target_route_id="deepseek")
            sidecar.apply_command("cc", "sess-other", "set", target_route_id="nation")
            ctx = CommandContext(
                arg=None, client_token="cc", session_key="sess-legacy",
                strategy=self._strategy(), routes_map=_routes_map(), sidecar=sidecar,
                resolved_route_id="claude",
            )
            result = handle_route_command(ctx)
            self.assertIn("总条数: 2", result.receipt_text)


# ---------------------------------------------------------------------------
# 端到端：经真实 ModelProxyHandler._forward 拦截点（不打网络，纯本地）
# ---------------------------------------------------------------------------

class _FakeServer:
    pass


def _make_forward_handler(cfg_path, sidecar_path):
    h = ModelProxyHandler.__new__(ModelProxyHandler)
    h.send_response = lambda status: None
    h.send_header = lambda k, v: None
    h.end_headers = lambda: None
    fs = _FakeServer()
    fs.config_store = ConfigStore(cfg_path)
    fs.cooldown_store = CooldownStore()
    fs.pref_store = SyntaxPreferenceStore()
    fs.thinking_strip_store = ThinkingStripStore()
    fs.sidecar_store = SessionOverridesSidecar(sidecar_path)
    h.server = fs
    return h


def _send(h, text, session_id, stream=False):
    body = json.dumps({
        "model": "claude-sonnet",
        "stream": stream,
        "metadata": {"user_id": json.dumps({"session_id": session_id})},
        "messages": [{"role": "user", "content": text}],
    }).encode()
    h.wfile = io.BytesIO()
    h.headers = {"Content-Length": str(len(body)), "Authorization": "Bearer x-cc"}
    h.rfile = io.BytesIO(body)
    h.path = "/v1/messages"
    h._acc = {
        "status": 0, "source": "", "route": "", "tier": "", "supply": "",
        "failover": 0, "attempts": 0, "token": "", "usage_in": 0, "usage_out": 0,
        "strategy": "", "session": "", "route_failover": 0, "builtin": "",
        "final_error": "", "attempt_errors": [],
        "thinking_strip": 0,
    }
    h._forward("POST")
    return h._acc, h.wfile.getvalue()


class TestForwardInterceptEndToEnd(unittest.TestCase):

    def setUp(self):
        p = patch("core.server._mac_business_enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        # 隔离真实 HOME 与 vault：$route 回执会读 ~/.claude/sessions 注册表和
        # .claudian/sessions 会话标题，统一 patch 到临时空目录（未命中 → 回执
        # 仅附 uuid8，输出确定性；真实 vault 恰有同 UUID conv 会污染断言）。
        self._sessions_td = platform_tmp.TemporaryDirectory()
        sessions_dir = Path(self._sessions_td.name) / "sessions"
        sessions_dir.mkdir()
        self._sessions_dir = sessions_dir
        self._identity_patcher = patch(
            "core.session_identity.DEFAULT_SESSIONS_DIR", sessions_dir)
        self._identity_patcher.start()
        self._codex_identity_patcher = patch(
            "core.session_identity.DEFAULT_CODEX_SESSIONS_DIR",
            Path(self._sessions_td.name) / "codex-sessions")
        self._codex_identity_patcher.start()
        self.addCleanup(self._codex_identity_patcher.stop)
        self._claudian_patcher = patch(
            "core.claudian_titles.DEFAULT_CLAUDIAN_SESSIONS_DIR", sessions_dir)
        self._claudian_patcher.start()
        self.addCleanup(self._identity_patcher.stop)
        self.addCleanup(self._claudian_patcher.stop)
        self.addCleanup(self._sessions_td.cleanup)

    def _write_session_registry(self, sid, name):
        """向隔离的注册表目录写一个 session 快照。"""
        p = self._sessions_dir / "777.json"
        p.write_text(json.dumps({
            "pid": 777, "sessionId": sid, "name": name,
            "procStart": "Mon Aug 24 10:00:00 2026",
            "startedAt": 1787500000000,
        }), encoding="utf-8")

    def _write_cfg(self, d):
        cfg_path = Path(d) / "model_proxy_config.json"
        cfg = {
            "admin_token": "x",
            "supplies": [],
            "routes": [{"id": "claude", "tiers": {}}, {"id": "nation", "tiers": {}}],
            "strategies": [{
                "client_token": "cc",
                "route_pool": [{"route_id": "claude", "weight": 1}],
            }],
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        cfg_path.chmod(0o600)
        return cfg_path

    def test_switch_query_reset_query_roundtrip(self):
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            sid = "sess-e2e-1"

            acc, _ = _send(h, "$route nation", sid)
            self.assertEqual(acc["status"], 200)
            self.assertEqual(acc["builtin"], "route")
            self.assertEqual(acc["route"], "nation")
            self.assertEqual(acc["supply"], "(builtin)")

            acc, _ = _send(h, "$route", sid)
            self.assertEqual(acc["route"], "nation")

            acc, _ = _send(h, "$route reset", sid)
            self.assertEqual(acc["route"], "claude")  # 落回 route_pool 首项

            acc, _ = _send(h, "$route", sid)
            self.assertEqual(acc["route"], "claude")

            self.assertEqual(h.server.sidecar_store.get_overrides_for("cc"), {})

    def test_unknown_keeps_b_on_real_forward_reload_path(self):
        from tests.test_route_sidecar_unknown import FakeSecureIO

        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            io_backend = FakeSecureIO()
            h.server.sidecar_store = SessionOverridesSidecar(sidecar_path, secure_io=io_backend)
            sid = "sess-e2e-unknown"
            acc, _ = _send(h, "$route claude", sid)
            self.assertEqual(acc["route"], "claude")
            io_backend.mode = "unknown_after"
            acc, raw = _send(h, "$route nation", sid)
            self.assertEqual(acc["route"], "claude")
            self.assertIn("结果未知", raw.decode("utf-8"))
            self.assertEqual(json.loads(sidecar_path.read_text())["cc"][sid]["route_id"], "nation")
            acc, _ = _send(h, "ordinary request", sid)
            self.assertEqual(acc["route"], "claude")
            acc, _ = _send(h, "$route", sid)
            self.assertEqual(acc["route"], "claude")
            self.assertTrue(h.server.sidecar_store.recover())
            acc, _ = _send(h, "$route", sid)
            self.assertEqual(acc["route"], "nation")

    def test_stream_response_event_sequence(self):
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            acc, raw = _send(h, "$route nation", "sess-e2e-stream", stream=True)
            self.assertEqual(acc["status"], 200)
            text = raw.decode("utf-8", "replace")
            for etype in ("message_start", "ping", "content_block_start",
                          "content_block_delta", "content_block_stop",
                          "message_delta", "message_stop"):
                self.assertIn(f"event: {etype}", text)
            self.assertTrue(raw.endswith(b"0\r\n\r\n"))

    def test_non_command_message_forwards_normally_and_gets_401_without_supply(self):
        """fail-open 端到端：非指令消息不进入命令层，走原有转发逻辑
        （本例因 supplies 为空，最终应表现为原有的路由/供给错误，而不是命令回执）。
        """
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            acc, _ = _send(h, "帮我看看这段代码", "sess-e2e-normal")
            self.assertEqual(acc["builtin"], "")
            self.assertNotEqual(acc["status"], 0)


class TestRouteReceiptSessionIdentity(unittest.TestCase):
    """$route 回执首行身份内嵌（server 层统一替换，commands.py 不读注册表）。

    形态：注册表命中 → 各行 `session <uuid8>` 升级为 `session <name · uuid8>`；
    未命中 → 保持 uuid8 原样；无 session → 不替换。
    """

    def setUp(self):
        p = patch("core.server._mac_business_enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        # 同 TestForwardInterceptEndToEnd：隔离真实 HOME 与 vault 的两个外部
        # 状态源，回执输出确定性（真实 vault 恰有同 UUID conv 会污染断言）。
        self._sessions_td = platform_tmp.TemporaryDirectory()
        sessions_dir = Path(self._sessions_td.name) / "sessions"
        sessions_dir.mkdir()
        self._sessions_dir = sessions_dir
        self._identity_patcher = patch(
            "core.session_identity.DEFAULT_SESSIONS_DIR", sessions_dir)
        self._identity_patcher.start()
        self._codex_identity_patcher = patch(
            "core.session_identity.DEFAULT_CODEX_SESSIONS_DIR",
            Path(self._sessions_td.name) / "codex-sessions")
        self._codex_identity_patcher.start()
        self.addCleanup(self._codex_identity_patcher.stop)
        self._claudian_patcher = patch(
            "core.claudian_titles.DEFAULT_CLAUDIAN_SESSIONS_DIR", sessions_dir)
        self._claudian_patcher.start()
        self.addCleanup(self._identity_patcher.stop)
        self.addCleanup(self._claudian_patcher.stop)
        self.addCleanup(self._sessions_td.cleanup)

    def _write_cfg(self, d):
        cfg_path = Path(d) / "model_proxy_config.json"
        cfg = {
            "admin_token": "x",
            "supplies": [],
            "routes": [{"id": "claude", "tiers": {}}, {"id": "nation", "tiers": {}}],
            "strategies": [{
                "client_token": "cc",
                "route_pool": [{"route_id": "claude", "weight": 1}],
            }],
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        cfg_path.chmod(0o600)
        return cfg_path

    def _write_session_registry(self, sid, name):
        (self._sessions_dir / "777.json").write_text(json.dumps({
            "pid": 777, "sessionId": sid, "name": name,
            "procStart": "Mon Aug 24 10:00:00 2026",
            "startedAt": 1787500000000,
        }), encoding="utf-8")

    def _receipt_text(self, raw: bytes) -> str:
        resp = json.loads(raw.decode("utf-8"))
        return resp["content"][0]["text"]

    def test_receipt_identity_hit(self):
        """注册表命中 → 首行 `当前 session name · uuid8 生效 route:`。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
            self._write_session_registry(sid, "notevault-9")
            _, raw = _send(h, "$route", sid)
        text = self._receipt_text(raw)
        self.assertIn("当前 session notevault-9 · b6ceb46d 生效 route:", text)
        self.assertNotIn("session 身份:", text)

    def test_receipt_identity_hit_on_switch(self):
        """写命令（切换）回执同样首行内嵌身份。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
            self._write_session_registry(sid, "notevault-9")
            _, raw = _send(h, "$route nation", sid)
        text = self._receipt_text(raw)
        self.assertIn("session notevault-9 · b6ceb46d", text)
        self.assertNotIn("session 身份:", text)

    def test_receipt_identity_miss_shows_uuid8_only(self):
        """注册表未命中 → 回执保持 uuid8，不带 name 与 ·。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            _, raw = _send(h, "$route", "sess-e2e-miss")
        text = self._receipt_text(raw)
        self.assertIn("当前 session sess-e2e", text)
        self.assertNotIn("·", text)

    def test_receipt_no_session_no_identity_line(self):
        """无 session（session_key 为空）→ 不附身份行。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            h = _make_forward_handler(cfg_path, Path(d) / "session_overrides.json")
            h.wfile = io.BytesIO()
            h._acc = {"status": 0, "route": "", "builtin": "", "supply": ""}
            strategy = {"client_token": "cc",
                        "route_pool": [{"route_id": "claude", "weight": 1}]}
            h._handle_builtin_command(
                None, "cc", None, strategy,
                {"claude": {"id": "claude", "tiers": {}}},
                h.server.sidecar_store, "claude-sonnet", {})
        text = self._receipt_text(h.wfile.getvalue())
        self.assertNotIn("session 身份", text)


class TestRouteReceiptClaudianTitle(unittest.TestCase):
    """$route 回执优先使用 Claudian 标题，缺失时回退原生名称。"""

    def setUp(self):
        p = patch("core.server._mac_business_enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        self._sessions_td = platform_tmp.TemporaryDirectory()
        sessions_dir = Path(self._sessions_td.name) / "sessions"
        sessions_dir.mkdir()
        self._sessions_dir = sessions_dir
        self._titles_dir = Path(self._sessions_td.name) / "titles"
        self._titles_dir.mkdir()
        self._identity_patcher = patch(
            "core.session_identity.DEFAULT_SESSIONS_DIR", sessions_dir)
        self._identity_patcher.start()
        self._codex_identity_patcher = patch(
            "core.session_identity.DEFAULT_CODEX_SESSIONS_DIR",
            Path(self._sessions_td.name) / "codex-sessions")
        self._codex_identity_patcher.start()
        self.addCleanup(self._codex_identity_patcher.stop)
        self._claudian_patcher = patch(
            "core.claudian_titles.DEFAULT_CLAUDIAN_SESSIONS_DIR", self._titles_dir)
        self._claudian_patcher.start()
        self.addCleanup(self._identity_patcher.stop)
        self.addCleanup(self._claudian_patcher.stop)
        self.addCleanup(self._sessions_td.cleanup)

    def _write_cfg(self, d):
        cfg_path = Path(d) / "model_proxy_config.json"
        cfg = {
            "admin_token": "x",
            "supplies": [],
            "routes": [{"id": "claude", "tiers": {}}, {"id": "nation", "tiers": {}}],
            "strategies": [{
                "client_token": "cc",
                "route_pool": [{"route_id": "claude", "weight": 1}],
            }],
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        cfg_path.chmod(0o600)
        return cfg_path

    def _write_session_registry(self, sid, name):
        (self._sessions_dir / "777.json").write_text(json.dumps({
            "pid": 777, "sessionId": sid, "name": name,
            "procStart": "Mon Aug 24 10:00:00 2026",
            "startedAt": 1787500000000,
        }), encoding="utf-8")

    def _write_claudian_meta(self, sid, title):
        """写 conv-*.meta.json（键序/缩进仿 claudian toSessionMetadata 序列化）。"""
        meta = {
            "id": "conv-1776259022755-oiaafac3i",
            "providerId": "claude",
            "title": title,
            "titleGenerationStatus": "success",
            "createdAt": 1776259022756,
            "updatedAt": 1776649791897,
            "sessionId": sid,
        }
        (self._titles_dir / "conv-e2e.meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    def _receipt_text(self, raw: bytes) -> str:
        resp = json.loads(raw.decode("utf-8"))
        return resp["content"][0]["text"]

    def test_receipt_registry_and_title_both_hit(self):
        """① 双命中时只展示 Claudian 标题与短 ID。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
            self._write_session_registry(sid, "notevault-9")
            self._write_claudian_meta(sid, "quant策略架构Agent")
            _, raw = _send(h, "$route", sid)
        text = self._receipt_text(raw)
        self.assertIn("当前 session quant策略架构Agent · b6ceb46d 生效 route:", text)
        self.assertNotIn("notevault-9", text)
        self.assertNotIn("session 身份:", text)

    def test_receipt_title_only_hit(self):
        """② 仅标题命中时仍以名称在前展示。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
            self._write_claudian_meta(sid, "quant策略架构Agent")
            _, raw = _send(h, "$route", sid)
        text = self._receipt_text(raw)
        self.assertIn("当前 session quant策略架构Agent · b6ceb46d 生效 route:", text)
        self.assertNotIn("b6ceb46d（quant策略架构Agent）", text)

    def test_title_matches_status_and_renames_on_next_call(self):
        from core.claudian_titles import load_session_titles
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        sid2 = "abcd1234-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text("\n".join(
                f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                f"tier=opus supply=s1 session={key}" for key in (sid, sid2)), encoding="utf-8")
            h = _make_forward_handler(cfg_path, Path(d) / "sidecar.json")
            self._write_session_registry(sid, "native-name")
            for title, expected in (("旧标题", "旧标题 · b6ceb46d"),
                                    ("新标题", "新标题 · b6ceb46d")):
                self._write_claudian_meta(sid, title)
                with patch("core.claudian_titles.load_session_titles", wraps=load_session_titles) as scan:
                    lines = _format_status_from_json({}, str(cfg_path), str(Path(d) / "totals"), str(log_path))
                    self.assertEqual(scan.call_count, 1)
                with patch("core.claudian_titles.load_session_titles", wraps=load_session_titles) as scan:
                    _, raw = _send(h, "$route", sid)
                    self.assertEqual(scan.call_count, 1)
                text = self._receipt_text(raw)
                self.assertTrue(any(line.startswith("  " + expected + " ") for line in lines))
                self.assertIn("当前 session " + expected + " 生效 route:", text)
                self.assertNotIn("native-name", text)

    def test_title_control_characters_are_one_line_and_fall_back_when_empty(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                                f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            self._write_session_registry(sid, "native-name")
            self._write_claudian_meta(sid, "标题\n第二行\x1b[31m\t结束")
            _, raw = _send(h, "$route", sid)
            text = self._receipt_text(raw)
            self.assertIn("当前 session 标题 第二行 [31m 结束 · b6ceb46d 生效 route:", text)
            self.assertNotIn("\x1b", text)
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log_path))
            self.assertTrue(any(line.startswith("  标题 第二行 [31m 结束 · b6ceb46d ") for line in lines))
            self.assertTrue(all("\x1b" not in line and "\n" not in line for line in lines))
            self._write_claudian_meta(sid, "\n\t\x1b")
            _, raw = _send(h, "$route", sid)
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))

    def test_codex_native_fallback_matches_status_when_title_missing(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "01a1a4ab-6ed5-7a42-9512-3d90353b9b4a"
        codex = Path(self._sessions_td.name) / "codex-sessions" / "2026" / "11" / "26"
        codex.mkdir(parents=True)
        (codex / "rollout-fixture.jsonl").write_text(json.dumps({
            "type": "session_meta", "payload": {"session_id": sid, "cwd": "/synthetic/NoteVault"},
        }) + "\n", encoding="utf-8")
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=codex route=claude "
                                f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log_path))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertTrue(any(line.startswith("  notevault-ab · 01a1a4ab ") for line in lines))
            self.assertIn("当前 session notevault-ab · 01a1a4ab 生效 route:", self._receipt_text(raw))

    def test_windows_control_checks_selected_synthetic_title(self):
        import io
        from core.cli import windows_control as wc
        from tests.test_windows_control_a_contract import CONFIG, RECORD, ROOT
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                                f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            paths = {"totals": str(Path(d) / "totals"), "log": str(log_path)}
            control = wc.WindowsControl(ROOT, config_path=CONFIG, out=io.StringIO(), err=io.StringIO())
            control.config_path = str(cfg)
            self._write_session_registry(sid, "safe-native")
            for token, title in (("0", "0"), ("synthetic-secret", "prefix synthetic-secret suffix")):
                with self.subTest(token=token):
                    self._write_claudian_meta(sid, title)
                    with self.assertRaises(wc.WindowsControlError) as caught:
                        control._display_status(RECORD, paths, ({}, token))
                    self.assertEqual(caught.exception.code, "status_sensitive_conflict")
            self._write_session_registry(sid, "0")
            self._write_claudian_meta(sid, "safe-title")
            lines = control._display_status(RECORD, paths, ({}, "0"))
            self.assertTrue(any("safe-title · b6ceb46d" in line for line in lines))

    def test_nested_provider_with_misleading_indentation_does_not_name_session(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        meta = ('{\n  "title": "wrong-title",\n  "sessionId": null,\n'
                '  "other": {\n  "providerState": {\n    "providerSessionId": "' + sid + '"\n'
                '  },\n  "sibling": null\n  },\n  "padding": "' + 'x' * 9000 + '"\n}')
        self.assertIsNone(json.loads(meta)["sessionId"])
        self.assertNotIn("providerState", json.loads(meta))
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                           f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            (self._titles_dir / "conv-e2e.meta.json").write_text(meta)
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))
            self.assertNotIn("wrong-title", "\n".join(lines) + self._receipt_text(raw))

    def test_large_provider_separator_error_falls_back_in_both_displays(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                           f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            for tail in ('  }\n  "sibling": true,\n', '  },\n}\n'):
                with self.subTest(tail=tail):
                    meta = ('{\n  "title": "wrong-title",\n  "sessionId": null,\n'
                            '  "providerState": {\n    "providerSessionId": "' + sid + '"\n'
                            + tail + 'x' * 9000)
                    (self._titles_dir / "conv-e2e.meta.json").write_text(meta)
                    lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log))
                    _, raw = _send(h, "$route", sid)
                    self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))
                    self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))
                    self.assertNotIn("wrong-title", "\n".join(lines) + self._receipt_text(raw))

    def test_large_prefix_ambiguous_title_falls_back_in_both_displays(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                           f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            meta = ('{\n  "title": "bad"junk,\n  "title": "wrong-title",\n'
                    '  "sessionId": "' + sid + '",\n  "padding": "' + 'x' * 9000 + '"\n}')
            (self._titles_dir / "conv-e2e.meta.json").write_text(meta)
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))
            self.assertNotIn("wrong-title", "\n".join(lines) + self._receipt_text(raw))

    def test_short_eof_missing_closing_brace_falls_back_in_both_displays(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        meta = f'{{\n  "sessionId": "{sid}",\n  "title": "wrong-title"\n'
        with self.assertRaises(json.JSONDecodeError):
            json.loads(meta)
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                           f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            (self._titles_dir / "conv-e2e.meta.json").write_text(meta, encoding="utf-8")
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))

    def test_small_complete_json_with_trailing_comma_falls_back_in_both_displays(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        meta = f'{{\n  "sessionId": "{sid}",\n  "title": "wrong-title",\n}}'
        with self.assertRaises(json.JSONDecodeError):
            json.loads(meta)
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                           f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            (self._titles_dir / "conv-e2e.meta.json").write_text(meta, encoding="utf-8")
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))
            self.assertNotIn("wrong-title", "\n".join(lines) + self._receipt_text(raw))

    def test_large_json_provider_last_line_survives_truncated_closing_brace(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        meta = json.dumps({"title": "valid-title", "sessionId": None,
                           "providerState": {"padding": "x" * 8037,
                                             "providerSessionId": sid}}, indent=2)
        self.assertEqual(json.loads(meta)["providerState"]["providerSessionId"], sid)
        provider_line = f'    "providerSessionId": "{sid}"\n'
        self.assertIn(provider_line, meta)
        self.assertLessEqual(meta.index(provider_line) + len(provider_line), 8192)
        self.assertGreater(len(meta.encode()), 8192)
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                           f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            (self._titles_dir / "conv-e2e.meta.json").write_text(meta, encoding="utf-8")
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertTrue(any(line.startswith("  valid-title · b6ceb46d ") for line in lines))
            self.assertIn("当前 session valid-title · b6ceb46d 生效 route:", self._receipt_text(raw))

    def test_truncated_claudian_key_does_not_label_status_or_receipt(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        truncated = sid[:12]
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                                f"tier=opus supply=s1 session={truncated}", encoding="utf-8")
            self._write_claudian_meta(truncated, "wrong-title")
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log_path))
            self.assertTrue(any(line.startswith("  b6ceb46d ") for line in lines))
            self.assertNotIn("wrong-title", "\n".join(lines))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", truncated)
            self.assertIn("当前 session b6ceb46d 生效 route:", self._receipt_text(raw))
            self.assertNotIn("wrong-title", self._receipt_text(raw))

    def test_invalid_title_tail_falls_back_in_status_and_receipt(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                                f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            self._write_claudian_meta(sid, "wrong-title")
            meta = self._titles_dir / "conv-e2e.meta.json"
            meta.write_text(meta.read_text().replace('"title": "wrong-title",',
                                                     '"title": "wrong-title"junk,'))
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log_path))
            self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))
            self.assertNotIn("wrong-title", "\n".join(lines))
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            _, raw = _send(h, "$route", sid)
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", self._receipt_text(raw))

    def test_invalid_identity_tail_does_not_display_stale_title(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        provider = "807390ed-af49-4506-8275-50ce3812d071"
        cases = (
            ('"sessionId": "' + sid + '"', '"sessionId": "' + sid + '"junk'),
            ('"providerSessionId": "' + provider + '"',
             '"providerSessionId": "' + provider + '"junk'),
        )
        for field, (old, new) in enumerate(cases):
            with self.subTest(field=field), platform_tmp.TemporaryDirectory() as d:
                current = sid if field == 0 else provider
                cfg = self._write_cfg(d)
                log_path = Path(d) / "access.log"
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
                log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                                    f"tier=opus supply=s1 session={current}", encoding="utf-8")
                self._write_session_registry(current, "native-name")
                meta = {"title": "wrong-title", "updatedAt": 1,
                        "sessionId": sid if field == 0 else None,
                        "providerState": None if field == 0 else {"providerSessionId": provider}}
                path = self._titles_dir / "conv-e2e.meta.json"
                source = json.dumps(meta, indent=2)
                self.assertIn(old, source)
                path.write_text(source.replace(old, new))
                lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log_path))
                self.assertTrue(any(line.startswith("  native-name · " + current[:8] + " ") for line in lines))
                h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
                _, raw = _send(h, "$route", current)
                self.assertIn("当前 session native-name · " + current[:8] + " 生效 route:", self._receipt_text(raw))

    def test_oversized_timestamp_skips_bad_title_on_status(self):
        from core.cli._format_ops import _format_status_from_json
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            log_path = Path(d) / "access.log"
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S,000")
            log_path.write_text(f"{ts} req_id=x ACCESS status=200 token=cc route=claude "
                                f"tier=opus supply=s1 session={sid}", encoding="utf-8")
            self._write_session_registry(sid, "native-name")
            self._write_claudian_meta(sid, "wrong-title")
            meta = self._titles_dir / "conv-e2e.meta.json"
            meta.write_text(meta.read_text().replace('"updatedAt": 1776649791897',
                                                     '"updatedAt": ' + '9' * 5000))
            lines = _format_status_from_json({}, str(cfg), str(Path(d) / "totals"), str(log_path))
            self.assertTrue(any(line.startswith("  native-name · b6ceb46d ") for line in lines))

    def test_oversized_timestamp_switch_writes_once_and_sends_receipt(self):
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            h = _make_forward_handler(self._write_cfg(d), Path(d) / "sidecar.json")
            self._write_session_registry(sid, "native-name")
            self._write_claudian_meta(sid, "wrong-title")
            meta = self._titles_dir / "conv-e2e.meta.json"
            meta.write_text(meta.read_text().replace('"updatedAt": 1776649791897',
                                                     '"updatedAt": ' + '9' * 5000))
            with patch.object(h.server.sidecar_store, "apply_command",
                              wraps=h.server.sidecar_store.apply_command) as apply:
                acc, raw = _send(h, "$route nation", sid)
            self.assertEqual(apply.call_count, 1)
            self.assertEqual(acc["route"], "nation")
            self.assertEqual(h.server.sidecar_store.get_overrides_for("cc"), {sid: "nation"})
            self.assertIn('已把 session native-name · b6ceb46d 切到 route "nation"',
                          self._receipt_text(raw))

    def test_short_id_never_matches_claudian_even_for_exact_short_metadata_key(self):
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            h = _make_forward_handler(self._write_cfg(d), Path(d) / "sidecar.json")
            self._write_session_registry(sid, "native-name")
            self._write_claudian_meta(sid[:8], "短键标题")
            _, raw = _send(h, "$route", sid[:8])
            text = self._receipt_text(raw)
            self.assertIn("当前 session native-name · b6ceb46d 生效 route:", text)
            self.assertNotIn("短键标题", text)

    def test_replacement_only_changes_identity_template_not_route_fields(self):
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with platform_tmp.TemporaryDirectory() as d:
            cfg = self._write_cfg(d)
            cfg_data = json.loads(cfg.read_text())
            cfg_data["routes"].append({"id": "prefix-session b6ceb46d-extra", "tiers": {}})
            cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
            h = _make_forward_handler(cfg, Path(d) / "sidecar.json")
            self._write_claudian_meta(sid, "含 session b6ceb46d 的标题")
            acc, raw = _send(h, "$route", sid)
            text = self._receipt_text(raw)
            self.assertIn("当前 session 含 session b6ceb46d 的标题 · b6ceb46d 生效 route:", text)
            self.assertIn("prefix-session b6ceb46d-extra", text)
            self.assertEqual(acc["route"], "claude")
            self.assertEqual(acc["session"], sid)
            acc, raw = _send(h, "$route prefix-session", sid)
            text = self._receipt_text(raw)
            self.assertIn('route "prefix-session" 不存在', text)
            self.assertIn("prefix-session b6ceb46d-extra", text)
            self.assertNotIn("含 session b6ceb46d 的标题", text)
            self.assertEqual(acc["route"], "claude")
            acc, raw = _send(h, "$route nation", sid)
            self.assertIn("已把 session 含 session b6ceb46d 的标题 · b6ceb46d 切到 route \"nation\"", self._receipt_text(raw))
            self.assertEqual(acc["route"], "nation")
            self.assertEqual(h.server.sidecar_store.get_overrides_for("cc"), {sid: "nation"})
            acc, raw = _send(h, "$route reset", sid)
            self.assertIn("已清除 session 含 session b6ceb46d 的标题 · b6ceb46d 的 route override", self._receipt_text(raw))
            self.assertEqual(acc["route"], "claude")
            self.assertEqual(h.server.sidecar_store.get_overrides_for("cc"), {})

    def test_receipt_both_miss_shows_uuid8_only(self):
        """③ 双未命中 → uuid8 原样，session id 后不接身份分隔/标题括号。"""
        with platform_tmp.TemporaryDirectory() as d:
            cfg_path = self._write_cfg(d)
            sidecar_path = Path(d) / "session_overrides.json"
            h = _make_forward_handler(cfg_path, sidecar_path)
            _, raw = _send(h, "$route", "sess-e2e-miss")
        text = self._receipt_text(raw)
        self.assertIn("当前 session sess-e2e 生效 route:", text)
        self.assertNotIn("·", text)
        # 回固定有 route 来源等全角括号，此处只断言 session id 后不接标题括号。
        self.assertNotIn("session sess-e2e（", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
