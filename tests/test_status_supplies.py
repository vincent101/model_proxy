"""status 供给段：窗口统计与状态判定单测（纯函数，不读真实日志）。

覆盖（2026-11-22 设计）：
- 窗口过滤：30min 内/外、边界
- 样本口径：排除 builtin=route、provider 为空、client_disconnect
- 成功率：n>=5 才判，未达标 ok_pct 仍算出但渲染侧显示 "-"
- ttft：取中位数（p50），非流式行不计入
- tps：先聚合 Σout / Σ(ms-ttft) 再相除，不是逐请求均值
- 失败码：final_error 优先，回退 http_<status> / invalid_stream
- 状态优先级：cool > fail > flaky > ok > low > idle
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.cli import _format_ops as f  # noqa: E402


def row(*, supply="s1", minutes_ago=0, status="200", integrity="valid",
        provider="legacy_http", builtin="", first_event_ms="", ms="",
        usage_out="", final_error="", now=None):
    now = now or datetime.now()
    return {
        "ts": now - timedelta(minutes=minutes_ago),
        "req_id": "r", "status": status, "source": "anthropic",
        "operation": "messages", "target_protocol": "anthropic",
        "conversion_kind": "passthrough", "usage_in": "0", "usage_out": usage_out,
        "token": "cc", "route": "r1", "tier": "opus", "supply": supply,
        "provider": provider, "failover": "0", "session": "s",
        "route_failover": "0", "builtin": builtin, "final_error": final_error,
        "response_committed": "1", "stream_integrity": integrity,
        "terminal_status": "completed", "terminal_reason": "end_turn",
        "first_event_ms": first_event_ms, "ms": ms, "attempts": "1",
    }


class TestSampleFilter(unittest.TestCase):
    def test_excludes_builtin_route(self):
        stats = f.load_supply_stats([row(builtin="route", supply="s1")])
        self.assertEqual(stats, {})

    def test_excludes_missing_provider(self):
        stats = f.load_supply_stats([row(provider="")])
        self.assertEqual(stats, {})

    def test_excludes_client_disconnect(self):
        stats = f.load_supply_stats([row(integrity="client_disconnect")])
        self.assertEqual(stats, {})

    def test_excludes_outside_window(self):
        stats = f.load_supply_stats([row(minutes_ago=31)])
        self.assertEqual(stats, {})

    def test_includes_inside_window(self):
        stats = f.load_supply_stats([row(minutes_ago=29)])
        self.assertEqual(stats["s1"]["n"], 1)


class TestOkFail(unittest.TestCase):
    def test_200_valid_is_ok(self):
        stats = f.load_supply_stats([row()])
        self.assertEqual((stats["s1"]["n"], stats["s1"]["fail"]), (1, 0))

    def test_200_invalid_stream_is_fail(self):
        """200 + stream_integrity=invalid 与账本同口径，判失败。"""
        stats = f.load_supply_stats([row(integrity="invalid")])
        self.assertEqual(stats["s1"]["fail"], 1)
        self.assertEqual(stats["s1"]["codes"], {"invalid_stream": 1})

    def test_non_200_is_fail_with_http_code(self):
        stats = f.load_supply_stats([row(status="500")])
        self.assertEqual(stats["s1"]["codes"], {"http_500": 1})

    def test_final_error_wins_over_status(self):
        stats = f.load_supply_stats([row(status="400", final_error="upstream_model_unavailable")])
        self.assertEqual(stats["s1"]["codes"], {"upstream_model_unavailable": 1})


class TestTtft(unittest.TestCase):
    def test_median_not_mean(self):
        """中位数：长思考尾巴不把中位数拖走。"""
        rows = [row(first_event_ms="1000", ms="5000", usage_out="100"),
                row(first_event_ms="9000", ms="20000", usage_out="100"),
                row(first_event_ms="1100", ms="5000", usage_out="100")]
        self.assertEqual(f.load_supply_stats(rows)["s1"]["ttft_ms"], 1100)

    def test_non_stream_excluded(self):
        """非流式行没有 first_event_ms，不计入 ttft 也不影响 tps 分母。"""
        rows = [row(first_event_ms=""), row(first_event_ms="2000", ms="4000", usage_out="50")]
        stats = f.load_supply_stats(rows)["s1"]
        self.assertEqual(stats["ttft_ms"], 2000)
        self.assertEqual(stats["tps"], 25.0)

    def test_none_when_no_stream_sample(self):
        self.assertIsNone(f.load_supply_stats([row(first_event_ms="")])["s1"]["ttft_ms"])


class TestTps(unittest.TestCase):
    def test_aggregate_divide_not_per_request_mean(self):
        """先聚合再相除：短回答不会把 tps 抬到天上。"""
        rows = [row(first_event_ms="1000", ms="11000", usage_out="1000"),   # 100 tok/s
                row(first_event_ms="1000", ms="2000", usage_out="10")]      # 10 tok/s
        # Σout=1010, Σgen=10+1=11s → 91.8；逐请求均值会是 (100+10)/2=55 或更歪
        self.assertAlmostEqual(f.load_supply_stats(rows)["s1"]["tps"], 1010 / 11, places=6)

    def test_zero_usage_out_excluded(self):
        stats = f.load_supply_stats([row(first_event_ms="1000", ms="5000", usage_out="0")])
        self.assertIsNone(stats["s1"]["tps"])

    def test_zero_generation_time_excluded(self):
        """ms == first_event_ms（无生成阶段）不参与 tps，避免除零/无穷大。"""
        stats = f.load_supply_stats([row(first_event_ms="1000", ms="1000", usage_out="50")])
        self.assertIsNone(stats["s1"]["tps"])


class TestLastTs(unittest.TestCase):
    def test_takes_max_ts_in_window(self):
        now = datetime.now()
        rows = [row(minutes_ago=20, now=now), row(minutes_ago=5, now=now),
                row(minutes_ago=12, now=now)]
        last = f.load_supply_stats(rows, now=now)["s1"]["last_ts"]
        self.assertEqual(last, now - timedelta(minutes=5))

    def test_none_without_samples(self):
        self.assertEqual(f.load_supply_stats([row(minutes_ago=31)]), {})

    def test_per_supply_isolated(self):
        now = datetime.now()
        rows = [row(supply="s1", minutes_ago=25, now=now),
                row(supply="s2", minutes_ago=2, now=now)]
        stats = f.load_supply_stats(rows, now=now)
        self.assertEqual(stats["s1"]["last_ts"], now - timedelta(minutes=25))
        self.assertEqual(stats["s2"]["last_ts"], now - timedelta(minutes=2))


class TestStateResolution(unittest.TestCase):
    def stat(self, n, fail):
        return {"n": n, "fail": fail, "ok_pct": 100.0 * (n - fail) / n,
                "ttft_ms": None, "tps": None, "codes": {}}

    def test_cool_wins(self):
        state = f.resolve_supply_state("s1", self.stat(10, 0), cooling={"s1": {"remain": 5}},
                                       stream_health=None, window_total=10)
        self.assertEqual(state, "cool")

    def test_fail_below_seventy_percent_ok(self):
        self.assertEqual(f.resolve_supply_state("s1", self.stat(10, 4), cooling={},
                                                stream_health=None, window_total=10), "fail")

    def test_exactly_seventy_percent_ok_is_ok(self):
        self.assertEqual(f.resolve_supply_state("s1", self.stat(10, 3), cooling={},
                                                stream_health=None, window_total=10), "ok")

    def test_flaky_after_consecutive_invalid(self):
        health = {"supplies": {"s1": {"consecutive": 2}}}
        self.assertEqual(f.resolve_supply_state("s1", self.stat(10, 0), cooling={},
                                                stream_health=health, window_total=10), "flaky")

    def test_low_samples_do_not_judge(self):
        self.assertEqual(f.resolve_supply_state("s1", self.stat(4, 4), cooling={},
                                                stream_health=None, window_total=4), "low")

    def test_idle_without_samples(self):
        self.assertEqual(f.resolve_supply_state("s1", None, cooling={},
                                                stream_health=None, window_total=0), "idle")


class TestCodeClipping(unittest.TestCase):
    def test_short_code_untouched(self):
        self.assertEqual(f._clip_code("http 429×3"), "http 429×3")

    def test_long_upstream_text_is_clipped(self):
        raw = "net error:<urlopen error [Errno 8] nodename nor servname provided>"
        out = f._clip_code(raw)
        self.assertEqual(len(out), f.CODE_CLIP)
        self.assertTrue(out.endswith("…"))
        self.assertTrue(out.startswith("net error:"))

    def test_top_code_applies_clip(self):
        codes = {"net_error:<urlopen error [Errno 8] nodename nor servname provided>": 4}
        self.assertLessEqual(len(f._top_code(codes)), f.CODE_CLIP)


class TestRendering(unittest.TestCase):
    def test_header_is_count_line_without_legend(self):
        """标题行 = supply health (30min): total (ok · warn)，legend 已移除。"""
        lines = f._format_supplies(self.CFG, {}, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=True, refs={"s1": ["x"]})
        header = lines[0]
        self.assertEqual(header, "supply health (30min): 0")
        for gone in ("last 30min", "tail", "ttft=p50", "tps=输出tok/s",
                     "cooldown 0/", "degraded 0", "overrides "):
            self.assertNotIn(gone, header, f"图例/计数项 {gone!r} 应已移除")

    def test_header_counts_ok_warn_mapping(self):
        """ok = ok+low，warn = cool/fail/flaky；计数段只列 >0 项。"""
        stats = {
            "s1": {"n": 9, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                   "tps": 50.0, "codes": {}, "last_ts": datetime.now()},
            "s2": {"n": 3, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                   "tps": 50.0, "codes": {}, "last_ts": datetime.now()},
            "s3": {"n": 10, "fail": 5, "ok_pct": 50.0, "ttft_ms": None,
                   "tps": None, "codes": {"http_500": 5}, "last_ts": datetime.now()},
            "s4": {"n": 8, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                   "tps": 50.0, "codes": {}, "last_ts": datetime.now()},
        }
        cfg = {"supplies": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}, {"id": "s4"}],
               "routes": [{"id": "r1", "tiers": {"opus": ["s1", "s2", "s3", "s4"]}}]}
        lines = f._format_supplies(
            cfg, stats, cooldown={"s4": {"remain": 42, "reason": "http_429"}},
            stream_health=None, truncated=False, log_missing=False,
            refs={"s1": ["x"], "s2": ["x"], "s3": ["x"], "s4": ["x"]})
        # s1 ok / s2 low(计 ok) / s3 fail(计 warn) / s4 cool(计 warn)
        self.assertEqual(lines[0], "supply health (30min): 4  (2 ok · 2 warn)")

    def test_header_omits_empty_count_segment(self):
        """ok/warn 都为 0 时省略计数括号。"""
        lines = f._format_supplies(self.CFG, {}, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False, refs={})
        self.assertEqual(lines[0], "supply health (30min): 0")

    def test_idle_rows_are_hidden(self):
        """窗口内零请求的供给不占行。"""
        stats = {"s1": {"n": 6, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                        "tps": 50.0, "codes": {}}}
        lines = f._format_supplies(self.CFG, stats, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False, refs={"s1": ["x"]})
        joined = "\n".join(lines)
        self.assertIn(" s1 ", joined)
        self.assertNotIn(" s2 ", joined, "idle 供给不显示")
        self.assertNotIn("idle", joined)

    def test_all_idle_shows_placeholder(self):
        """全部 idle 时给一行占位，而不是空表。"""
        cfg = {"supplies": [{"id": "s1"}],
               "routes": [{"id": "r1", "tiers": {"opus": ["s1"]}}]}
        lines = f._format_supplies(cfg, {}, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False, refs={"s1": ["x"]})
        self.assertIn("均无请求", "\n".join(lines))

    CFG = {"supplies": [{"id": "s1"}, {"id": "s2"}],
           "routes": [{"id": "r1", "tiers": {"opus": ["s1"]}}]}

    def test_low_samples_row_has_no_ok_pct(self):
        stats = {"s1": {"n": 3, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                        "tps": 50.0, "codes": {}}}
        lines = f._format_supplies(self.CFG, stats, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False, refs={"s1": ["x"]})
        line = next(l for l in lines if " s1 " in l)
        self.assertIn("low", line)
        self.assertNotIn("%", line, "ok% 列已整列删除")
        self.assertIn("n=3  fail=0", line)

    def test_row_format_columns_and_spacing(self):
        """行格式：id  state  n=  fail=  HH:MM   ttft=   tps=  尾部失败码。"""
        stats = {"s1": {"n": 97, "fail": 3, "ok_pct": 96.9, "ttft_ms": 1100,
                        "tps": 139.4, "codes": {"http_500": 3},
                        "last_ts": datetime(2026, 11, 30, 10, 24)},
                 "s2": {"n": 10, "fail": 5, "ok_pct": 50.0, "ttft_ms": None,
                        "tps": None, "codes": {"http_500": 5},
                        "last_ts": datetime(2026, 11, 30, 10, 20)}}
        cfg = {"supplies": [{"id": "s1"}, {"id": "s2"}],
               "routes": [{"id": "r1", "tiers": {"opus": ["s1", "s2"]}}]}
        lines = f._format_supplies(cfg, stats, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False,
                                   refs={"s1": ["x"], "s2": ["x"]})
        ok_line = next(l for l in lines if " s1 " in l)
        fail_line = next(l for l in lines if " s2 " in l)
        self.assertTrue(ok_line.startswith("  " + "s1".ljust(26) + " "), repr(ok_line))
        # 逐列对齐（本次修复的核心）：数值列右对齐，故右边缘一致、起始列可能不同。
        # 行宽短的含空失败码列传完后即被 rstrip。
        self.assertEqual(
            ok_line,
            "  s1                          ok    n=97  fail=3  10:24  ttft=1.1s  tps=139")
        self.assertEqual(
            fail_line,
            "  s2                          fail  n=10  fail=5  10:20     ttft=-    tps=-  http 500×5")
        # 右对齐的语义断言：两行的 n/fail 起始列相同（同位数列），ttft/tps 右边缘相同。
        self.assertEqual(ok_line.index("n="), fail_line.index("n="))
        self.assertEqual(ok_line.index("fail="), fail_line.index("fail="))
        # 单元格内容长度："ttft=1.1s"/9 vs "ttft=-"/6；"tps=139"/7 vs "tps=-"/5
        self.assertEqual(ok_line.index("ttft=") + len("ttft=1.1s"),
                         fail_line.index("ttft=") + len("ttft=-"))
        self.assertEqual(ok_line.index("tps=") + len("tps=139"),
                         fail_line.index("tps=") + len("tps=-"))

    def test_row_without_last_ts_uses_placeholder(self):
        """无 last_ts 时时间列渲染 --:--。"""
        stats = {"s1": {"n": 3, "fail": 0, "ok_pct": 100.0, "ttft_ms": None,
                        "tps": None, "codes": {}, "last_ts": None}}
        lines = f._format_supplies(self.CFG, stats, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False, refs={"s1": ["x"]})
        line = next(l for l in lines if " s1 " in l)
        self.assertIn("fail=0  --:--", line)

    def test_cool_line_shows_remaining_and_reason(self):
        stats = {"s1": {"n": 9, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                        "tps": 50.0, "codes": {}}}
        lines = f._format_supplies(self.CFG, stats,
                                   cooldown={"s1": {"remain": 42.4, "reason": "http_429"}},
                                   stream_health=None, truncated=False,
                                   log_missing=False, refs={"s1": ["x"]})
        line = next(l for l in lines if " s1 " in l)
        self.assertIn("cool 42s", line)
        self.assertIn("http 429", line)

    def test_unreferenced_supplies_are_not_rendered_at_all(self):
        """未引用的供给既不占表格行，也不再折叠成摘要行（不看它就没意义）。"""
        lines = f._format_supplies(self.CFG, {}, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False, refs={"s1": ["x"]})
        joined = "\n".join(lines)
        self.assertNotIn("unreferenced", joined)
        self.assertNotIn("s2", joined)

    def test_truncated_param_no_longer_rendered(self):
        """truncated 图例随 legend 移除；参数签名保留但不再出现在标题。"""
        lines = f._format_supplies(self.CFG, {}, cooldown={}, stream_health=None,
                                   truncated=True, log_missing=False, refs={})
        self.assertEqual(lines[0], "supply health (30min): 0")


if __name__ == "__main__":
    unittest.main()


class TestFableTierVisibility(unittest.TestCase):
    """fable 档曾被展示层漏掉。

    回归 2026-12-04：`_supply_refs` / `format_routes` 用 TIER_NAMES
    ("opus","sonnet","haiku") 遍历 tiers，只在 fable 档被引用的 supply
    因此不出现在 status 的供给段，也不出现在 `route` 列表里——
    但 sessions 段（从日志聚合）会显示它，造成两段不一致。
    """

    CFG = {
        "supplies": [{"id": "astra"}, {"id": "sol"}],
        "routes": [{"id": "r1",
                    "tiers": {"fable": ["astra"],
                              "opus": ["sol"],
                              "sonnet": [], "haiku": []}}],
    }

    def test_fable_only_supply_appears_in_refs(self):
        refs = f._supply_refs(self.CFG)
        self.assertIn("astra", refs)
        self.assertIn("r1", refs["astra"][0])
        self.assertIn("fable", refs["astra"][0])

    def test_fable_supply_rendered_in_health_section(self):
        stats = {"astra": {"n": 5, "fail": 0, "ok_pct": 100.0, "ttft_ms": 900,
                           "tps": 50.0, "codes": {}}}
        lines = f._format_supplies(self.CFG, stats, cooldown={}, stream_health=None,
                                   truncated=False, log_missing=False,
                                   refs=f._supply_refs(self.CFG))
        self.assertIn(" astra ", "\n".join(lines))

    def test_format_routes_shows_fable(self):
        out = "\n".join(f.format_routes(self.CFG["routes"]))
        self.assertIn("fable", out)
        self.assertIn("astra", out)

    def test_tier_names_of_orders_fable_first(self):
        route = {"tiers": {"haiku": [], "fable": [], "opus": [], "weird": []}}
        self.assertEqual(f.tier_names_of(route),
                         ("fable", "opus", "haiku", "weird"))

    def test_tier_names_of_handles_missing_tiers(self):
        self.assertEqual(f.tier_names_of({}), ())
        self.assertEqual(f.tier_names_of({"tiers": None}), ())
