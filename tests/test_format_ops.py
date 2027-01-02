"""core/cli/_format_ops.py 单测：P0 status 重设计后的覆盖。

运行：cd tools/model_proxy && python3 -m unittest tests.test_format_ops -v
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.cli._format_ops import (
    DEGRADED_FAIL_PCT,
    DEGRADED_MIN_REQUESTS,
    StatusReferenceConflict,
    _format_active_sessions,
    _format_status_from_json,
    _supply_refs,
    display_width,
    format_routes,
    format_strategies,
    format_supplies,
    load_active_sessions,
    load_supply_health,
    mask_appkey,
    normalize_supply,
    parse_access_line,
    strategy_route_desc,
)


# ---------------------------------------------------------------------------
# load_supply_health
# ---------------------------------------------------------------------------

class TestLoadSupplyHealth(unittest.TestCase):

    def _write_totals(self, td: str, day_str: str, combos: dict) -> str:
        """写一个最小 totals 文件，返回路径。"""
        path = os.path.join(td, "totals.json")
        data = {
            "version": 3,
            "days": {day_str: {"requests": 0, "ok": 0, "fail": 0, "combos": combos}},
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_aggregate_by_supply(self):
        """combos 按 supply 聚合 requests/ok/fail 正确。"""
        from datetime import datetime, timezone, timedelta
        cst = timezone(timedelta(hours=8))
        today = datetime.now(cst).strftime("%Y-%m-%d")
        combos = {
            "supply=s1|route=r1|strategy=cc": {"requests": 10, "ok": 8, "fail": 2},
            "supply=s1|route=r2|strategy=cc": {"requests": 5, "ok": 5, "fail": 0},
            "supply=s2|route=r1|strategy=cc": {"requests": 3, "ok": 1, "fail": 2},
        }
        with tempfile.TemporaryDirectory() as td:
            path = self._write_totals(td, today, combos)
            health = load_supply_health(path)
        self.assertEqual(health["s1"], {"requests": 15, "ok": 13, "fail": 2})
        self.assertEqual(health["s2"], {"requests": 3, "ok": 1, "fail": 2})

    def test_file_missing_returns_empty(self):
        """文件缺失 → 返回 {}。"""
        with tempfile.TemporaryDirectory() as td:
            health = load_supply_health(os.path.join(td, "missing", "totals.json"))
        self.assertEqual(health, {})

    def test_json_corrupt_returns_empty(self):
        """JSON 损坏 → 返回 {}。"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "totals.json")
            with open(path, "w") as f:
                f.write("{not valid json")
            health = load_supply_health(path)
        self.assertEqual(health, {})

    def test_none_supply_included_in_health(self):
        """(none) supply 也在 health 里（无 supply 维度的请求归入 (none)）。"""
        from datetime import datetime, timezone, timedelta
        cst = timezone(timedelta(hours=8))
        today = datetime.now(cst).strftime("%Y-%m-%d")
        combos = {
            "supply=(none)|route=(none)|strategy=(none)": {"requests": 5, "ok": 0, "fail": 5},
        }
        with tempfile.TemporaryDirectory() as td:
            path = self._write_totals(td, today, combos)
            health = load_supply_health(path)
        self.assertIn("(none)", health)
        self.assertEqual(health["(none)"]["fail"], 5)


# ---------------------------------------------------------------------------
# _supply_refs
# ---------------------------------------------------------------------------

class TestSupplyRefs(unittest.TestCase):

    def test_route_id_and_pool(self):
        """route_id 单值与 route_pool 两种写法的 strategy 引用都能标出。"""
        cfg = {
            "routes": [
                {"id": "r1", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}},
                {"id": "r2", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}},
            ],
            "strategies": [
                {"client_token": "cc", "route_pool": [{"route_id": "r1", "weight": 1}, {"route_id": "r2", "weight": 1}]},
                {"client_token": "codex", "route_id": "r2"},
            ],
        }
        refs = _supply_refs(cfg)
        self.assertEqual(sorted(refs["s1"]), ["r1(cc) opus", "r2(cc,codex) opus"])

    def test_unreferenced_supply(self):
        """未被引用的 supply 不在 refs 里（展示侧回退"未被引用"）。"""
        cfg = {
            "routes": [{"id": "r1", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}}],
            "strategies": [{"client_token": "cc", "route_id": "r1"}],
        }
        refs = _supply_refs(cfg)
        self.assertNotIn("s-orphan", refs)
        self.assertEqual(refs["s1"], ["r1(cc) opus"])


# ---------------------------------------------------------------------------
# S7：80 列约束（routes 竖排/折行保留；STATUS preset 已下线）
# ---------------------------------------------------------------------------

class TestS7ColumnWidth(unittest.TestCase):

    def test_routes_vertical_layout_le_80(self):
        """nation 式 3×20 字符档 → 竖排每行 <= 80。"""
        long_ids = [f"kimi-k3-sankuai-{i:04d}-extra" for i in range(100, 103)]
        routes = [{
            "id": "nation1",
            "tiers": {"opus": long_ids, "sonnet": long_ids, "haiku": long_ids},
            "failover": "on",
        }]
        lines = format_routes(routes)
        for line in lines:
            self.assertLessEqual(display_width(line), 80,
                                 f"line exceeds 80: {line!r} (width={display_width(line)})")

    def test_routes_fold_continuation_le_80_and_restorable(self):
        """5+ 长 id 单档 → 折行续行全 <=80，去缩进拼回 == 原逗号串。"""
        ids = [f"very-long-supply-id-name-{i:04d}-suffix" for i in range(1, 7)]
        routes = [{
            "id": "nation1",
            "tiers": {"opus": ids, "sonnet": [], "haiku": []},
            "failover": "on",
        }]
        lines = format_routes(routes)
        opus_lines = [l for l in lines if "very-long-supply-id" in l]
        self.assertGreater(len(opus_lines), 1, "expected folding for long id list")
        for line in opus_lines:
            self.assertLessEqual(display_width(line), 80,
                                 f"folded line exceeds 80: {line!r}")
        import re
        id_parts = []
        for l in opus_lines:
            s = l.strip()
            s = re.sub(r'^(?:opus|sonnet|haiku):\s*', '', s)
            id_parts.append(s)
        joined = "".join(id_parts)
        self.assertEqual(joined, ",".join(ids),
                         f"folded ids not restorable: {joined!r} != {','.join(ids)!r}")


# ---------------------------------------------------------------------------
# _format_status_from_json 新布局
# ---------------------------------------------------------------------------

class TestStatusFormatFromJson(unittest.TestCase):

    def setUp(self):
        # 隔离真实 HOME：会话身份源默认指向不存在路径，输出确定且不依赖本机会话
        # （CC 注册表 + Codex rollout 两个源都要隔离，只隔离前者仍会读 ~/.codex）。
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self._patcher = patch(
            "core.session_identity.DEFAULT_SESSIONS_DIR",
            Path(tmpdir.name) / "missing-sessions-registry")
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        self._codex_patcher = patch(
            "core.session_identity.DEFAULT_CODEX_SESSIONS_DIR",
            Path(tmpdir.name) / "missing-codex-sessions")
        self._codex_patcher.start()
        self.addCleanup(self._codex_patcher.stop)

    def _make_config(self, td, cfg_dict=None):
        """写 config 文件，返回路径。"""
        path = os.path.join(td, "config.json")
        cfg = cfg_dict or {
            "default_cooldown_seconds": 60,
            "supplies": [{"id": "s1", "protocol": "anthropic", "appkey": "1234", "target_model": "m1"}],
            "routes": [{"id": "r1", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}, "failover": "on"}],
            "strategies": [{"client_token": "cc", "route_id": "r1", "note": "n"}],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return path

    def _mk_log(self, td, rows):
        """写 ACCESS 日志（一行一条），返回路径。

        rows 每项 ``(supply, ok, extra)``；ok=False 时 extra 可给
        ``status`` / ``final_error`` 覆盖默认值。
        """
        path = os.path.join(td, "access.log")
        now = datetime.now()
        out = []
        for i, (supply, ok, extra) in enumerate(rows):
            ts = (now - timedelta(seconds=len(rows) - i)).strftime("%Y-%m-%d %H:%M:%S,") \
                + (now - timedelta(seconds=len(rows) - i)).strftime("%f")[:3]
            e = extra or {}
            tail = (f"source=anthropic operation=messages route=r1 tier=opus "
                    f"supply={supply} provider=legacy_http target_protocol=anthropic "
                    f"conversion_kind=passthrough failover=0 attempts=1 "
                    f"token=cc session=s1 route_failover=0 builtin= "
                    f"budget_retried= budget_truncated=0 stop_reason=end_turn "
                    f"body_error= nudge_rewritten= thinking_strip=0")
            if ok:
                body = (f"ms=3000 status=200 {tail} usage_in=100 usage_out=200 "
                        f"final_error= response_committed=1 stream_integrity=valid "
                        f"terminal_status=completed terminal_reason=end_turn "
                        f"first_event_ms=1000")
            else:
                body = (f"ms=200 status={e.get('status', '500')} {tail} "
                        f"usage_in=0 usage_out=0 final_error={e.get('final_error', '')} "
                        f"response_committed=0 stream_integrity= terminal_status= "
                        f"terminal_reason= first_event_ms=")
            out.append(f"{ts} req_id=r{i:04d} ACCESS {body}")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        return path

    def _make_totals(self, td, combos=None):
        """写 totals 文件，返回路径。"""
        path = os.path.join(td, "totals.json")
        from datetime import datetime, timezone, timedelta
        cst = timezone(timedelta(hours=8))
        today = datetime.now(cst).strftime("%Y-%m-%d")
        data = {"version": 3, "days": {today: {"combos": combos or {}}}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_health_row_counts(self):
        """health 行含 cooldown/supplies/degraded/overrides 计数。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}],
                "routes": [{"id": "r1", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}}],
                "strategies": [{"client_token": "cc", "route_id": "r1", "sidecar_overrides_count": 1}],
                "cooldown": {},
                "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(data, cfg_path, totals_path)
            joined = "\n".join(lines)
            self.assertIn("supply health", joined)
            # 计数项已移除：信息在表内以 cool / fail 行呈现，不重复列出
            self.assertNotIn("cooldown 0/1", joined)
            self.assertNotIn("overrides 1", joined)
            self.assertNotIn("degraded 0", joined)

    def test_fail_supplies_sorted_and_healthy_after(self):
        """坏供给（ok% < 70）按样本量降序排前，健康供给在后。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                "supplies": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
                "routes": [{"id": "r1", "tiers": {"opus": ["s1", "s2", "s3"],
                                                  "sonnet": [], "haiku": []}}],
                "strategies": [],
            }
            cfg_path = self._make_config(td, cfg)
            rows = ([("s1", False, None)] * 8 + [("s1", True, None)] * 2
                    + [("s2", False, None)] * 5 + [("s2", True, None)] * 5
                    + [("s3", False, None)] + [("s3", True, None)] * 9)
            log_path = self._mk_log(td, rows)
            totals_path = self._make_totals(td)
            data = {"supplies": cfg["supplies"], "routes": [], "strategies": [],
                    "cooldown": {}}
            joined = "\n".join(_format_status_from_json(
                data, cfg_path, totals_path, log_path=log_path))
            self.assertIn("supply health", joined)
            self.assertLess(joined.index("s1"), joined.index("s2"))
            s3_line = next(l for l in joined.splitlines() if " s3 " in l)
            self.assertIn("ok", s3_line)

    def test_threshold_boundary_ok_pct_eq_70_is_not_fail(self):
        """ok% == 70.0（fail 30%）不判 fail：阈值是严格小于 70。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {"supplies": [{"id": "s1"}],
                   "routes": [{"id": "r1", "tiers": {"opus": ["s1"],
                                                     "sonnet": [], "haiku": []}}],
                   "strategies": []}
            cfg_path = self._make_config(td, cfg)
            log_path = self._mk_log(td, [("s1", False, None)] * 3
                                      + [("s1", True, None)] * 7)
            totals_path = self._make_totals(td)
            data = {"supplies": cfg["supplies"], "routes": [], "strategies": [],
                    "cooldown": {}}
            joined = "\n".join(_format_status_from_json(
                data, cfg_path, totals_path, log_path=log_path))
            line = next(l for l in joined.splitlines() if " s1 " in l)
            self.assertIn(" ok ", line)
            self.assertNotIn(" fail ", line)

    def test_samples_boundary_five_evaluated_four_is_low(self):
        """n>=5 才判状态；n=4 时标 low 且不给成功率（避免假精度）。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {"supplies": [{"id": "s1"}, {"id": "s2"}],
                   "routes": [{"id": "r1", "tiers": {"opus": ["s1", "s2"],
                                                     "sonnet": [], "haiku": []}}],
                   "strategies": []}
            cfg_path = self._make_config(td, cfg)
            log_path = self._mk_log(td, [("s1", False, None)] * 2
                                      + [("s1", True, None)] * 3
                                      + [("s2", False, None)] * 2
                                      + [("s2", True, None)] * 2)
            totals_path = self._make_totals(td)
            data = {"supplies": cfg["supplies"], "routes": [], "strategies": [],
                    "cooldown": {}}
            joined = "\n".join(_format_status_from_json(
                data, cfg_path, totals_path, log_path=log_path))
            s1_line = next(l for l in joined.splitlines() if " s1 " in l)
            self.assertIn("fail=2", s1_line)   # 2/5 失败，状态仍 ok（阈值 30%）
            self.assertNotIn("%", s1_line, "ok% 列已删除")
            s2_line = next(l for l in joined.splitlines() if " s2 " in l)
            self.assertIn("low", s2_line)
            self.assertIn("fail=2", s2_line)
            self.assertNotIn("%", s2_line)

    def test_cooldown_listed(self):
        """有 cooldown 时列 supply 剩余秒。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td, {
                "default_cooldown_seconds": 60,
                "supplies": [{"id": "s1"}],
                "routes": [{"id": "r1", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}}],
                "strategies": [],
            })
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}], "routes": [], "strategies": [],
                "cooldown": {"s1": {"remain": 45, "reason": "http_429"}}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(data, cfg_path, totals_path)
            joined = "\n".join(lines)
            self.assertIn("cooldown (剩余秒):", joined)
            self.assertIn("s1", joined)
            self.assertIn("45s", joined)
            self.assertIn("http_429", joined)

    def test_cooldown_compact_references_and_safe_summary(self):
        cfg = {
            "supplies": [{"id": "s1"}],
            "routes": [{"id": "openai1", "tiers": {"opus": ["s1", "s1"]}},
                       {"id": "openai2", "tiers": {"opus": ["s1"]}}],
            "strategies": [{"client_token": token, "route_id": rid}
                           for rid, tokens in (("openai1", ("cc", "cdx", "openwrt")),
                                               ("openai2", ("cc", "cdx")))
                           for token in tokens],
        }
        data = {"supplies": cfg["supplies"], "routes": cfg["routes"],
                "strategies": cfg["strategies"], "cooldown": {
                    "s1": {"remain": 45, "reason": "http_400",
                           "status_summary": "不支持的消息内容类型"}}}
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td, cfg)
            lines = _format_status_from_json(data, cfg_path, self._make_totals(td))
        section = lines[lines.index("cooldown (剩余秒):") + 1:]
        self.assertEqual(section, ["  s1                       45s  ← openai1-opus, openai2-opus (http_400: 不支持的消息内容类型)"])
        self.assertNotIn("cc", "\n".join(section))
        self.assertIn("openai1(cc,cdx,openwrt) opus", _supply_refs(cfg)["s1"])

    def test_cooldown_old_snapshots_and_missing_reason(self):
        cfg = {"supplies": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
               "routes": [{"id": "r", "tiers": {"opus": ["s1", "s2"]}}],
               "strategies": []}
        data = {"supplies": cfg["supplies"], "routes": [], "strategies": [],
                "cooldown": {"s1": {"remain": 4, "reason": "http_429"},
                             "s2": 5, "s3": {"remain": 6, "status_summary": "不支持的消息内容类型"}}}
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td, cfg)
            lines = _format_status_from_json(data, cfg_path, self._make_totals(td))
        section = lines[lines.index("cooldown (剩余秒):") + 1:]
        self.assertEqual(section, [
            "  s1                       4s  ← r-opus (http_429)",
            "  s2                       5s  ← r-opus",
            "  s3                       6s  ← 未被引用",
        ])

    def test_config_count_row(self):
        """config 合并行：计数 + mtime 一行，位于 health 行之前（原尾部单行上移）。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}, {"id": "s2"}],
                "routes": [{"id": "r1"}],
                "strategies": [{"client_token": "cc", "route_id": "r1"}],
                "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(data, cfg_path, totals_path)
            joined = "\n".join(lines)
            self.assertIn("config 2 supplies / 1 routes / 1 strategies", joined)
            self.assertRegex(joined, r"（mtime \d{2}-\d{2} \d{2}:\d{2}）")
            self.assertNotIn("default_cooldown", joined)
            # 尾部不再有独立的 config 行：全文只出现一次 "config"
            self.assertEqual(joined.count("config "), 1)

    def test_config_row_first_before_health(self):
        """config 行在 health 行之前（头部区，紧贴进程态首行）。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}], "routes": [{"id": "r1"}],
                "strategies": [], "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(data, cfg_path, totals_path)
            joined = "\n".join(lines)
            self.assertLess(joined.index("config "), joined.index("supply health"))

    def test_all_zero_no_anomaly_sections(self):
        """全 0（无 cooldown/degraded/overrides/缺档）时无异常段。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td, {
                "default_cooldown_seconds": 60,
                "supplies": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
                "routes": [{"id": "r1", "tiers": {"opus": ["s1"], "sonnet": ["s2"], "haiku": ["s3"]}}],
                "strategies": [{"client_token": "cc", "route_id": "r1"}],
            })
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
                "routes": [{"id": "r1"}],
                "strategies": [{"client_token": "cc", "route_id": "r1", "sidecar_overrides_count": 0}],
                "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(data, cfg_path, totals_path)
            joined = "\n".join(lines)
            # 供给段标题在（计数项已移除）
            self.assertIn("supply health", joined)
            self.assertNotIn("cooldown 0/3", joined)
            self.assertNotIn("degraded 0", joined)
            self.assertNotIn("overrides 0", joined)
            # 无异常段标题
            self.assertNotIn("degraded supplies", joined)
            self.assertNotIn("unmatched:", joined)

    def test_degraded_count_matches_visible_fail_rows(self):
        """标题里的 degraded 必须等于表内 fail 行数（同口径、同窗口）。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {"supplies": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}],
                   "routes": [{"id": "r1", "tiers": {"opus": ["s1", "s2", "s3"],
                                                     "sonnet": [], "haiku": []}}],
                   "strategies": []}
            cfg_path = self._make_config(td, cfg)
            log_path = self._mk_log(td, [("s1", False, None)] * 8
                                      + [("s1", True, None)] * 2      # 20% ok → fail
                                      + [("s2", False, None)] * 6
                                      + [("s2", True, None)] * 4      # 40% ok → fail
                                      + [("s3", True, None)] * 9)     # 100% → ok
            totals_path = self._make_totals(td)
            data = {"supplies": cfg["supplies"], "routes": [], "strategies": [],
                    "cooldown": {}}
            joined = "\n".join(_format_status_from_json(
                data, cfg_path, totals_path, log_path=log_path))
            title = next(l for l in joined.splitlines() if l.startswith("supply health"))
            body = [l for l in joined.splitlines()
                    if l.startswith("  ") and " fail " in l]
            self.assertEqual(len(body), 2, body)
            self.assertNotIn("degraded 2", title, "标题不再列计数")
            self.assertNotIn("degraded supplies", joined)

    def test_cooldown_count_matches_visible_cool_rows(self):
        """标题里的 cooldown 计数与表内 cool 行同源。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {"supplies": [{"id": "s1"}, {"id": "s2"}],
                   "routes": [{"id": "r1", "tiers": {"opus": ["s1", "s2"],
                                                     "sonnet": [], "haiku": []}}],
                   "strategies": []}
            cfg_path = self._make_config(td, cfg)
            log_path = self._mk_log(td, [("s1", True, None)] * 6)
            totals_path = self._make_totals(td)
            data = {"supplies": cfg["supplies"], "routes": [], "strategies": [],
                    "cooldown": {"s1": {"remain": 42, "reason": "http_429"}}}
            joined = "\n".join(_format_status_from_json(
                data, cfg_path, totals_path, log_path=log_path))
            title = next(l for l in joined.splitlines() if l.startswith("supply health"))
            self.assertNotIn("cooldown 1/2", title, "标题不再列计数")
            cool_rows = [l for l in joined.splitlines() if "cool 42s" in l]
            self.assertEqual(len(cool_rows), 1, cool_rows)

    def test_supplies_section_omits_reference_annotations(self):
        """供给段按设计不显示「被谁引用」；引用关系仅保留在 cooldown 段。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = {"supplies": [{"id": "s1"}],
                   "routes": [{"id": "r1", "tiers": {"opus": ["s1"],
                                                     "sonnet": [], "haiku": []}}],
                   "strategies": [{"client_token": "cc", "route_id": "r1"}]}
            cfg_path = self._make_config(td, cfg)
            log_path = self._mk_log(td, [("s1", True, None)] * 6)
            totals_path = self._make_totals(td)
            data = {"supplies": cfg["supplies"], "routes": [{"id": "r1"}],
                    "strategies": [{"client_token": "cc", "route_id": "r1"}],
                    "cooldown": {}}
            joined = "\n".join(_format_status_from_json(
                data, cfg_path, totals_path, log_path=log_path))
            section = joined.split("supply health")[1].split("\n\n")[0]
            self.assertNotIn("r1(cc)", section)
            self.assertNotIn("←", section)


# ---------------------------------------------------------------------------
# 脱敏统一
# ---------------------------------------------------------------------------

class TestMaskAppkey(unittest.TestCase):

    def test_empty_appkey_shows_kong(self):
        self.assertEqual(mask_appkey(""), "(空)")

    def test_short_appkey_shows_tail4(self):
        self.assertEqual(mask_appkey("1234"), "...1234")

    def test_long_appkey_shows_tail4(self):
        self.assertEqual(mask_appkey("1907340802784210956"), "...0956")

    def test_normalize_supply_config_source(self):
        """config 原生 supply（含 appkey）→ 脱敏走 mask_appkey。"""
        d = {"id": "s1", "protocol": "anthropic", "appkey": "1234567890956", "target_model": "m1"}
        norm = normalize_supply(d)
        self.assertEqual(norm["key_masked"], "...0956")

    def test_normalize_supply_server_source(self):
        """server status JSON（appkey_tail4）→ 脱敏一致。"""
        d = {"id": "s1", "protocol": "anthropic", "appkey_tail4": "0956", "target_model": "m1"}
        norm = normalize_supply(d)
        self.assertEqual(norm["key_masked"], "...0956")

    def test_normalize_supply_empty_appkey(self):
        """空 appkey → (空)。"""
        d = {"id": "s1", "protocol": "anthropic", "appkey": "", "target_model": "m1"}
        norm = normalize_supply(d)
        self.assertEqual(norm["key_masked"], "(空)")


# ---------------------------------------------------------------------------
# 菜单冒烟（单源化回归）
# ---------------------------------------------------------------------------

class TestMenuSmoke(unittest.TestCase):

    def _run_list(self, func_name, cfg):
        """redirect_stdout 调 _config_ops 的 list 函数，返回输出字符串。"""
        from core.cli import _config_ops
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(cfg, f)
            cfg_path = f.name
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                with patch.object(_config_ops, "done", lambda x: None):
                    func = getattr(_config_ops, func_name)
                    func(cfg_path)
            return buf.getvalue()
        finally:
            os.unlink(cfg_path)

    def test_supply_list_non_empty_with_ids(self):
        cfg = {"supplies": [{"id": "s1", "protocol": "anthropic", "appkey": "1234", "target_model": "m1"}],
               "routes": [], "strategies": []}
        out = self._run_list("supply_list", cfg)
        self.assertIn("s1", out)
        self.assertIn("anthropic", out)

    def test_route_list_non_empty_with_ids(self):
        cfg = {"supplies": [],
               "routes": [{"id": "r1", "tiers": {"opus": ["s1"], "sonnet": [], "haiku": []}, "failover": "on"}],
               "strategies": []}
        out = self._run_list("route_list", cfg)
        self.assertIn("r1", out)
        self.assertIn("s1", out)

    def test_strategy_list_non_empty_with_tokens(self):
        cfg = {"supplies": [], "routes": [],
               "strategies": [{"client_token": "cc", "route_id": "r1", "note": "test"}]}
        out = self._run_list("strategy_list", cfg)
        self.assertIn("cc", out)
        self.assertIn("r1", out)

    def test_format_supplies_menu_preset(self):
        """MENU preset 直接调用不崩。"""
        supplies = [{"id": "s1", "protocol": "anthropic", "appkey": "1234", "target_model": "m1"}]
        lines = format_supplies(supplies, preset="MENU")
        self.assertEqual(len(lines), 1)
        self.assertIn("s1", lines[0])

    def test_format_strategies_menu_style(self):
        """menu style 直接调用不崩。"""
        strategies = [{"client_token": "cc", "route_id": "r1", "note": "test"}]
        lines = format_strategies(strategies, style="menu")
        self.assertEqual(len(lines), 1)
        self.assertIn("cc", lines[0])


# ---------------------------------------------------------------------------
# strategy_route_desc 迁入验证
# ---------------------------------------------------------------------------

class TestStrategyRouteDesc(unittest.TestCase):

    def test_single_route_id(self):
        self.assertEqual(strategy_route_desc({"route_id": "nation1"}), "nation1")

    def test_pool(self):
        st = {"route_pool": [{"route_id": "nation1", "weight": 1}, {"route_id": "nation2", "weight": 2}]}
        self.assertEqual(strategy_route_desc(st), "pool[nation1:1,nation2:2]")

    def test_no_route(self):
        self.assertEqual(strategy_route_desc({}), "?")


# ---------------------------------------------------------------------------
# parse_access_line
# ---------------------------------------------------------------------------

class TestParseAccessLine(unittest.TestCase):

    def _make_line(self, *, ts=None, req_id="abc12345", status="200",
                   session="2896beec-d221-4013-a073-1ae74010a865",
                   route="nation1", tier="opus", supply="kimi-k3-sankuai-3339",
                   failover="0", route_failover="0", builtin="",
                   final_error="", source="anthropic"):
        if ts is None:
            ts = datetime.now()
        ts_str = ts.strftime("%Y-%m-%d %H:%M:%S,") + ts.strftime("%f")[:3]
        return (f"{ts_str} req_id={req_id} ACCESS ms=1000 status={status}"
                f" source={source} route={route} tier={tier} supply={supply}"
                f" failover={failover} attempts=1 usage_in=10 usage_out=5"
                f" token=cc session={session}"
                f" route_failover={route_failover} builtin={builtin}"
                f" budget_retried= budget_truncated=0 stop_reason=end_turn"
                f" final_error={final_error}")

    def test_normal_line_parses_all_fields(self):
        line = self._make_line(status="200", session="abc12345-6789",
                               route="nation2", tier="sonnet",
                               supply="glm-52-sankuai-3339", failover="1",
                               route_failover="0", final_error="")
        r = parse_access_line(line)
        self.assertIsNotNone(r)
        self.assertEqual(r["status"], "200")
        self.assertEqual(r["session"], "abc12345-6789")
        self.assertEqual(r["route"], "nation2")
        self.assertEqual(r["tier"], "sonnet")
        self.assertEqual(r["supply"], "glm-52-sankuai-3339")
        self.assertEqual(r["failover"], "1")
        self.assertEqual(r["route_failover"], "0")
        self.assertEqual(r["req_id"], "abc12345")
        self.assertEqual(r["builtin"], "")
        self.assertEqual(r["final_error"], "")
        self.assertIsInstance(r["ts"], datetime)

    def test_non_access_line_returns_none(self):
        """WARNING/INFO 行 → None。"""
        line = "2026-08-08 22:55:00,785 WARNING something happened"
        self.assertIsNone(parse_access_line(line))

    def test_bad_timestamp_returns_none(self):
        """坏时间戳 → None。"""
        line = "not-a-date req_id=abc ACCESS ms=1000 status=200"
        self.assertIsNone(parse_access_line(line))

    def test_truncated_tail_line_returns_none(self):
        """缺尾字段的截尾行 → None（找不到 ACCESS 标记）或容忍缺字段。"""
        # 有 ACCESS 标记但缺尾字段 → 仍解析，缺字段返回空串
        line = "2026-08-08 22:55:00,785 req_id=abc ACCESS ms=1000 status=200"
        r = parse_access_line(line)
        self.assertIsNotNone(r)
        self.assertEqual(r["status"], "200")
        self.assertEqual(r["session"], "")  # 缺失字段
        self.assertEqual(r["route"], "")

    def test_stream_integrity_fields(self):
        line = self._make_line() + (" response_committed=1 stream_integrity=invalid"
                                    " terminal_status=open terminal_reason=empty_stream first_event_ms=12")
        r = parse_access_line(line)
        self.assertEqual(r["stream_integrity"], "invalid")
        self.assertEqual(r["terminal_reason"], "empty_stream")
        self.assertEqual(r["first_event_ms"], "12")

    def test_route_failover_not_mistaken_for_failover(self):
        """route_failover= 含子串 failover=——精确 key 匹配不误命中。"""
        line = self._make_line(failover="0", route_failover="1")
        r = parse_access_line(line)
        self.assertIsNotNone(r)
        self.assertEqual(r["failover"], "0")
        self.assertEqual(r["route_failover"], "1")

    def test_builtin_route_field(self):
        """builtin=route 行正确解析。"""
        line = self._make_line(builtin="route", supply="(builtin)",
                               session="abc-def")
        r = parse_access_line(line)
        self.assertIsNotNone(r)
        self.assertEqual(r["builtin"], "route")

    def test_stacktrace_line_returns_none(self):
        """多行 stacktrace 非 ACCESS 行 → None。"""
        line = '  File "/some/path.py", line 123, in handle'
        self.assertIsNone(parse_access_line(line))

    def test_empty_session(self):
        """空 session= 行正确解析为空串。"""
        line = self._make_line(session="")
        r = parse_access_line(line)
        self.assertIsNotNone(r)
        self.assertEqual(r["session"], "")


# ---------------------------------------------------------------------------
# load_active_sessions
# ---------------------------------------------------------------------------

class TestLoadActiveSessions(unittest.TestCase):

    def _make_access_line(self, *, ts, req_id="abc12345", status="200",
                          session="2896beec-d221-4013-a073-1ae74010a865",
                          route="nation1", tier="opus",
                          supply="kimi-k3-sankuai-3339",
                          failover="0", route_failover="0", builtin="",
                          final_error="", source="anthropic"):
        ts_str = ts.strftime("%Y-%m-%d %H:%M:%S,") + ts.strftime("%f")[:3]
        return (f"{ts_str} req_id={req_id} ACCESS ms=1000 status={status}"
                f" source={source} route={route} tier={tier} supply={supply}"
                f" failover={failover} attempts=1 usage_in=10 usage_out=5"
                f" token=cc session={session}"
                f" route_failover={route_failover} builtin={builtin}"
                f" budget_retried= budget_truncated=0 stop_reason=end_turn"
                f" final_error={final_error}")

    def _write_log(self, td, lines_text):
        path = os.path.join(td, "test.log")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines_text))
        return path

    def test_window_filter_excludes_old_lines(self):
        """31min 前的行被排除，29min 内的行保留。"""
        now = datetime.now()
        old_ts = now - timedelta(minutes=31)
        new_ts = now - timedelta(minutes=5)
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                self._make_access_line(ts=old_ts, req_id="old001"),
                self._make_access_line(ts=new_ts, req_id="new001"),
            ])
            result = load_active_sessions(path, now=now)
        self.assertFalse(result["log_missing"])
        sessions = result["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertIn("2896beec-d221-4013-a073-1ae74010a865", sessions)
        self.assertEqual(sessions["2896beec-d221-4013-a073-1ae74010a865"]["n"], 1)

    def test_grouping_aggregates_n_fail_fo(self):
        """多行同 session 聚合 n/fail/fo 正确。"""
        now = datetime.now()
        sid = "test-sess-001"
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=10),
                                       req_id="r1", status="200",
                                       session=sid, failover="0"),
                self._make_access_line(ts=now - timedelta(minutes=8),
                                       req_id="r2", status="501",
                                       session=sid, failover="1"),
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       req_id="r3", status="200",
                                       session=sid, failover="0",
                                       route_failover="1"),
            ])
            result = load_active_sessions(path, now=now)
        agg = result["sessions"][sid]
        self.assertEqual(agg["n"], 3)
        self.assertEqual(agg["fail"], 1)  # 只有一行 501
        self.assertEqual(agg["fo"], 2)   # failover=1 + route_failover=1
        self.assertEqual(agg["last_status"], "200")  # 最后一行 200
        self.assertEqual(agg["last_req_id"], "r3")

    def test_empty_session_grouped_as_none(self):
        """空串 session 聚成 (none) 桶。"""
        now = datetime.now()
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session="", status="501",
                                       req_id="none001"),
            ])
            result = load_active_sessions(path, now=now)
        self.assertIn("(none)", result["sessions"])
        agg = result["sessions"]["(none)"]
        self.assertEqual(agg["n"], 1)
        self.assertEqual(agg["fail"], 1)

    def test_builtin_route_counts_active_not_stats(self):
        """builtin=route 行计入活跃、不计入 n/fail/fo。"""
        now = datetime.now()
        sid = "builtin-only-sess"
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid, builtin="route",
                                       supply="(builtin)", req_id="b1"),
            ])
            result = load_active_sessions(path, now=now)
        self.assertIn(sid, result["sessions"])
        agg = result["sessions"][sid]
        self.assertEqual(agg["n"], 0)
        self.assertEqual(agg["fail"], 0)
        self.assertEqual(agg["fo"], 0)
        self.assertTrue(agg["builtin_only"])
        # last_ts 应有值（用于活跃判定）
        self.assertIsNotNone(agg["last_ts"])

    def test_builtin_then_normal_makes_not_builtin_only(self):
        """builtin 行 + 非 builtin 行 → builtin_only=False，统计走非 builtin。"""
        now = datetime.now()
        sid = "mixed-sess"
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=10),
                                       session=sid, builtin="route",
                                       supply="(builtin)", req_id="b1"),
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid, status="200",
                                       req_id="n1"),
            ])
            result = load_active_sessions(path, now=now)
        agg = result["sessions"][sid]
        self.assertFalse(agg["builtin_only"])
        self.assertEqual(agg["n"], 1)
        self.assertEqual(agg["last_req_id"], "n1")

    def test_file_missing_returns_log_missing(self):
        """文件缺失 → log_missing=True。"""
        with tempfile.TemporaryDirectory() as td:
            result = load_active_sessions(os.path.join(td, "missing", "test.log"))
        self.assertTrue(result["log_missing"])
        self.assertEqual(result["sessions"], {})

    def test_truncated_flag_when_buffer_starts_in_window(self):
        """文件 > tail_bytes 且首条可解析行在窗口内 → truncated=True。"""
        now = datetime.now()
        new_ts = now - timedelta(minutes=5)
        # 写多行日志，tail_bytes 设小使 buffer 内首条行仍在窗口内
        lines = [
            self._make_access_line(ts=new_ts, req_id=f"trunc{i:02d}")
            for i in range(5)
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, lines)
            # 每行约 328 字节，5 行约 1640 字节；tail_bytes 须 > 单行长，
            # 否则 seek 后 readline 吞掉残行、buffer 无完整行可解析。
            # 700 → 保留末尾 2 条完整行（ts 在窗口内）→ truncated=True
            result = load_active_sessions(path, now=now, tail_bytes=700)
        self.assertTrue(result["truncated"])

    def test_not_truncated_when_buffer_starts_before_window(self):
        """文件 > tail_bytes 但首条行在窗口外 → truncated=False。"""
        now = datetime.now()
        old_ts = now - timedelta(minutes=60)
        new_ts = now - timedelta(minutes=5)
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                self._make_access_line(ts=old_ts, req_id="old01"),
                self._make_access_line(ts=new_ts, req_id="new01"),
            ])
            result = load_active_sessions(path, now=now, tail_bytes=50)
        self.assertFalse(result["truncated"])

    def test_non_access_lines_ignored(self):
        """WARNING/stacktrace 行被忽略，不崩。"""
        now = datetime.now()
        ts_str = now.strftime("%Y-%m-%d %H:%M:%S,") + now.strftime("%f")[:3]
        with tempfile.TemporaryDirectory() as td:
            path = self._write_log(td, [
                f"{ts_str} WARNING some warning message",
                "  File '/path.py', line 123, in func",
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       req_id="good01"),
            ])
            result = load_active_sessions(path, now=now)
        self.assertEqual(len(result["sessions"]), 1)
        agg = list(result["sessions"].values())[0]
        self.assertEqual(agg["n"], 1)


# ---------------------------------------------------------------------------
# _format_active_sessions（状态判定 + 排序 + 渲染 + 80 列）
# ---------------------------------------------------------------------------

class TestFormatActiveSessions(unittest.TestCase):

    def _make_result(self, sessions_dict, *, truncated=False, log_missing=False):
        return {"sessions": sessions_dict, "truncated": truncated,
                "log_missing": log_missing}

    def _make_agg(self, *, n=1, fail=0, fo=0, last_status="200",
                  last_ts=None, last_route="nation1", last_tier="opus",
                  last_supply="kimi-k3-sankuai-3339",
                  last_error="", last_req_id="abc12345",
                  builtin_only=False, chains=None, routes=None):
        if last_ts is None:
            last_ts = datetime.now() - timedelta(minutes=5)
        if chains is None:
            chains = {(last_tier, last_supply): n} if n else {}
        if routes is None:
            routes = {last_route: n} if n else {}
        return {
            "n": n, "fail": fail, "fo": fo,
            "last_ts": last_ts, "last_status": last_status,
            "last_route": last_route, "last_tier": last_tier,
            "last_supply": last_supply, "last_error": last_error,
            "last_req_id": last_req_id, "builtin_only": builtin_only,
            "chains": chains, "routes": routes,
        }

    def test_fail_state_when_last_non_200(self):
        """末次非 200 → FAIL。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            n=2, fail=2, last_status="501",
            last_error="unsupported_source=chat_target=anthropic",
            last_req_id="deadbeef")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("FAIL", joined)
        self.assertIn("deadbeef", joined)

    def test_warn_state_when_fail_but_last_200(self):
        """末次 200 但窗口内有 fail → warn。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            n=3, fail=1, last_status="200")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("warn", joined)

    def test_warn_state_when_fo_gt_zero(self):
        """末次 200 全无 fail 但 fo>0 → warn。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            n=2, fail=0, fo=1, last_status="200")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("warn", joined)

    def test_ok_state_all_200(self):
        """全 200 无 failover → ok。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            n=5, fail=0, fo=0, last_status="200")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("ok", joined)
        self.assertNotIn("warn", joined)
        self.assertNotIn("FAIL", joined)

    def test_builtin_only_state_ok_with_note(self):
        """仅 builtin → ok + 行尾注（仅 $route)。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            builtin_only=True, last_status="200",
            last_supply="(builtin)")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("ok", joined)
        self.assertIn("n=0", joined)
        self.assertIn("（仅 $route)", joined)

    def test_fail_sorted_before_ok(self):
        """FAIL 排在 ok 之前。"""
        sessions = {
            "aaa11111-xxxx": self._make_agg(n=5, fail=0, last_status="200"),
            "bbb22222-xxxx": self._make_agg(
                n=2, fail=2, last_status="501",
                last_error="err", last_req_id="r1"),
        }
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        # bbb22222 (FAIL) 在 aaa11111 (ok) 之前
        self.assertLess(joined.index("bbb22222"), joined.index("aaa11111"))

    def test_warn_sorted_between_fail_and_ok(self):
        """warn 排在 FAIL 和 ok 之间。"""
        sessions = {
            "aaa11111-xxxx": self._make_agg(n=5, fail=0, last_status="200"),
            "bbb22222-xxxx": self._make_agg(
                n=2, fail=2, last_status="501",
                last_error="err", last_req_id="r1"),
            "ccc33333-xxxx": self._make_agg(n=3, fail=1, last_status="200"),
        }
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertLess(joined.index("bbb22222"), joined.index("ccc33333"))
        self.assertLess(joined.index("ccc33333"), joined.index("aaa11111"))

    def test_same_state_sorted_by_ts_desc(self):
        """同档按最近请求时间倒序（新的在前）。"""
        now = datetime.now()
        sessions = {
            "aaa11111-xxxx": self._make_agg(
                n=5, last_ts=now - timedelta(minutes=10)),
            "bbb22222-xxxx": self._make_agg(
                n=3, last_ts=now - timedelta(minutes=2)),
        }
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        # bbb22222 (2min ago) 在 aaa11111 (10min ago) 之前
        self.assertLess(joined.index("bbb22222"), joined.index("aaa11111"))

    def test_err_continuation_line_has_req_id(self):
        """FAIL 行的 err 续行含 req=短id。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            n=2, fail=2, last_status="501",
            last_error="unsupported_source=chat_target=anthropic",
            last_req_id="deadbeef")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("err:", joined)
        self.assertIn("req=deadbeef", joined)

    def test_chain_distribution_route_plain(self):
        """route 后不带 strategy token 括注（[client] 标注已覆盖该信息）。"""
        sessions = {"abc12345-xxxx": self._make_agg(
            n=10,
            chains={("sonnet", "glm-52-sankuai-3339"): 6,
                    ("opus", "kimi-k3-sankuai-3339"): 4},
            routes={"nation1": 10})}
        cfg = {"routes": [{"id": "nation1", "tiers": {}}],
               "strategies": [{"client_token": "cc",
                               "route_pool": [{"route_id": "nation1", "weight": 1}]}]}
        lines = _format_active_sessions(self._make_result(sessions), cfg)
        joined = "\n".join(lines)
        self.assertIn("[nation1]", joined)
        self.assertNotIn("nation1(", joined)
        self.assertIn("sonnet/glm-52-sankuai-3339(60%)", joined)
        self.assertIn("opus/kimi-k3-sankuai-3339(40%)", joined)
        # 分布降序：sonnet(60%) 在 opus(40%) 前
        self.assertLess(joined.index("sonnet/"), joined.index("opus/kimi"))

    def test_unselected_supply_shows_tier_and_keeps_percentage(self):
        sessions = {"abc12345-xxxx": self._make_agg(
            n=12, fail=7, fo=8,
            chains={("haiku", ""): 6,
                    ("haiku", "ds-flash-frdy-3339"): 5,
                    ("haiku", "ds-flash-frdy-2023"): 1})}
        output = "\n".join(_format_active_sessions(self._make_result(sessions)))
        self.assertIn("haiku/unselected(50%)  haiku/ds-flash-frdy-3339(42%)  haiku/ds-flash-frdy-2023(8%)", output)
        self.assertIn("n=12", output)
        self.assertIn("fail=7", output)
        self.assertIn("fo=8", output)

    def test_none_bucket_shown_as_none(self):
        """(none) 桶显示为 (none)。"""
        sessions = {"(none)": self._make_agg(
            n=2, fail=2, last_status="501",
            last_error="err", last_req_id="r1")}
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("(none)", joined)

    def test_zero_active_shows_no_activity(self):
        """零活跃 → 单行降级文案。"""
        lines = _format_active_sessions(self._make_result({}))
        self.assertEqual(len(lines), 1)
        self.assertIn("无活跃请求", lines[0])

    def test_log_missing_shows_missing(self):
        """日志缺失 → 单行降级文案。"""
        lines = _format_active_sessions(self._make_result(
            {}, log_missing=True))
        self.assertEqual(len(lines), 1)
        self.assertIn("日志文件缺失", lines[0])

    def test_truncated_header_has_hint(self):
        """截断时 header 追加提示。"""
        sessions = {"abc12345-xxxx": self._make_agg(n=1)}
        lines = _format_active_sessions(self._make_result(
            sessions, truncated=True))
        self.assertIn("窗口数据可能被截断", lines[0])

    def test_header_counts(self):
        """header 含总数和分档计数。"""
        sessions = {
            "aaa11111-xxxx": self._make_agg(n=5, fail=0, last_status="200"),
            "bbb22222-xxxx": self._make_agg(
                n=2, fail=2, last_status="501",
                last_error="err", last_req_id="r1"),
            "ccc33333-xxxx": self._make_agg(n=3, fail=1, last_status="200"),
        }
        lines = _format_active_sessions(self._make_result(sessions))
        header = lines[0]
        self.assertIn("3", header)
        self.assertIn("1 ok", header)
        self.assertIn("1 warn", header)
        self.assertIn("1 FAIL", header)

    def test_full_supply_ids_are_not_shortened(self):
        """链路展示完整 supply id；不再有 80 列上限（完整 id 必然超宽）。"""
        now = datetime.now()
        sessions = {
            "2896beec-d221-4013-a073-1ae74010a865": self._make_agg(
                n=87, fail=0, fo=0, last_status="200",
                last_ts=now - timedelta(minutes=2),
                last_route="nation1", last_tier="sonnet",
                last_supply="glm-52-sankuai-3339"),
            "1a09afa5-7300-4f41-b661-b6b7e7058026": self._make_agg(
                n=15, fail=2, fo=1, last_status="200",
                last_ts=now - timedelta(minutes=5),
                last_route="nation2", last_tier="sonnet",
                last_supply="glm-52-sankuai-3339"),
            "(none)": self._make_agg(
                n=2, fail=2, fo=0, last_status="501",
                last_ts=now - timedelta(minutes=3),
                last_error="unsupported_source=chat_target=anthropic",
                last_req_id="a9bc1b0e",
                last_route="nation1", last_tier="opus",
                last_supply="kimi-k3-sankuai-3339"),
        }
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("sonnet/glm-52-sankuai-3339(", joined)
        self.assertIn("opus/kimi-k3-sankuai-3339(", joined)
        self.assertNotIn("glm-52-3339(", joined)

    def test_fo_always_rendered_including_zero(self):
        """fo= 恒显示（含 0）：它是表格的一列，缺值会让其后各列错位。"""
        sessions_with_fo = {
            "aaa11111-xxxx": self._make_agg(n=3, fail=1, fo=2,
                                            last_status="200"),
        }
        joined = "\n".join(_format_active_sessions(self._make_result(sessions_with_fo)))
        self.assertIn("fo=2", joined)

        sessions_no_fo = {
            "bbb22222-xxxx": self._make_agg(n=3, fail=0, fo=0,
                                            last_status="200"),
        }
        joined = "\n".join(_format_active_sessions(self._make_result(sessions_no_fo)))
        self.assertIn("fo=0", joined)

        # 对齐核心：fo 位数变化时，其后时间列不能被推走
        wide = {"aaa11111-xxxx": self._make_agg(n=3, fail=1, fo=12,
                                                last_status="200"),
                "bbb22222-xxxx": self._make_agg(n=3, fail=0, fo=0,
                                                last_status="200")}
        rows = [l for l in _format_active_sessions(self._make_result(wide))
                if "n=3" in l]
        self.assertEqual(len(rows), 2, rows)
        # fo 单元格右对齐：右边缘一致（左边缘因位数不同而不同，属预期）
        self.assertEqual(rows[0].index("fo=") + len("fo=12"),
                         rows[1].index("fo=") + len("fo=0"),
                         f"fo= 右边缘未对齐:\n{rows[0]!r}\n{rows[1]!r}")
        # 其后时间列必须同列（这才是用户抱怨的错位）
        import re as _re
        ts0 = _re.search(r"\d\d:\d\d", rows[0]).group(0)
        ts1 = _re.search(r"\d\d:\d\d", rows[1]).group(0)
        self.assertEqual(ts0, ts1, f"时间列取值不一致: {ts0!r} vs {ts1!r}")
        self.assertEqual(rows[0].index(ts0), rows[1].index(ts0),
                         f"时间列被 fo 位数推走:\n{rows[0]!r}\n{rows[1]!r}")

    def test_max_20_rows_cap(self):
        """超过 20 个 session 时显示上限 + 另有 N 个。"""
        sessions = {}
        for i in range(25):
            sid = f"sess{i:04d}-xxxx-yyyy-zzzz"
            sessions[sid] = self._make_agg(n=1)
        lines = _format_active_sessions(self._make_result(sessions))
        joined = "\n".join(lines)
        self.assertIn("另有 5 个 session", joined)


# ---------------------------------------------------------------------------
# _format_status_from_json 端到端（session 段位置）
# ---------------------------------------------------------------------------

class TestStatusFormatWithSessions(unittest.TestCase):

    def setUp(self):
        # 隔离真实 HOME：默认注册表指向不存在路径（未命中 → 纯 uuid8，
        # 输出确定性）；需要 name 标注的用例显式传 sessions_dir 注入临时注册表。
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self._patcher = patch(
            "core.session_identity.DEFAULT_SESSIONS_DIR",
            Path(tmpdir.name) / "missing-sessions-registry")
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        # Codex rollout 同理：默认指向不存在路径，避免读到真实 ~/.codex/sessions。
        self._codex_patcher = patch(
            "core.session_identity.DEFAULT_CODEX_SESSIONS_DIR",
            Path(tmpdir.name) / "missing-codex-sessions")
        self._codex_patcher.start()
        self.addCleanup(self._codex_patcher.stop)

    def _make_config(self, td, cfg_dict=None):
        path = os.path.join(td, "config.json")
        cfg = cfg_dict or {
            "default_cooldown_seconds": 60,
            "supplies": [{"id": "s1", "protocol": "anthropic",
                          "appkey": "1234", "target_model": "m1"}],
            "routes": [{"id": "r1", "tiers": {"opus": ["s1"],
                        "sonnet": [], "haiku": []}, "failover": "on"}],
            "strategies": [{"client_token": "cc", "route_id": "r1",
                            "note": "n"}],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return path

    def _make_totals(self, td, combos=None):
        path = os.path.join(td, "totals.json")
        cst = timezone(timedelta(hours=8))
        today = datetime.now(cst).strftime("%Y-%m-%d")
        data = {"version": 3, "days": {today: {"combos": combos or {}}}}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def _make_log(self, td, lines_text):
        path = os.path.join(td, "test.log")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines_text))
        return path

    def _make_access_line(self, *, ts, req_id="abc12345", status="200",
                          session="2896beec-d221-4013-a073-1ae74010a865",
                          route="nation1", tier="opus",
                          supply="kimi-k3-sankuai-3339",
                          failover="0", route_failover="0", builtin="",
                          final_error="", source="anthropic", token="cc"):
        ts_str = ts.strftime("%Y-%m-%d %H:%M:%S,") + ts.strftime("%f")[:3]
        return (f"{ts_str} req_id={req_id} ACCESS ms=1000 status={status}"
                f" source={source} route={route} tier={tier} supply={supply}"
                f" failover={failover} attempts=1 usage_in=10 usage_out=5"
                f" token={token} session={session}"
                f" route_failover={route_failover} builtin={builtin}"
                f" budget_retried= budget_truncated=0 stop_reason=end_turn"
                f" final_error={final_error}")

    def test_session_section_after_health_before_degraded(self):
        """session 段位于 health 行之后、异常段之前。"""
        now = datetime.now()
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(
                    ts=now - timedelta(minutes=5),
                    session="abc12345-6789-abcd",
                    status="200", req_id="r1"),
            ])
            data = {
                "supplies": [{"id": "s1"}],
                "routes": [{"id": "r1", "tiers": {"opus": ["s1"],
                            "sonnet": [], "haiku": []}}],
                "strategies": [{"client_token": "cc", "route_id": "r1",
                                "sidecar_overrides_count": 0}],
                "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(
                data, cfg_path, totals_path, log_path)
        joined = "\n".join(lines)
        # config 行（头部）→ health 行 → session 段
        self.assertLess(joined.index("config "), joined.index("supply health"))
        self.assertLess(joined.index("supply health"), joined.index("active sessions"))

    def test_no_log_path_no_session_section(self):
        """不传 log_path 时不展示 session 段（兼容已有调用）。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}], "routes": [], "strategies": [],
                "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(data, cfg_path, totals_path)
        joined = "\n".join(lines)
        self.assertNotIn("active sessions", joined)

    def test_log_missing_shows_missing_line(self):
        """log_path 指向不存在文件 → 展示"日志文件缺失"。"""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            data = {
                "supplies": [{"id": "s1"}], "routes": [], "strategies": [],
                "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(
                data, cfg_path, totals_path, os.path.join(td, "missing.log"))
        joined = "\n".join(lines)
        self.assertIn("日志文件缺失", joined)

    def test_zero_active_shows_no_activity(self):
        """有日志但无活跃 session → 展示"无活跃请求"。"""
        now = datetime.now()
        old_ts = now - timedelta(minutes=60)
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=old_ts, req_id="old01"),
            ])
            data = {
                "supplies": [{"id": "s1"}], "routes": [], "strategies": [],
                "cooldown": {}, "default_cooldown_seconds": 60,
            }
            lines = _format_status_from_json(
                data, cfg_path, totals_path, log_path)
        joined = "\n".join(lines)
        self.assertIn("无活跃请求", joined)

    # -----------------------------------------------------------------
    # session name 标注（~/.claude/sessions 注册快照 join，注入测试路径）
    # -----------------------------------------------------------------

    def _make_registry(self, td, entries):
        """写临时 session 注册表目录，返回路径。"""
        d = os.path.join(td, "sessions")
        os.makedirs(d, exist_ok=True)
        for i, e in enumerate(entries):
            with open(os.path.join(d, f"{2000 + i}.json"), "w",
                      encoding="utf-8") as f:
                json.dump(e, f)
        return d

    def _status_data(self):
        return {
            "supplies": [{"id": "s1"}], "routes": [], "strategies": [],
            "cooldown": {}, "default_cooldown_seconds": 60,
        }

    def test_claudian_title_overrides_native_in_status(self):
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [self._make_access_line(ts=datetime.now(), session=sid)])
            registry = self._make_registry(td, [{"sessionId": sid, "name": "native-name"}])
            title_dir = Path(td) / "titles"
            title_dir.mkdir()
            (title_dir / "conv-1.meta.json").write_text(json.dumps({
                "title": "项目标题", "updatedAt": 1, "sessionId": sid,
            }, indent=2, ensure_ascii=False), encoding="utf-8")
            with patch("core.claudian_titles.DEFAULT_CLAUDIAN_SESSIONS_DIR", title_dir):
                lines = _format_status_from_json(self._status_data(), cfg_path, totals_path, log_path,
                                                 sessions_dir=registry)
        self.assertTrue(any(line.startswith("  项目标题 · b6ceb46d ") for line in lines))
        self.assertNotIn("native-name", "\n".join(lines))

    def test_visible_selected_title_is_checked_not_overridden_native(self):
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        agg = TestFormatActiveSessions()._make_agg()
        result = {"sessions": {sid: agg}, "truncated": False, "log_missing": False}
        with self.assertRaises(StatusReferenceConflict):
            _format_active_sessions(result, session_names={sid: "safe"},
                                    session_titles={sid: "0"}, forbidden_reference_token="0")
        lines = _format_active_sessions(result, session_names={sid: "0"},
                                        session_titles={sid: "safe"}, forbidden_reference_token="0")
        self.assertTrue(any("safe · b6ceb46d" in line for line in lines))

    def test_named_session_annotated(self):
        """注册表命中 → 行首 `name · uuid8`；段标题不再附加来源说明。"""
        now = datetime.now()
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid),
            ])
            sessions_dir = self._make_registry(td, [{
                "pid": 1, "sessionId": sid, "name": "notevault-42",
                "procStart": "Mon Aug 24 03:42:10 2026",
            }])
            lines = _format_status_from_json(
                self._status_data(), cfg_path, totals_path, log_path,
                sessions_dir=sessions_dir)
        joined = "\n".join(lines)
        self.assertIn("notevault-42 · b6ceb46d", joined)
        header = next(ln for ln in lines if ln.startswith("active sessions"))
        self.assertNotIn("name 取自本机会话记录", header)

    def test_unnamed_session_plain_uuid8_no_note(self):
        """注册表未命中 → 仅 uuid8、无 name 标注，段标题不加注册快照说明。"""
        now = datetime.now()
        sid = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid),
            ])
            sessions_dir = self._make_registry(td, [])  # 空注册表
            lines = _format_status_from_json(
                self._status_data(), cfg_path, totals_path, log_path,
                sessions_dir=sessions_dir)
        joined = "\n".join(lines)
        self.assertIn("\n  b6ceb46d ", joined)  # 行首 id 仍为纯 uuid8
        self.assertNotIn("notevault-42", joined)
        self.assertNotIn("name 取自本机会话记录", joined)

    def test_mixed_named_and_unnamed_rows(self):
        """命中与未命中混排：命中行带 name 标注，未命中行保持纯 uuid8。"""
        now = datetime.now()
        sid_hit = "aaaabbbb-1111-2222-3333-444444444444"
        sid_miss = "ccccdddd-1111-2222-3333-444444444444"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid_hit, req_id="r1"),
                self._make_access_line(ts=now - timedelta(minutes=6),
                                       session=sid_miss, req_id="r2"),
            ])
            sessions_dir = self._make_registry(td, [{
                "pid": 1, "sessionId": sid_hit, "name": "notevault-7",
                "procStart": "Mon Aug 24 03:42:10 2026",
            }])
            lines = _format_status_from_json(
                self._status_data(), cfg_path, totals_path, log_path,
                sessions_dir=sessions_dir)
        joined = "\n".join(lines)
        self.assertIn("notevault-7 · aaaabbbb", joined)
        self.assertNotIn("notevault-7 · ccccdddd", joined)
        # 未命中行仍是纯 uuid8（不带 name 前缀）
        for line in lines:
            if "ccccdddd" in line:
                self.assertTrue(line.lstrip().startswith("ccccdddd"))

    # -----------------------------------------------------------------
    # codex session name（~/.codex/sessions rollout 首行派生，注入测试路径）
    # -----------------------------------------------------------------

    def _make_codex_rollouts(self, td, entries):
        """写临时 codex sessions 目录（<Y>/<M>/<D>/rollout-*.jsonl），返回根路径。"""
        root = Path(td) / "codex-sessions"
        day = root / "2026" / "11" / "26"
        day.mkdir(parents=True, exist_ok=True)
        for i, (sid, cwd) in enumerate(entries):
            meta = {"type": "session_meta",
                    "payload": {"session_id": sid, "cwd": cwd, "originator": "claudian"}}
            (day / f"rollout-2026-11-26T18-0{i}-00-{sid}.jsonl").write_text(
                json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
        return str(root)

    def test_codex_session_annotated(self):
        """日志里的 codex session 命中 rollout 首行 → 行首显示派生名。"""
        now = datetime.now()
        sid = "01a1a4ab-6ed5-7a42-9512-3d90353b9b4a"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid, token="codex"),
            ])
            codex_dir = self._make_codex_rollouts(
                td, [(sid, "/Users/vincentwang/Documents/NoteVault")])
            lines = _format_status_from_json(
                self._status_data(), cfg_path, totals_path, log_path,
                sessions_dir=self._make_registry(td, []),
                codex_sessions_dir=codex_dir)
        joined = "\n".join(lines)
        # uuid 后两位对齐 status 行首的 uuid8，便于核对
        self.assertIn("notevault-ab · 01a1a4ab", joined)
        self.assertIn("[codex, nation1]", joined)

    def test_cc_name_wins_over_codex_for_same_uuid(self):
        """同一 UUID 两源都有名时，CC 注册表是权威名。"""
        now = datetime.now()
        sid = "01a1a4ab-6ed5-7a42-9512-3d90353b9b4a"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5), session=sid),
            ])
            codex_dir = self._make_codex_rollouts(
                td, [(sid, "/Users/vincentwang/Documents/NoteVault")])
            sessions_dir = self._make_registry(td, [{
                "pid": 1, "sessionId": sid, "name": "cc-authoritative",
                "procStart": "Mon Aug 24 03:42:10 2026",
            }])
            lines = _format_status_from_json(
                self._status_data(), cfg_path, totals_path, log_path,
                sessions_dir=sessions_dir, codex_sessions_dir=codex_dir)
        joined = "\n".join(lines)
        self.assertIn("cc-authoritative · 01a1a4ab", joined)
        self.assertNotIn("notevault-ab", joined)

    def test_codex_dir_absent_degrades_to_uuid8(self):
        """codex 目录不存在 → 不报错，退回纯 uuid8。"""
        now = datetime.now()
        sid = "01a1a4ab-6ed5-7a42-9512-3d90353b9b4a"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = self._make_config(td)
            totals_path = self._make_totals(td)
            log_path = self._make_log(td, [
                self._make_access_line(ts=now - timedelta(minutes=5),
                                       session=sid, token="codex"),
            ])
            lines = _format_status_from_json(
                self._status_data(), cfg_path, totals_path, log_path,
                sessions_dir=self._make_registry(td, []),
                codex_sessions_dir=os.path.join(td, "no-such-codex-dir"))
        joined = "\n".join(lines)
        self.assertIn("01a1a4ab", joined)
        self.assertNotIn("notevault-ab", joined)


if __name__ == "__main__":
    unittest.main()


class TestActiveSessionClientLabel(unittest.TestCase):
    """active session 行的 client 标注（token=cc/codex 区分 ClaudeCode/Codex）。"""

    def _result(self, tokens):
        agg = {
            "n": 5, "fail": 0, "fo": 0,
            "last_ts": datetime.now() - timedelta(minutes=1),
            "last_status": "200", "last_route": "r1", "last_tier": "opus",
            "last_supply": "s1", "last_error": "", "last_req_id": "x",
            "builtin_only": False, "chains": {("opus", "s1"): 5},
            "routes": {"r1": 5}, "tokens": tokens,
        }
        return {"sessions": {"abc12345-xxxx": agg},
                "truncated": False, "log_missing": False}

    def test_cc_label_merged_with_route(self):
        lines = _format_active_sessions(self._result({"cc": 5}))
        self.assertIn("[cc, r1]", lines[1])
        self.assertNotIn("[codex", lines[1])

    def test_codex_label_merged_with_route(self):
        lines = _format_active_sessions(self._result({"codex": 5}))
        self.assertIn("[codex, r1]", lines[1])

    def test_mixed_tokens_major_first(self):
        lines = _format_active_sessions(self._result({"codex": 4, "cc": 1}))
        self.assertIn("[codex, cc, r1]", lines[1])

    def test_missing_tokens_route_only_label(self):
        agg = self._result({"cc": 1})["sessions"]["abc12345-xxxx"]
        del agg["tokens"]
        lines = _format_active_sessions(
            {"sessions": {"abc12345-xxxx": agg}, "truncated": False,
             "log_missing": False})
        self.assertIn("[r1]", lines[1])
        self.assertNotIn("cc", lines[1])

    def test_no_tokens_no_route_no_bracket(self):
        agg = self._result({"cc": 1})["sessions"]["abc12345-xxxx"]
        del agg["tokens"]
        agg["routes"] = {}
        agg["last_route"] = ""
        lines = _format_active_sessions(
            {"sessions": {"abc12345-xxxx": agg}, "truncated": False,
             "log_missing": False})
        self.assertNotIn("[", lines[1])

    def test_200_status_hidden_non_200_at_tail(self):
        """200 不输出状态列；非 200 作为行尾 FAIL 证据保留。"""
        ok_lines = _format_active_sessions(self._result({"cc": 5}))
        self.assertNotIn("200", ok_lines[1])
        agg = self._result({"cc": 5})["sessions"]["abc12345-xxxx"]
        agg["last_status"] = "501"
        lines = _format_active_sessions(
            {"sessions": {"abc12345-xxxx": agg}, "truncated": False,
             "log_missing": False})
        self.assertTrue(lines[1].endswith("  501"), lines[1])
