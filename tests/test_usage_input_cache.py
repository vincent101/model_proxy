"""输入 token 统计：Anthropic 的缓存部分必须计入输入。

背景（2026-12-03）：Anthropic 的 ``input_tokens`` **不含**缓存部分
（``cache_read_input_tokens`` / ``cache_creation_input_tokens`` 是独立计费项）。
只读 ``input_tokens`` 导致长会话的输入量被严重低估——实际观测到 879 个请求
全部记成 3 个 input token，而同期 output 正常（83~119）。

口径（用户确认）：不区分是否缓存，统一算作输入。

协议差异：
- anthropic：total = input + cache_creation + cache_read
- responses / chat：input_tokens / prompt_tokens 已是总量（cached 是子集），
  再相加会重复计数。
"""

import unittest

from core import translate as pt

ANTH_UNCACHED = {"input_tokens": 3, "cache_creation_input_tokens": 15000,
                 "cache_read_input_tokens": 120000, "output_tokens": 97}
ANTH_NO_CACHE = {"input_tokens": 500, "output_tokens": 20}
RESP_TOTAL = {"input_tokens": 135003, "input_tokens_details": {"cached_tokens": 120000},
              "output_tokens": 97}
CHAT_TOTAL = {"prompt_tokens": 135003, "completion_tokens": 97,
              "prompt_tokens_details": {"cached_tokens": 120000}}


class TestAnthropicInputTotal(unittest.TestCase):
    def test_sums_all_three_components(self):
        self.assertEqual(pt._anthropic_input_total(ANTH_UNCACHED), 135003)

    def test_without_cache_unchanged(self):
        self.assertEqual(pt._anthropic_input_total(ANTH_NO_CACHE), 500)

    def test_partial_cache_fields(self):
        self.assertEqual(pt._anthropic_input_total(
            {"input_tokens": 10, "cache_read_input_tokens": 90}), 100)
        self.assertEqual(pt._anthropic_input_total(
            {"input_tokens": 10, "cache_creation_input_tokens": 40}), 50)

    def test_missing_input_returns_none(self):
        """缺失 input_tokens 时返回 None，调用方自行决定回退，不臆造。"""
        self.assertIsNone(pt._anthropic_input_total({}))
        self.assertIsNone(pt._anthropic_input_total({"cache_read_input_tokens": 10}))

    def test_invalid_values_ignored_not_crash(self):
        self.assertIsNone(pt._anthropic_input_total({"input_tokens": None}))
        self.assertIsNone(pt._anthropic_input_total({"input_tokens": "3"}))
        # cache 字段非法时按 0 计，不影响 base
        self.assertEqual(pt._anthropic_input_total(
            {"input_tokens": 7, "cache_read_input_tokens": "bad",
             "cache_creation_input_tokens": None}), 7)


class TestAdapterUsageIncludesCache(unittest.TestCase):
    """流式 adapter 的 usage_tuple 必须给出合并后的输入量。"""

    def test_a2r_adapter_merges_cache(self):
        a = pt.AnthropicToResponsesStreamAdapter(model="m")
        a._absorb_token_counts(ANTH_UNCACHED)
        self.assertEqual(a.usage_tuple(), (135003, 97, 0))

    def test_a2r_adapter_no_cache_unchanged(self):
        a = pt.AnthropicToResponsesStreamAdapter(model="m")
        a._absorb_token_counts(ANTH_NO_CACHE)
        self.assertEqual(a.usage_tuple(), (500, 20, 0))

    def test_a2r_adapter_rejects_malformed_input(self):
        """非法/缺失 input 不覆盖已有计数。"""
        a = pt.AnthropicToResponsesStreamAdapter(model="m")
        a._absorb_token_counts(ANTH_NO_CACHE)
        a._absorb_token_counts({"input_tokens": None, "output_tokens": 5})
        self.assertEqual(a.usage_tuple(), (500, 5, 0))

    def test_passthrough_tracker_anthropic_merges_cache(self):
        t = pt.PassthroughTerminalTracker("anthropic")
        t._usage(ANTH_UNCACHED)
        self.assertEqual(t.acc["usage_in"], 135003)
        self.assertEqual(t.acc["usage_out"], 97)

    def test_passthrough_tracker_responses_does_not_double_count(self):
        """responses 的 input_tokens 已含缓存，不能再加。"""
        t = pt.PassthroughTerminalTracker("responses")
        t._usage(RESP_TOTAL)
        self.assertEqual(t.acc["usage_in"], 135003)


class TestNonStreamingConversionIncludesCache(unittest.TestCase):
    def test_anthropic_to_responses_usage_is_total(self):
        out = pt._anthropic_usage_to_responses(ANTH_UNCACHED)
        self.assertEqual(out["input_tokens"], 135003)
        # cached_tokens 是 input_tokens 的子集，不能超过它
        self.assertLessEqual(out["input_tokens_details"]["cached_tokens"],
                             out["input_tokens"])
        self.assertEqual(out["total_tokens"], 135003 + 97)

    def test_anthropic_to_responses_without_cache(self):
        out = pt._anthropic_usage_to_responses(ANTH_NO_CACHE)
        self.assertEqual(out["input_tokens"], 500)

    def test_responses_to_anthropic_uses_upstream_total(self):
        """上游 responses 的 input_tokens 已是总量，不应再变化。"""
        out = pt.responses_to_anthropic_response({
            "id": "r", "output": [], "status": "completed", "usage": RESP_TOTAL})
        self.assertEqual(out["usage"]["input_tokens"], 135003)


if __name__ == "__main__":
    unittest.main()
