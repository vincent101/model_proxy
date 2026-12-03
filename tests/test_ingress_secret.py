"""入站凭证：``<admin_token>-<client_token>`` 复合凭证（强制）。

背景（2026-12-03）：代理主路径的 client_token 原先只是路由查表键，没有密钥
校验语义，`cc` / `cdx` 这类可猜值 + 端口对局域网开放 = 任何可达客户端都能
使用本机配置的上游额度。

现在复合凭证是**唯一合法形态**，裸 client_token 一律 401。

安全边界：
- 验证通过后只保留 client 部分，admin 部分绝不进入 _acc / ACCESS 日志 / 账本。
- admin_token 未配置 → fail-closed（全部 401），不静默放行。
"""

import io
import json
import unittest
from types import SimpleNamespace

from core.server import ModelProxyHandler, split_ingress_token
from core.thinking_guard import ThinkingStripStore

ADMIN = "adm1n-s3cret"


class TestSplitIngressToken(unittest.TestCase):
    """纯函数契约：只有复合凭证通过。"""

    def test_composite_returns_client_part(self):
        self.assertEqual(split_ingress_token(f"{ADMIN}-cc", ADMIN), "cc")

    def test_bare_token_always_rejected(self):
        """裸 client_token 不再有兼容期，一律拒绝。"""
        self.assertIsNone(split_ingress_token("cc", ADMIN))
        self.assertIsNone(split_ingress_token("cdx", ADMIN))

    def test_wrong_admin_prefix_rejected(self):
        self.assertIsNone(split_ingress_token("wrong-cc", ADMIN))

    def test_empty_client_part_rejected(self):
        self.assertIsNone(split_ingress_token(f"{ADMIN}-", ADMIN))

    def test_admin_token_containing_dash(self):
        """admin_token 自身含 '-' 也不产生切分歧义（前缀精确匹配）。"""
        self.assertEqual(split_ingress_token(f"{ADMIN}-cc-pro", ADMIN), "cc-pro")

    def test_missing_admin_token_fails_closed(self):
        """配置缺 admin_token 时不能静默放行。"""
        self.assertIsNone(split_ingress_token("cc", ""))
        self.assertIsNone(split_ingress_token("-cc", ""))

    def test_empty_or_non_string_rejected(self):
        self.assertIsNone(split_ingress_token("", ADMIN))
        self.assertIsNone(split_ingress_token(None, ADMIN))

    def test_admin_token_is_not_prefix_of_another(self):
        """前缀必须精确到 '-' 边界：ADMIN 不能匹配 ADMIN2-..."""
        self.assertIsNone(split_ingress_token(f"{ADMIN}x-cc", ADMIN))


class _FakeConfig:
    def __init__(self, admin_token=ADMIN):
        self.strategies = [{"client_token": "cc", "route_id": "r1"}]
        self.routes_map = {"r1": {"id": "r1", "tiers": {"opus": ["s1"]}, "failover": "on"}}
        self._admin = admin_token

    def maybe_reload(self):
        pass

    def get_strategies(self):
        return self.strategies

    def get_routes_map(self):
        return self.routes_map

    def get_supply_map(self):
        # 端口 1 立即 ECONNREFUSED：测试不依赖真实 DNS/网络。
        return {"s1": {"id": "s1", "url": "http://127.0.0.1:1/v1/messages",
                       "protocol": "anthropic", "appkey": "k", "target_model": "m1"}}

    def get_upstream_timeout(self):
        return 1800

    def get_budget_retry(self):
        return {"enabled": False, "max_retries": 0}

    def get_body_error_rules(self):
        return []

    def get_cooldown_rules(self):
        return []

    def get_admin_token(self):
        return self._admin


class _FakeStore:
    def __getattr__(self, name):
        return lambda *a, **k: {} if name.startswith("get") else None


def _make_handler(auth_header, *, admin_token=ADMIN):
    raw = json.dumps({"model": "claude-opus", "max_tokens": 10, "messages": [
        {"role": "user", "content": "hi"}]}).encode()
    headers = {"Content-Length": str(len(raw))}
    if auth_header:
        headers.update(auth_header)
    h = ModelProxyHandler.__new__(ModelProxyHandler)
    h.server = SimpleNamespace(
        config_store=_FakeConfig(admin_token), cooldown_store=_FakeStore(),
        pref_store=_FakeStore(), sidecar_store=_FakeStore(),
        thinking_strip_store=ThinkingStripStore())
    h.path = "/v1/messages"
    h.headers = headers
    h.rfile = io.BytesIO(raw)
    h.wfile = io.BytesIO()
    h._responses = []

    def _write(status, resp_headers, body_bytes):
        h._acc["status"] = status
        h._responses.append((status, body_bytes))

    h._write_buffered_response = _write
    return h


class IngressSecretForwardTest(unittest.TestCase):
    """_forward 全链路：归一化结果与日志安全性。"""

    def _run(self, h):
        with self.assertLogs("model_proxy.access", level="INFO") as cap:
            h._forward_logged("POST")
        return "\n".join(r.getMessage() or "" for r in cap.records)

    def test_composite_token_routes_and_logs_only_client_part(self):
        h = _make_handler({"Authorization": f"Bearer {ADMIN}-cc"})
        log = self._run(h)
        self.assertEqual(h._acc["token"], "cc")
        self.assertIn("token=cc ", log)
        self.assertNotIn(ADMIN, log, "admin 部分不得进入 ACCESS 日志")

    def test_bare_token_rejected(self):
        h = _make_handler({"Authorization": "Bearer cc"})
        self._run(h)
        self.assertEqual(h._responses[0][0], 401)
        self.assertEqual(h._acc["token"], "")
        self.assertEqual(h._acc["final_error"], "ingress token rejected")

    def test_x_api_key_form_also_supported(self):
        h = _make_handler({"x-api-key": f"{ADMIN}-cc"})
        self._run(h)
        self.assertEqual(h._acc["token"], "cc")

    def test_rejection_log_never_contains_admin_token(self):
        h = _make_handler({"Authorization": f"Bearer {ADMIN}-nonexistent"})
        with self.assertLogs(level="WARNING") as cap:
            h._forward_logged("POST")
        joined = "\n".join(r.getMessage() or "" for r in cap.records)
        self.assertNotIn(ADMIN, joined)
        self.assertEqual(h._responses[0][0], 401)

    def test_missing_credential_is_401(self):
        h = _make_handler(None)
        self._run(h)
        self.assertEqual(h._responses[0][0], 401)

    def test_missing_admin_token_blocks_all_requests(self):
        """未配置 admin_token → 全部 401（fail-closed）。"""
        h = _make_handler({"Authorization": "Bearer cc"}, admin_token="")
        self._run(h)
        self.assertEqual(h._responses[0][0], 401)


if __name__ == "__main__":
    unittest.main()
