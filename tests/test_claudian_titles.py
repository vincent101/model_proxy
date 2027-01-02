"""core/claudian_titles.py 单测：claudian 会话元数据头部只读解析。

覆盖：完整 UUID 命中、sessionId null 回退 providerSessionId、无 UUID/title null
跳过、二进制垃圾跳过、目录缺失、同 UUID 双 conv 取 updatedAt 最新、标题含
引号/中文反序列化、大文件头部读取、空输入、真实目录冒烟（格式漂移检出闭环）。

合成 fixture 与 claudian 真实序列化输出无同步机制：⑧ 只验证头读逻辑本身，
不承担格式漂移检出——那是 ⑩ 真实目录冒烟的职责（命中率跌破 95% 阈值先红）。

运行：cd tools/model_proxy && python3 -m unittest tests.test_claudian_titles -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.claudian_titles import (  # noqa: E402
    DEFAULT_CLAUDIAN_SESSIONS_DIR,
    _iter_title_entries,
    load_session_titles,
    lookup_session_title,
)

SID = "b6ceb46d-1a05-4604-b6a5-ce6fb1a99e8a"
PID = "807390ed-af49-4506-8275-50ce3812d071"


def _meta(
    title="quant策略架构Agent",
    session_id=SID,
    provider_session_id=None,
    updated=1776649791897,
    extra_provider_state=None,
):
    """按 toSessionMetadata 键序构造会话元数据 dict。"""
    provider_state = None
    if provider_session_id is not None or extra_provider_state is not None:
        provider_state = {}
        if provider_session_id is not None:
            provider_state["providerSessionId"] = provider_session_id
        if extra_provider_state is not None:
            provider_state.update(extra_provider_state)
    meta = {
        "id": "conv-1776259022755-oiaafac3i",
        "providerId": "claude",
        "title": title,
        "titleGenerationStatus": "success",
        "createdAt": 1776259022756,
        "updatedAt": updated,
        "lastResponseAt": 1776418472712,
        "sessionId": session_id,
        "providerState": provider_state,
        "hasHistory": True,
        "messageCount": 12,
    }
    return meta


def _write_meta(d, name, meta):
    (Path(d) / name).write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


class TestLoadSessionTitles(unittest.TestCase):

    def test_hit_full_uuid(self):
        """① 完整 UUID 命中。"""
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json", _meta())
            titles = load_session_titles(d)
        self.assertEqual(titles, {SID: "quant策略架构Agent"})

    def test_session_id_null_falls_back_to_provider_session_id(self):
        """② 顶层 sessionId 为 null → 回退 providerState.providerSessionId。"""
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json",
                        _meta(session_id=None, provider_session_id=PID))
            titles = load_session_titles(d)
        self.assertEqual(titles, {PID: "quant策略架构Agent"})

    def test_no_uuid_at_all_skipped(self):
        """③ 顶层 sessionId null 且无 providerSessionId → 整文件跳过。"""
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json", _meta(session_id=None))
            titles = load_session_titles(d)
        self.assertEqual(titles, {})

    def test_null_title_skipped(self):
        """③ title 为 null → 跳过。"""
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json", _meta(title=None))
            titles = load_session_titles(d)
        self.assertEqual(titles, {})

    def test_binary_garbage_skipped(self):
        """④ 损坏头部（二进制垃圾，utf-8 解码失败）→ 跳过，不影响其余。"""
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "conv-bad.meta.json").write_bytes(
                b"\x00\xff\xfe garbage \x80\x81")
            _write_meta(d, "conv-good.meta.json", _meta())
            titles = load_session_titles(d)
        self.assertEqual(titles, {SID: "quant策略架构Agent"})

    def test_missing_dir_returns_empty(self):
        """⑤ 目录缺失 → {}。"""
        self.assertEqual(load_session_titles("/nonexistent/claudian-sessions"), {})

    def test_same_uuid_latest_updated_at_wins(self):
        """⑥ 同 UUID 双 conv（fork/演进）→ updatedAt 新者胜。"""
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-old.meta.json",
                        _meta(title="旧标题", updated=1000))
            _write_meta(d, "conv-new.meta.json",
                        _meta(title="新标题", updated=2000))
            titles = load_session_titles(d)
        self.assertEqual(titles, {SID: "新标题"})

    def test_same_uuid_latest_wins_regardless_of_filename_order(self):
        """⑥ 文件名序靠前者携带更新的 updatedAt，同样胜出。"""
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-a.meta.json",
                        _meta(title="新标题", updated=2000))
            _write_meta(d, "conv-b.meta.json",
                        _meta(title="旧标题", updated=1000))
            titles = load_session_titles(d)
        self.assertEqual(titles, {SID: "新标题"})

    def test_title_with_quotes_and_chinese_unescaped(self):
        """⑦ 标题含引号/反斜杠/中文 → json.loads 反序列化正确。"""
        raw = '他说："\\路径/标题"'
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json", _meta(title=raw))
            titles = load_session_titles(d)
        self.assertEqual(titles[SID], raw)

    def test_invalid_field_tail_does_not_form_title_entry(self):
        cases = (
            ('"title": "quant策略架构Agent",', '"title": "quant策略架构Agent"junk,'),
            (f'"sessionId": "{SID}",', f'"sessionId": "{SID}"junk,'),
            (f'"providerSessionId": "{PID}"', f'"providerSessionId": "{PID}"junk'),
        )
        for index, (old, new) in enumerate(cases):
            with self.subTest(field=index), tempfile.TemporaryDirectory() as d:
                meta = _meta(session_id=None, provider_session_id=PID) if index == 2 else _meta()
                _write_meta(d, "conv-bad.meta.json", meta)
                path = Path(d) / "conv-bad.meta.json"
                content = path.read_text(encoding="utf-8")
                self.assertIn(old, content)
                path.write_text(content.replace(old, new), encoding="utf-8")
                self.assertEqual(load_session_titles(d), {})

    def test_timestamp_invalid_or_too_long_skips_only_bad_file(self):
        for timestamp in ('9' * 5000, '12junk', '12.5', 'null', 'true', '01'):
            with self.subTest(timestamp=timestamp[:12]), tempfile.TemporaryDirectory() as d:
                _write_meta(d, "conv-bad.meta.json", _meta(title="wrong"))
                bad = Path(d) / "conv-bad.meta.json"
                bad.write_text(bad.read_text().replace('"updatedAt": 1776649791897',
                                                       '"updatedAt": ' + timestamp))
                _write_meta(d, "conv-good.meta.json", _meta(title="healthy", updated=10))
                self.assertEqual(load_session_titles(d), {SID: "healthy"})

    def test_absent_timestamp_and_last_property_are_valid(self):
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-last.meta.json", {"title": "last", "sessionId": SID})
            self.assertEqual(load_session_titles(d), {SID: "last"})

    def test_complete_json_nonstandard_constants_invalid_timestamps_and_identity(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-bad.meta.json"
            _write_meta(d, "conv-good.meta.json", {"title": "healthy", "sessionId": SID})
            for field in ('"updatedAt": -1', '"updatedAt": true',
                          '"updatedAt": 1.5', '"updatedAt": null',
                          '"updatedAt": ' + '9' * 129, '"other": NaN',
                          '"other": Infinity', '"other": -Infinity'):
                with self.subTest(field=field[:20]):
                    path.write_text('{\n  "title": "bad",\n  "sessionId": "' + PID
                                    + '",\n  ' + field + '\n}')
                    self.assertEqual(load_session_titles(d), {SID: "healthy"})
            for value in ('""', '0', 'false', '[]'):
                with self.subTest(sid=value):
                    path.write_text('{\n  "title": "bad",\n  "sessionId": ' + value
                                    + ',\n  "providerState": {"providerSessionId": "' + PID + '"}\n}')
                    self.assertEqual(load_session_titles(d), {SID: "healthy"})
            path.write_text('{\n  "title": "valid",\n  "updatedAt": ' + '9' * 128
                            + ',\n  "sessionId": "' + PID + '"\n}')
            self.assertEqual(load_session_titles(d), {SID: "healthy", PID: "valid"})

    def test_small_and_exact_limit_complete_json_requires_valid_object(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-boundary.meta.json"
            valid = json.dumps({"title": "valid", "sessionId": SID}, indent=2)
            for size in (len(valid), 8192):
                payload = valid + " " * (size - len(valid))
                with self.subTest(size=size, case="valid"):
                    self.assertEqual(len(payload.encode()), size)
                    path.write_text(payload, encoding="utf-8")
                    self.assertEqual(load_session_titles(d), {SID: "valid"})
                malformed_values = (valid.replace('"valid"', '"bad"junk', 1),
                                    valid[:valid.index('}')],
                                    valid.replace('"sessionId": "' + SID + '"',
                                                  '"sessionId": "' + SID + '",'))
                for malformed in malformed_values:
                    with self.subTest(size=size, case=malformed[:30]):
                        malformed += " " * max(0, size - len(malformed))
                        path.write_text(malformed, encoding="utf-8")
                        self.assertEqual(load_session_titles(d), {})

    def test_large_provider_object_scope_and_unread_tail_boundaries(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            prefix = '{\n  "title": "valid",\n  "sessionId": null,\n'
            unrelated = prefix + '  "other": {\n    "providerSessionId": "' + PID + '"\n  },\n'
            path.write_text(unrelated + '  "padding": "' + 'x' * 9000 + '"\n}')
            self.assertEqual(load_session_titles(d), {})
            broken = (prefix + '  "providerState": {\n    "providerSessionId": "' + PID
                      + '"junk,\n    "padding": "' + 'x' * 9000 + '"\n  }\n}')
            path.write_text(broken)
            self.assertEqual(load_session_titles(d), {})
            crossing = (prefix + '  "providerState": {\n    "padding": "' + 'x' * 8050
                        + '",\n    "providerSessionId": "' + PID + '"\n  }\n}')
            path.write_text(crossing)
            self.assertGreater(len(crossing.encode()), 8192)
            self.assertEqual(load_session_titles(d), {})

    def test_invalid_or_partial_utf8_and_no_complete_line_do_not_poison_good_file(self):
        with tempfile.TemporaryDirectory() as d:
            good = {"title": "healthy", "sessionId": SID}
            _write_meta(d, "conv-good.meta.json", good)
            bad = Path(d) / "conv-bad.meta.json"
            no_complete_line = b'x' * 8193
            prefix = ('{\n  "title": "safe",\n  "sessionId": "' + PID + '",\n'
                      + '  "ignored": "').encode('utf-8')
            partial_utf8 = prefix + b'x' * (8191 - len(prefix)) + b'\xe4\xb8\xadrest'
            for payload, expected in ((no_complete_line, {SID: "healthy"}),
                                      (partial_utf8, {SID: "healthy", PID: "safe"})):
                with self.subTest(prefix=payload[:2]):
                    bad.write_bytes(payload)
                    self.assertEqual(load_session_titles(d), expected)

    def test_reads_only_8192_with_same_fd_and_skips_changed_or_short_read(self):
        from core import claudian_titles
        real_open = open
        real_fstat = os.fstat
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-good.meta.json", {"title": "healthy", "sessionId": SID})
            _write_meta(d, "conv-bad.meta.json", {"title": "bad", "sessionId": PID})
            bad = Path(d) / "conv-bad.meta.json"
            for problem in ("changed", "short"):
                reads = []
                descriptors = []
                active_bad = []
                stat_calls = []
                class FileSpy:
                    def __init__(self, file):
                        self.file = file
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        self.file.close()
                    def fileno(self):
                        return self.file.fileno()
                    def read(self, size=-1):
                        reads.append(size)
                        data = self.file.read(size)
                        return data[:-1] if problem == "short" else data
                def open_spy(path, mode="r", *args, **kwargs):
                    if Path(path) == bad:
                        self.assertEqual(mode, "rb")
                        self.assertEqual(kwargs.get("buffering"), 0)
                        file = real_open(path, mode, *args, **kwargs)
                        descriptors.append(file.fileno())
                        active_bad.append(file.fileno())
                        return FileSpy(file)
                    active_bad.clear()
                    return real_open(path, mode, *args, **kwargs)
                def fstat_spy(fd):
                    result = real_fstat(fd)
                    if fd in active_bad:
                        stat_calls.append(fd)
                        if problem == "changed" and len(stat_calls) == 2:
                            from types import SimpleNamespace
                            return SimpleNamespace(st_mode=result.st_mode, st_size=result.st_size,
                                                   st_mtime_ns=result.st_mtime_ns + 1,
                                                   st_ctime_ns=result.st_ctime_ns)
                    return result
                with self.subTest(problem=problem), patch("builtins.open", side_effect=open_spy), \
                     patch.object(claudian_titles.os, "fstat", side_effect=fstat_spy):
                    self.assertEqual(load_session_titles(d), {SID: "healthy"})
                    self.assertEqual(reads, [8192])
                    self.assertEqual(stat_calls, [descriptors[0], descriptors[0]])

    def test_large_prefix_rejects_duplicate_consumed_top_level_fields(self):
        pairs = {
            "title": ('"title": "wrong"junk,', '"title": "visible",'),
            "sessionId": ('"sessionId": "' + SID + '"junk,', '"sessionId": "' + SID + '",'),
            "updatedAt": ('"updatedAt": 99junk,', '"updatedAt": 99,'),
        }
        defaults = {'title': '"title": "visible",', 'sessionId': '"sessionId": "' + SID + '",',
                    'updatedAt': '"updatedAt": 99,'}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for key, (bad, good) in pairs.items():
                for fields in ((bad, good), (good, bad), (good, good)):
                    with self.subTest(key=key, fields=fields):
                        items = [line for name, line in defaults.items() if name != key]
                        items.extend(fields)
                        payload = '{\n' + ''.join('  ' + item + '\n' for item in items)
                        payload += '  "padding": "' + 'x' * 9000 + '"\n}'
                        path.write_text(payload)
                        self.assertEqual(load_session_titles(d), {})

    def test_large_prefix_counts_provider_state_and_direct_provider_id(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            prefix = '{\n  "title": "visible",\n  "sessionId": null,\n'
            block = '  "providerState": {\n    "providerSessionId": "' + PID + '"\n  },\n'
            for providers in (block + '  "providerState": null,\n',
                              '  "providerState": null,\n' + block,
                              '  "providerState": {\n    "providerSessionId": "' + PID
                              + '"junk,\n    "providerSessionId": "' + PID + '"\n  },\n',
                              '  "providerState": {\n    "providerSessionId": "' + PID
                              + '",\n    "providerSessionId": "' + PID + '"junk\n  },\n',
                              '  "providerState": {\n    "providerSessionId": "' + PID
                              + '",\n    "providerSessionId": "' + PID + '"\n  },\n'):
                with self.subTest(providers=providers):
                    path.write_text(prefix + providers + '  "padding": "' + 'x' * 9000 + '"\n}')
                    self.assertEqual(load_session_titles(d), {})

    def test_large_prefix_field_closing_line_must_be_valid_and_in_own_scope(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for closure in ('  }junk,', '}junk'):
                with self.subTest(closure=closure):
                    payload = ('{\n  "title": "visible",\n  "sessionId": null,\n'
                               '  "providerState": {\n    "providerSessionId": "' + PID + '"\n'
                               + closure + '\n  "padding": "' + 'x' * 9000 + '"\n}')
                    path.write_text(payload)
                    self.assertEqual(load_session_titles(d), {})
            valid = ('{\n  "title": "visible",\n  "sessionId": null,\n'
                     '  "providerState": {\n    "providerSessionId": "' + PID + '"\n'
                     '    },\n  "padding": "' + 'x' * 9000 + '"\n}')
            json.loads(valid)
            path.write_text(valid)
            self.assertEqual(load_session_titles(d), {PID: "visible"})

    def test_large_prefix_top_field_closure_requires_top_level_brace(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for closing in ('}junk', '  },', '},'):
                with self.subTest(closing=closing):
                    payload = ('{\n  "sessionId": "' + SID + '",\n  "title": "visible"\n'
                               + closing + '\n' + 'x' * 9000)
                    path.write_text(payload)
                    self.assertEqual(load_session_titles(d), {})
            for close in ('}', '    }'):
                payload = ('{\n  "sessionId": "' + SID + '",\n'
                           '  "title": "visible"\n' + close + '\n' + ' ' * 9000)
                json.loads(payload)
                path.write_text(payload)
                self.assertEqual(load_session_titles(d), {SID: "visible"})

    def test_large_prefix_ignores_unconsumed_or_invisible_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            prefix = ('{\n  "title": "visible",\n  "sessionId": "' + SID + '",\n'
                      '  "providerState": null,\n  "providerState": {\n'
                      '    "providerSessionId": "' + PID + '"\n  },\n'
                      '  "other": {\n    "title": "unrelated",\n'
                      '    "providerSessionId": "' + PID + '"\n  },\n'
                      '  "padding": "' + 'x' * 9000 + '",\n  "title": "unseen"\n}')
            path.write_text(prefix)
            self.assertGreater(prefix.index('"title": "unseen"'), 8192)
            self.assertEqual(load_session_titles(d), {SID: "visible"})
            fallback = ('{\n  "title": "visible",\n  "sessionId": null,\n'
                        '  "other": {\n    "providerSessionId": "' + SID + '"\n  },\n'
                        '  "providerState": {\n    "providerSessionId": "' + PID + '"\n  },\n'
                        '  "padding": "' + 'x' * 9000 + '"\n}')
            path.write_text(fallback)
            self.assertEqual(load_session_titles(d), {PID: "visible"})

    def test_visible_provider_separator_and_child_exit(self):
        prefix = ('{\n  "title": "visible",\n  "sessionId": null,\n'
                  '  "providerState": {\n    "providerSessionId": "' + PID + '"')
        cases = (
            ('\n  }\n  "sibling": true,\n', False),
            ('\n  },\n}\n', False),
            (',\n  },\n  "sibling": true,\n', False),
            (',\n  "broken": true,\n  },\n  "sibling": true,\n', False),
            ('\n  }junk,\n  },\n  "sibling": true,\n', False),
            ('\n  },\n    "wrong": true,\n', True),
            ('\n  },\n  garbage\n', False),
            ('\n  },\n  "sibling": true,\n', True),
            ('\n  }\n}\n', True),
            (',\n    "sibling": true\n  },\n  "sibling": true,\n', True),
        )
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for tail, valid in cases:
                with self.subTest(tail=tail):
                    suffix = ('  "padding": "' + 'x' * 9000 + '"\n}'
                              if tail.endswith(',\n') else ' ' * 9000)
                    payload = prefix + tail + suffix
                    if valid:
                        json.loads(payload)
                    path.write_text(payload)
                    self.assertEqual(load_session_titles(d), {PID: "visible"} if valid else {})

    def test_visible_scalar_comma_requires_member_of_same_level(self):
        prefix = '{\n  "sessionId": "' + SID + '",\n  "title": "visible",\n'
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for next_line in ('  garbage\n', '  "empty":\n',
                              '  "bad\\x": 1,\n', '}\n'):
                with self.subTest(next_line=next_line):
                    path.write_text(prefix + next_line + 'x' * 9000)
                    self.assertEqual(load_session_titles(d), {})
            for next_line in ('  "sibling": true,\n', '    "wrong": true,\n'):
                payload = prefix + next_line + '  "padding": "' + 'x' * 9000 + '"\n}'
                json.loads(payload)
                path.write_text(payload)
                self.assertEqual(load_session_titles(d), {SID: "visible"})

    def test_large_valid_json_uses_container_scope_not_indentation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            payload = ('{\n  "title": "wrong",\n  "sessionId": null,\n'
                       '  "other": {\n  "providerState": {\n    "providerSessionId": "' + PID + '"\n'
                       '  },\n  "sibling": null\n  },\n  "padding": "' + 'x' * 9000 + '"\n}')
            data = json.loads(payload)
            self.assertNotIn("providerState", data)
            self.assertEqual(data["other"]["providerState"]["providerSessionId"], PID)
            path.write_text(payload)
            self.assertEqual(load_session_titles(d), {})

    def test_large_nonstandard_indentation_and_escaped_container_characters(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            payload = ('{\n    "title": "visible",\n "sessionId": null,\n'
                       ' "other": ["escaped \\\"} [ {\\\" text", {"sessionId": "unrelated"}],\n'
                       '    "providerState": {\n "providerSessionId": "' + PID + '"\n },\n'
                       ' "padding": "' + 'x' * 9000 + '"\n}')
            self.assertEqual(json.loads(payload)["providerState"]["providerSessionId"], PID)
            path.write_text(payload)
            self.assertEqual(load_session_titles(d), {PID: "visible"})

    def test_large_root_invalid_session_type_cannot_use_provider_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for session in ('{}', '[]', 'false', '0', '""'):
                with self.subTest(session=session):
                    payload = ('{\n  "title": "visible",\n  "sessionId": ' + session + ',\n'
                               '  "providerState": {"providerSessionId": "' + PID + '"},\n'
                               '  "padding": "' + 'x' * 9000 + '"\n}')
                    json.loads(payload)
                    path.write_text(payload)
                    self.assertEqual(load_session_titles(d), {})

    def test_large_root_incomplete_consumed_key_is_not_absent(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "conv-large.meta.json"
            for partial in ('"sessionId":\n', '"updatedAt":\n', '"empty":\n'):
                with self.subTest(partial=partial):
                    prefix = ('{\n  "title": "visible",\n  "providerState": '
                              '{"providerSessionId": "' + PID + '"},\n'
                              '  "' + 'padding": "' + 'x' * 7900 + '",\n  ' + partial)
                    payload = prefix + ' ' * 9000
                    path.write_text(payload)
                    self.assertEqual(load_session_titles(d), {})

    def test_large_file_head_read_still_hits(self):
        """⑧ providerState 大块数据后接尾字段，文件远超 8 KiB，头部读取仍命中。

        只验证头读逻辑本身（顶层 sessionId/title 均在头部）；不承担格式漂移检出。
        """
        blob = "x" * 100_000
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-big.meta.json", _meta(
                session_id=SID, provider_session_id=PID,
                extra_provider_state={"subagentData": blob}))
            p = Path(d) / "conv-big.meta.json"
            self.assertGreater(p.stat().st_size, 8192)
            titles = load_session_titles(d)
        self.assertEqual(titles, {SID: "quant策略架构Agent"})


class TestLookupSessionTitle(unittest.TestCase):

    def test_lookup_full_uuid_hit(self):
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json", _meta())
            self.assertEqual(lookup_session_title(SID, d), "quant策略架构Agent")

    def test_lookup_miss_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            _write_meta(d, "conv-1.meta.json", _meta())
            self.assertIsNone(
                lookup_session_title("ffffffff-0000-0000-0000-000000000000", d))

    def test_lookup_empty_input_returns_none(self):
        """⑨ 空/非法输入 → None。"""
        self.assertIsNone(lookup_session_title(None))
        self.assertIsNone(lookup_session_title(""))
        self.assertIsNone(lookup_session_title(123))


class TestRealDirSmoke(unittest.TestCase):

    def test_real_dir_hit_rate(self):
        """⑩ 真实目录冒烟：title 命中率 ≥ 95%（键序契约漂移的唯一检出手段）。

        目录缺失（脱离 vault 部署）→ skipTest。当前实测 174/177 ≈ 98.3%，
        3 个 miss 均为无 UUID 的旧非活跃 conv。
        """
        d = DEFAULT_CLAUDIAN_SESSIONS_DIR
        if not d.is_dir():
            self.skipTest(f"claudian sessions dir missing: {d}")
        files = list(d.glob("*.meta.json"))
        self.assertGreaterEqual(len(files), 1, "real sessions dir has no meta files")
        entries = list(_iter_title_entries(d))
        hit_rate = len(entries) / len(files)
        self.assertGreaterEqual(
            hit_rate, 0.95,
            f"title head-read hit rate {hit_rate:.3f} ({len(entries)}/{len(files)}) "
            "below 95% — claudian meta serialization key order likely drifted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
