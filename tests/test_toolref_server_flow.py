"""Offline attempt/learn checks using fake providers and fake credentials."""
import copy
import io
import json
import logging
import os
import re
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import core.server as server
from core.providers import catpaw_ide
from core.server import ModelProxyHandler
from core.toolref_guard import ToolRefConvertStore
from tests import test_body_error as base
from tests.test_toolref_guard import fixture

ERROR = json.dumps({'type':'error','error': {'type':'invalid_request_error',
                    'message':'不支持的消息内容类型'}}, ensure_ascii=False)


def ide(sid='ide1'):
    return {'id': sid, 'protocol': 'catpaw-ide', 'target_model': 'm1'}


def response_good(reason='end_turn'):
    result = base._anth_good(); result['stop_reason'] = reason
    return base._FakeResp(result)


class _FlowCooldown(base._FakeCooldown):
    def cooldown(self, sid, secs, reason='', status_summary=''):
        super().cooldown(sid, secs, reason)


class ToolRefFlowTests(unittest.TestCase):
    def handler(self, supplies=None, body=None, cooldown_rules=None):
        supplies = supplies or [ide()]
        ns, _ = base._make_server(supplies, [s['id'] for s in supplies],
                                  cooldown_rules=cooldown_rules or [{"errorcode":[400], "cooldown_seconds":60}])
        cd = ns.cooldown_store = _FlowCooldown()
        ns.toolref_store = ToolRefConvertStore()
        h = base._make_handler(ns, fixture() if body is None else body)
        h._write_buffered_response = ModelProxyHandler._write_buffered_response.__get__(h)
        return h, ns, cd

    def run_queue(self, h, queue, on_start=None, legacy=None):
        seen = []
        items = iter(queue)
        def send(_lib, _cred, data):
            seen.append(json.loads(data))
            if on_start is not None:
                on_start(len(seen))
            result = next(items)
            if isinstance(result, BaseException):
                raise result
            return result
        patches = [patch.object(catpaw_ide, 'resolve_paths', return_value=('fake', 'fake')),
                   patch.object(catpaw_ide, 'read_credential', return_value={}),
                   patch.object(catpaw_ide, 'start_request', side_effect=send),
                   patch.object(catpaw_ide, 'sniff_body_error', return_value=True)]
        if legacy is not None:
            patches.append(patch('core.server.urllib.request.urlopen', side_effect=legacy))
        from contextlib import ExitStack
        with ExitStack() as stack:
            for p in patches: stack.enter_context(p)
            h._forward('POST')
        return seen

    def test_cooldown_summary_comes_from_final_ide_400_after_probe(self):
        h, ns, _ = self.handler([ide(), base._supply('fallback')])
        cd = ns.cooldown_store = server.CooldownStore()
        later = json.dumps({'type': 'error', 'error': {
            'type': 'invalid_request_error', 'message': '消息角色无效',
            'details': 'SENTINEL_SECRET\n\x1b[31m'}}, ensure_ascii=False)
        self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR),
                           catpaw_ide.UpstreamError(400, later)],
                       legacy=lambda req, timeout: response_good())
        self.assertEqual(json.loads(h.wfile.getvalue())['content'][0]['text'], '正常回复')
        snap = cd.snapshot()['ide1']
        self.assertEqual(snap['reason'], 'http_400')
        self.assertEqual(snap.get('status_summary'), '消息角色无效')
        self.assertNotIn('SENTINEL_SECRET', json.dumps(snap, ensure_ascii=False))
        self.assertFalse(ns.toolref_store.snapshot('ide1'))

    def test_ide_400_strict_bridge_json_parsed_once_per_response(self):
        from core import toolref_guard
        raw = ERROR.encode('utf-8')
        real_loads = json.loads
        for mode in ('ide_passthrough', 'ide_responses', 'legacy'):
            with self.subTest(mode=mode):
                supply = base._supply('ide1') if mode == 'legacy' else ide()
                body = ({'model': 'claude-opus', 'input': 'hi', 'stream': False}
                        if mode == 'ide_responses' else base._anth_client_body())
                h, ns, _ = self.handler([supply, base._supply('fallback')], body=body)
                if mode == 'ide_responses':
                    h.path = '/v1/responses'
                cd = ns.cooldown_store = server.CooldownStore()
                strict_parses = []
                def loads(data, *args, **kwargs):
                    if data == raw and kwargs.get('object_pairs_hook') is toolref_guard._unique_object:
                        strict_parses.append(data)
                    return real_loads(data, *args, **kwargs)
                if mode == 'legacy':
                    replies = iter([urllib.error.HTTPError('http://fake', 400, 'bad', {}, io.BytesIO(raw)),
                                    response_good()])
                    def legacy(req, timeout):
                        value = next(replies)
                        if isinstance(value, BaseException):
                            raise value
                        return value
                    queue = []
                else:
                    queue = [catpaw_ide.UpstreamError(400, ERROR)]
                    legacy = lambda req, timeout: response_good()
                with patch.object(toolref_guard.json, 'loads', side_effect=loads):
                    self.run_queue(h, queue, legacy=legacy)
                self.assertEqual((h._acc['status'], h._acc['attempts'], h._acc['failover']), (200, 2, 1))
                snap = cd.snapshot()['ide1']
                self.assertEqual(snap['reason'], 'http_400')
                self.assertEqual(snap.get('status_summary'),
                                 '不支持的消息内容类型' if mode == 'ide_passthrough' else None)
                self.assertEqual(len(strict_parses), 0 if mode == 'legacy' else 1)

    def test_observer_failure_or_absence_does_not_affect_ide_cooldown_summary(self):
        for mode in ('missing', 'raises'):
            with self.subTest(mode=mode):
                h, ns, _ = self.handler([ide(), base._supply('fallback')],
                                        body=base._anth_client_body())
                cd = ns.cooldown_store = server.CooldownStore()
                if mode == 'missing':
                    observer_patch = patch.object(server, '_AttemptObservation', side_effect=RuntimeError('synthetic'))
                else:
                    observer_patch = patch.object(server._AttemptObservation, 'http_failure',
                                                  side_effect=RuntimeError('synthetic'))
                with observer_patch:
                    self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)],
                                   legacy=lambda req, timeout: response_good())
                self.assertEqual((h._acc['status'], h._acc['attempts'], h._acc['failover']), (200, 2, 1))
                self.assertEqual(cd.snapshot()['ide1']['reason'], 'http_400')
                self.assertEqual(cd.snapshot()['ide1'].get('status_summary'), '不支持的消息内容类型')

    def test_cooldown_summary_only_for_exact_ide_rejections(self):
        valid = json.loads(ERROR)
        cases = [
            ('ide', 400, ERROR, '不支持的消息内容类型'),
            ('legacy', 400, ERROR, None),
            ('ide', 502, ERROR, None),
            ('ide', 400, json.dumps({'error': {'type': 'api_error', 'message': '不支持的消息内容类型'}}, ensure_ascii=False), None),
            ('ide', 400, json.dumps({'error': {'type': 'invalid_request_error', 'message': '不支持的消息内容类型\nSENTINEL\x1b'}} , ensure_ascii=False), None),
            ('ide', 400, json.dumps({'error': {'type': 'invalid_request_error', 'message': 'SENTINEL' * 10000}}, ensure_ascii=False), None),
            ('ide', 400, '{', None),
            ('ide', 400, '{"error":{"type":"invalid_request_error","message":"不支持的消息内容类型","message":"SENTINEL"}}', None),
            ('ide', 400, json.dumps(dict(valid, title='SENTINEL\n\x1b', credential='SENTINEL'), ensure_ascii=False), '不支持的消息内容类型'),
        ]
        for kind, status, body, expected in cases:
            with self.subTest(kind=kind, status=status, expected=expected, length=len(body)):
                supply = ide() if kind == 'ide' else base._supply('ide1')
                h, ns, _ = self.handler([supply, base._supply('fallback')],
                                        body=base._anth_client_body(),
                                        cooldown_rules=[{'errorcode': [status], 'cooldown_seconds': 60}])
                cd = ns.cooldown_store = server.CooldownStore()
                if kind == 'ide':
                    self.run_queue(h, [catpaw_ide.UpstreamError(status, body)],
                                   legacy=lambda req, timeout: response_good())
                else:
                    queue = iter([urllib.error.HTTPError('http://fake', status, 'bad', {}, io.BytesIO(body.encode())),
                                  response_good()])
                    def upstream(req, timeout):
                        value = next(queue)
                        if isinstance(value, BaseException):
                            raise value
                        return value
                    self.run_queue(h, [], legacy=upstream)
                self.assertEqual(h._acc['status'], 200)
                snap = cd.snapshot()['ide1']
                self.assertEqual(snap['reason'], f'http_{status}')
                self.assertEqual(snap.get('status_summary'), expected)
                self.assertNotIn('SENTINEL', json.dumps(snap, ensure_ascii=False))
                self.assertNotIn('\\x1b', str(snap))

    def test_responses_to_ide_400_cools_without_status_summary(self):
        h, ns, _ = self.handler([ide(), base._supply('fallback')],
                                body={'model': 'claude-opus', 'input': 'hi', 'stream': False})
        h.path = '/v1/responses'
        cd = ns.cooldown_store = server.CooldownStore()
        sent = []
        def legacy(req, timeout):
            sent.append(json.loads(req.data))
            return response_good()
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)], legacy=legacy)
        self.assertEqual((h._acc['status'], h._acc['attempts'], h._acc['failover']), (200, 2, 1))
        self.assertEqual(h._acc['supply'], 'fallback')
        self.assertEqual((len(seen), len(sent)), (1, 1))
        self.assertEqual(json.loads(h.wfile.getvalue())['status'], 'completed')
        snapshot = cd.snapshot()
        self.assertEqual(set(snapshot), {'ide1'})
        self.assertEqual(snapshot['ide1']['reason'], 'http_400')
        self.assertGreater(snapshot['ide1']['remain'], 58)
        self.assertLessEqual(snapshot['ide1']['remain'], 60)
        self.assertNotIn('status_summary', snapshot['ide1'])

    def test_all_exact_bridge_rejections_produce_safe_display_summaries(self):
        messages = (
            'CatPaw IDE 没有已验证的结构化输出参数',
            '当前账号目录中没有该模型，请刷新模型列表',
            'CatPaw IDE 需要函数工具名称与 input_schema',
            '工具名称重复', '工具名称映射冲突', '指定工具不存在',
            '消息内容必须是字符串或数组', '消息角色无效',
            '文件文字总计超过 500000 字符', '不支持的消息内容类型',
            '工具调用格式无效', '工具结果缺少匹配调用', '工具调用缺少结果',
            '消息不能为空', '请求不是有效 JSON', '系统指令仅支持文本',
            '系统指令格式无效', '缺少 messages',
        )
        for message in messages:
            with self.subTest(message=message):
                h, ns, _ = self.handler([ide(), base._supply('fallback')], body=base._anth_client_body())
                cd = ns.cooldown_store = server.CooldownStore()
                body = json.dumps({'type': 'error', 'error': {'type': 'invalid_request_error',
                                                               'message': message}}, ensure_ascii=False)
                self.run_queue(h, [catpaw_ide.UpstreamError(400, body)],
                               legacy=lambda req, timeout: response_good())
                snap = cd.snapshot()['ide1']
                self.assertEqual((h._acc['status'], snap['reason'], snap.get('status_summary')),
                                 (200, 'http_400', message))

    def test_safe_message_exception_only_falls_back_to_code(self):
        h, ns, _ = self.handler([ide(), base._supply('fallback')], body=base._anth_client_body())
        cd = ns.cooldown_store = server.CooldownStore()
        with patch.object(server, 'bridge_400_safe_message', side_effect=RuntimeError('synthetic')):
            self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)],
                           legacy=lambda req, timeout: response_good())
        self.assertEqual(h._acc['status'], 200)
        self.assertEqual(cd.snapshot()['ide1']['reason'], 'http_400')
        self.assertNotIn('status_summary', cd.snapshot()['ide1'])

    def test_actual_cooldown_snapshot_renders_compact_status(self):
        from core.cli._format_ops import _format_status_from_json
        h, ns, _ = self.handler(body=base._anth_client_body())
        cd = ns.cooldown_store = server.CooldownStore()
        self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)])
        snapshot = cd.snapshot()
        cfg = {'supplies': [{'id': 'ide1'}],
               'routes': [{'id': 'openai1', 'tiers': {'opus': ['ide1']}},
                          {'id': 'openai2', 'tiers': {'opus': ['ide1']}}],
               'strategies': [{'client_token': 'cc', 'route_id': 'openai1'}]}
        with tempfile.TemporaryDirectory() as td:
            config = os.path.join(td, 'config.json')
            with open(config, 'w', encoding='utf-8') as f:
                json.dump(cfg, f)
            lines = _format_status_from_json({'cooldown': snapshot}, config, os.path.join(td, 'totals'))
        row = lines[lines.index('cooldown (剩余秒):') + 1]
        self.assertRegex(row, r'^  ide1\s+\d+s  ← openai1-opus, openai2-opus \(http_400: 不支持的消息内容类型\)$')

    def test_status_formatter_ignores_sentinel_in_snapshot_summary(self):
        from core.cli._format_ops import _format_status_from_json
        cfg = {'supplies': [{'id': 'ide1'}], 'routes': [], 'strategies': []}
        data = {'cooldown': {'ide1': {'remain': 4, 'reason': 'http_400',
                                      'status_summary': 'SENTINEL\n\x1b[31m'}}}
        with tempfile.TemporaryDirectory() as td:
            config = os.path.join(td, 'config.json')
            with open(config, 'w', encoding='utf-8') as f:
                json.dump(cfg, f)
            lines = _format_status_from_json(data, config, os.path.join(td, 'totals'))
        section = '\n'.join(lines[lines.index('cooldown (剩余秒):'):])
        self.assertIn('(http_400)', section)
        self.assertNotIn('SENTINEL', section)
        self.assertNotIn('\x1b', section)

    def test_summary_is_replaced_cleared_and_expires_with_cooldown(self):
        h, ns, _ = self.handler(body=base._anth_client_body())
        cd = ns.cooldown_store = server.CooldownStore()
        with patch('core.server.time.time', return_value=1000):
            self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)])
            self.assertEqual(cd.snapshot()['ide1'].get('status_summary'), '不支持的消息内容类型')
            cd.cooldown('ide1', 30, 'http_429')
            self.assertEqual(cd.snapshot()['ide1']['reason'], 'http_429')
            self.assertNotIn('status_summary', cd.snapshot()['ide1'])
            cd.cooldown('ide1', 30)
            self.assertEqual(cd.snapshot()['ide1']['reason'], 'http_429')
            self.assertNotIn('status_summary', cd.snapshot()['ide1'])
            cd.clear_all()
            self.assertEqual(cd.snapshot(), {})
        h2, _, _ = self.handler(body=base._anth_client_body())
        h2.server.cooldown_store = cd
        with patch('core.server.time.time', return_value=1100):
            self.run_queue(h2, [catpaw_ide.UpstreamError(400, ERROR)])
            self.assertEqual(cd.snapshot()['ide1'].get('status_summary'), '不支持的消息内容类型')
        with patch('core.server.time.time', return_value=1160):
            self.assertEqual(cd.snapshot(), {})
            cd.cooldown('ide1', 30, 'http_503')
            self.assertEqual(cd.snapshot()['ide1']['reason'], 'http_503')
            self.assertNotIn('status_summary', cd.snapshot()['ide1'])

    def test_success_and_successful_toolref_retry_do_not_cool(self):
        for queue in ([response_good()], [catpaw_ide.UpstreamError(400, ERROR), response_good()]):
            with self.subTest(attempts=len(queue)):
                h, ns, _ = self.handler()
                cd = ns.cooldown_store = server.CooldownStore()
                self.run_queue(h, queue)
                self.assertEqual(h._acc['status'], 200)
                self.assertEqual(cd.snapshot(), {})

    def test_retry_learn_then_only_same_supply_proactive_conversion(self):
        body = fixture(); before = copy.deepcopy(body)
        h, ns, cd = self.handler(body=body)
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), response_good()])
        self.assertEqual(body, before)
        self.assertEqual(seen[0]['messages'][1]['content'][0]['content'][1]['type'], 'tool_reference')
        self.assertEqual(seen[1]['messages'][1]['content'][0]['content'][1]['type'], 'text')
        self.assertEqual((h._acc['toolref_retry'], h._acc['toolref_learn']), (1, 1))
        self.assertTrue(ns.toolref_store.snapshot('ide1')); self.assertEqual(cd.calls, [])
        later = base._make_handler(ns, fixture())
        later._write_buffered_response = ModelProxyHandler._write_buffered_response.__get__(later)
        second = self.run_queue(later, [response_good()])
        self.assertEqual(second[0]['messages'][1]['content'][0]['content'][1]['type'], 'text')
        self.assertFalse(later._acc.get('toolref_retry', 0))
        self.assertFalse(later._acc.get('toolref_learn', 0))

    def test_retry_failure_does_not_learn_or_modify_fallback(self):
        h, ns, cd = self.handler([ide(), base._supply('fallback')])
        bodies = []
        def legacy(req, timeout):
            bodies.append(json.loads(req.data)); return response_good()
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR),
                                  catpaw_ide.UpstreamError(400, ERROR)], legacy=legacy)
        self.assertEqual(len(seen), 2); self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]['messages'][1]['content'][0]['content'][1]['type'], 'tool_reference')
        self.assertFalse(ns.toolref_store.snapshot('ide1')); self.assertEqual(len(cd.calls), 1)

    def test_cooldown_between_400_and_retry_skips_probe(self):
        h, ns, cd = self.handler([ide(), base._supply('fallback')])
        bodies = []
        def cooling(_n): cd._cooling.add('ide1')
        def legacy(req, timeout): bodies.append(json.loads(req.data)); return response_good()
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)], on_start=cooling, legacy=legacy)
        self.assertEqual(len(seen), 1); self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]['messages'][1]['content'][0]['content'][1]['type'], 'tool_reference')
        self.assertFalse(ns.toolref_store.snapshot('ide1'))

    def test_probe_pins_supply_even_if_higher_priority_recovers(self):
        h, ns, cd = self.handler([ide('first'), ide('second')])
        cd._cooling.add('first')
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), response_good()],
                              on_start=lambda n: cd._cooling.clear() if n == 1 else None)
        self.assertEqual(len(seen), 2)
        self.assertEqual(h._acc['supply'], 'second')
        self.assertTrue(ns.toolref_store.snapshot('second'))
        self.assertFalse(ns.toolref_store.snapshot('first'))

    def test_unrelated_400_and_non_catpaw_never_activate(self):
        h, ns, _ = self.handler()
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, '{"error":{"type":"invalid_request_error","message":"different"}}')])
        self.assertEqual(len(seen), 1); self.assertFalse(h._acc.get('toolref_retry', 0))
        h2, ns2, _ = self.handler([base._supply('legacy')])
        import urllib.error
        error = urllib.error.HTTPError('http://fake', 400, 'bad', {}, io.BytesIO(ERROR.encode()))
        with patch('core.server.urllib.request.urlopen', side_effect=error) as up:
            h2._forward('POST')
        self.assertEqual(up.call_count, 1)
        self.assertFalse(ns2.toolref_store.snapshot('legacy'))
        self.assertFalse(h2._acc.get('toolref_retry', 0))

    def test_different_catpaw_supply_does_not_inherit_pending(self):
        h, ns, _ = self.handler([ide('first'), ide('second')])
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR),
                                  catpaw_ide.UpstreamError(400, ERROR), response_good()])
        self.assertEqual([b['messages'][1]['content'][0]['content'][1]['type'] for b in seen],
                         ['tool_reference', 'text', 'tool_reference'])
        self.assertFalse(ns.toolref_store.snapshot('first'))
        self.assertFalse(ns.toolref_store.snapshot('second'))

    def test_stream_error_terminal_or_read_error_never_teaches(self):
        for mode in ('failed', 'read_error', 'no_terminal'):
            with self.subTest(mode=mode):
                body=fixture(); body['stream']=True
                h, ns, _ = self.handler(body=body)
                if mode == 'failed':
                    raw=(base._sse_event('message_start', {'type':'message_start','message':{'usage':{}}})
                         + base._sse_event('error', {'type':'error','error':{'type':'api_error','message':'fake'}})).encode()
                    resp=base._ChunkedResp([raw])
                elif mode == 'no_terminal':
                    resp=base._ChunkedResp([base._sse_event('message_start', {'type':'message_start','message':{'usage':{}}}).encode()])
                else:
                    class ReadError(base._ChunkedResp):
                        def read(self, n=-1): raise OSError('fake')
                    resp=ReadError([])
                self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), resp])
                self.assertFalse(ns.toolref_store.snapshot('ide1'))

    def test_real_writeback_never_learns_from_invalid_response_body(self):
        for payload in (b'{', b'{}', b'{"type":"error","error":{}}',
                        b'{"type":"message","role":"assistant","content":[],"stop_reason":"end_turn"}'):
            with self.subTest(payload=payload):
                h, ns, _ = self.handler()
                self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), base._FakeResp(payload)])
                self.assertFalse(ns.toolref_store.snapshot('ide1'))

    def test_stream_sniff_failover_preserves_original_body(self):
        body=fixture(); body['stream']=True
        h, ns, cd = self.handler([ide(), base._supply('fallback')], body=body)
        ns.config_store._body_rules = [{'pattern':'quota exceeded','match':'contains',
                                       'errorcode':'fake_limit'}]
        ns.config_store._cooldown_rules = [{'errorcode':['fake_limit'], 'cooldown_seconds':60}]
        bodies=[]
        def legacy(req, timeout):
            bodies.append(json.loads(req.data))
            return base._ChunkedResp([base._anth_sse_text('ok')])
        self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR),
                           base._ChunkedResp([base._anth_sse_text('quota exceeded')])], legacy=legacy)
        self.assertFalse(ns.toolref_store.snapshot('ide1'))
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]['messages'][1]['content'][0]['content'][1]['type'], 'tool_reference')
        self.assertEqual(h._acc['supply'], 'fallback')

    def test_failure_and_failover_do_not_expose_tool_name_in_feature_logs(self):
        h, ns, _ = self.handler()
        with self.assertLogs('core.server', level='INFO') as logs:
            self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), response_good()])
        relevant = [line for line in logs.output if 'toolref_' in line]
        self.assertEqual(len(relevant), 3)
        self.assertNotIn('fake_tool', '\n'.join(relevant))

    def test_stream_short_write_never_teaches(self):
        body=fixture(); body['stream']=True
        h, ns, _ = self.handler(body=body)
        class Short(io.BytesIO):
            def write(self, b):
                if b and b != b'0\r\n\r\n':
                    super().write(b[:-1])
                    return len(b)-1
                return super().write(b)
        h.wfile = Short()
        self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR),
                           base._ChunkedResp([base._anth_sse_text('ok')])])
        self.assertFalse(ns.toolref_store.snapshot('ide1'))
        self.assertEqual(h._acc['client_writeback'], 'short_write')

    def test_streamed_client_disconnect_after_content_never_teaches(self):
        body=fixture(); body['stream']=True
        h, ns, _ = self.handler(body=body)
        class FailTerminator(io.BytesIO):
            def write(self, b):
                if b == b'0\r\n\r\n': raise BrokenPipeError()
                return super().write(b)
        h.wfile=FailTerminator()
        self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR),
                           base._ChunkedResp([base._anth_sse_text('ok')])])
        self.assertFalse(ns.toolref_store.snapshot('ide1'))
        self.assertEqual(h._acc['client_writeback'], 'client_disconnect')

    def test_budget_retry_does_not_reuse_pending_conversion_or_learn(self):
        h, ns, _ = self.handler()
        ns.config_store.get_budget_retry = lambda: {'enabled': True, 'max_retries': 1}
        truncated = response_good('max_tokens')
        truncated._data = json.dumps({'type':'message','role':'assistant','content':[],
                                      'stop_reason':'max_tokens'}).encode()
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), truncated, response_good()])
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[1]['messages'][1]['content'][0]['content'][1]['type'], 'text')
        self.assertEqual(seen[2]['messages'][1]['content'][0]['content'][1]['type'], 'tool_reference')
        self.assertFalse(ns.toolref_store.snapshot('ide1'))

    def test_logged_request_reports_decision_without_tool_names(self):
        h, ns, _ = self.handler()
        events=iter([catpaw_ide.UpstreamError(400, ERROR), response_good()])
        def send(*args):
            value=next(events)
            if isinstance(value, BaseException): raise value
            return value
        with patch.object(catpaw_ide, 'resolve_paths', return_value=('fake', 'fake')), \
             patch.object(catpaw_ide, 'read_credential', return_value={}), \
             patch.object(catpaw_ide, 'start_request', side_effect=send), \
             self.assertLogs('model_proxy.access', level='INFO') as logs:
            h._forward_logged('POST')
        line='\n'.join(logs.output)
        self.assertIn('toolref_convert=1', line)
        self.assertIn('toolref_retry=1', line)
        self.assertIn('toolref_learn=1', line)
        self.assertNotIn('fake_tool', line)
        self.assertTrue(ns.toolref_store.snapshot('ide1'))

    def test_stream_body_error_does_not_learn_even_if_valid(self):
        body=fixture(); body['stream']=True
        h, ns, cd = self.handler(body=body)
        ns.config_store._body_rules = [{'pattern':'quota exceeded','match':'contains',
                                       'errorcode':'fake_limit'}]
        raw = base._anth_sse_text('quota exceeded')
        self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), base._ChunkedResp([raw])])
        self.assertFalse(ns.toolref_store.snapshot('ide1'))
        self.assertEqual(h._acc.get('body_error'), 'fake_limit')

    def test_bad_or_missing_tool_definition_does_not_retry(self):
        body = fixture(); body['tools'] = []
        h, ns, cd = self.handler(body=body)
        seen = self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR)])
        self.assertEqual(len(seen), 1); self.assertFalse(ns.toolref_store.snapshot('ide1'))
        self.assertFalse(h._acc.get('toolref_retry', 0))

    def test_truncated_or_client_disconnect_does_not_learn(self):
        for mode in ('truncated', 'disconnect', 'short'):
            with self.subTest(mode=mode):
                h, ns, _ = self.handler()
                if mode == 'disconnect':
                    class Broken(io.BytesIO):
                        def write(self, b): raise BrokenPipeError()
                    h.wfile = Broken()
                if mode == 'short':
                    class Short(io.BytesIO):
                        def write(self, b): return max(0, len(b)-1)
                    h.wfile = Short()
                reply = response_good('max_tokens' if mode == 'truncated' else 'end_turn')
                self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), reply])
                self.assertFalse(ns.toolref_store.snapshot('ide1'))

    def test_stream_complete_learns_but_incomplete_and_disconnect_do_not(self):
        for mode in ('ok', 'incomplete', 'disconnect'):
            with self.subTest(mode=mode):
                body=fixture(); body['stream']=True
                h, ns, _ = self.handler(body=body)
                if mode == 'disconnect':
                    class Broken(io.BytesIO):
                        def write(self, b): raise BrokenPipeError()
                    h.wfile = Broken()
                raw=base._anth_sse_text('ok')
                if mode == 'incomplete': raw=raw.replace(b'"end_turn"', b'"max_tokens"')
                self.run_queue(h, [catpaw_ide.UpstreamError(400, ERROR), base._ChunkedResp([raw])])
                self.assertEqual(ns.toolref_store.snapshot('ide1'), mode == 'ok')


class _CapturedLogs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []
        self.addFilter(server._req_filter)
        self.setFormatter(logging.Formatter('req_id=%(req_id)s %(message)s'))

    def emit(self, record):
        self.lines.append(self.format(record))


class _BrokenLogs(_CapturedLogs):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.calls = 0
        if mode == 'formatter':
            class BadFormatter(logging.Formatter):
                def format(self, record):
                    raise ValueError('synthetic formatter failure')
            self.setFormatter(BadFormatter())

    def emit(self, record):
        self.calls += 1
        if self.mode == 'writer':
            raise OSError('synthetic writer failure')
        self.format(record)


class AttemptObservationTests(unittest.TestCase):
    """Offline contract checks: real routing/writeback, synthetic I/O only."""

    def handler(self, supplies, body=None, *, rules=None, failover='on'):
        ns, _ = base._make_server(supplies, [s['id'] for s in supplies],
                                  body_rules=[], cooldown_rules=rules, failover=failover)
        cd = ns.cooldown_store = _FlowCooldown()
        ns.toolref_store = ToolRefConvertStore()
        h = base._make_handler(ns, fixture() if body is None else body)
        h._write_buffered_response = ModelProxyHandler._write_buffered_response.__get__(h)
        return h, ns, cd

    def run_request(self, h, *, credential=None, start=None, library=None, urlopen=None,
                    attempt_handler=None, sniff=False, timeline=None):
        access = _CapturedLogs()
        attempt = attempt_handler or _CapturedLogs()
        usage = []
        totals = server.UsageTotalsStore.__new__(server.UsageTotalsStore)
        if timeline is not None:
            access.emit = lambda record: (timeline.append('access'), access.lines.append(access.format(record)))
            attempt.emit = lambda record: (timeline.append(record.getMessage().split()[0]),
                                           attempt.lines.append(attempt.format(record)))
        attempt_log = logging.getLogger('model_proxy.attempt')
        access_log = logging.getLogger('model_proxy.access')
        old_level, old_propagate = attempt_log.level, attempt_log.propagate
        attempt_log.setLevel(logging.INFO)
        attempt_log.propagate = False
        attempt_log.addHandler(attempt)
        access_log.addHandler(access)
        self.addCleanup(attempt_log.removeHandler, attempt)
        self.addCleanup(access_log.removeHandler, access)
        self.addCleanup(setattr, attempt_log, 'level', old_level)
        self.addCleanup(setattr, attempt_log, 'propagate', old_propagate)
        fake_credential = {'accessToken': 'synthetic-at', 'refreshToken': 'synthetic-rt',
                           'attestation': 'synthetic-a', 'mis': 'synthetic-user'}
        if credential is None:
            credential = fake_credential
        if start is None:
            start = AssertionError('unexpected start_request')
        if library is None:
            library = AssertionError('unexpected library load')
        if urlopen is None:
            urlopen = AssertionError('unexpected urlopen')
        with ExitStack() as stack:
            stack.enter_context(patch.object(catpaw_ide, 'resolve_paths', return_value=('fake-credential', 'fake-library')))
            stack.enter_context(patch.object(catpaw_ide, 'read_credential',
                                             side_effect=credential if isinstance(credential, BaseException) else None,
                                             return_value=credential))
            start_patch = (patch.object(catpaw_ide, 'start_request', wraps=catpaw_ide.start_request)
                           if start == 'real' else patch.object(catpaw_ide, 'start_request', side_effect=start))
            start_spy = stack.enter_context(start_patch)
            stack.enter_context(patch.object(catpaw_ide._Library, 'get',
                                             side_effect=library if isinstance(library, BaseException) else None,
                                             return_value=library))
            stack.enter_context(patch.object(catpaw_ide, 'sniff_body_error', return_value=sniff))
            url_spy = stack.enter_context(patch('core.server.urllib.request.urlopen', side_effect=urlopen))
            stack.enter_context(patch.object(server, 'usage_totals', totals))
            def record_usage(_self, acc, ms):
                usage.append((copy.deepcopy(acc), ms))
                if timeline is not None:
                    timeline.append('usage')
            stack.enter_context(patch.object(server.UsageTotalsStore, 'record', autospec=True,
                                             side_effect=record_usage))
            stack.enter_context(patch.object(server.uuid, 'uuid4', return_value=SimpleNamespace(hex='abc12345' * 4)))
            try:
                h.do_POST()
            finally:
                attempt_log.removeHandler(attempt)
                access_log.removeHandler(access)
        return SimpleNamespace(access=access.lines, attempt=attempt, usage=usage,
                               start=start_spy, urlopen=url_spy)

    def events(self, result, kind, count):
        lines = result.attempt.lines
        events = [dict(re.findall(r'(?:^|\s)([^\s=]+)=([^\s]+)', line)) for line in lines]
        selected = [event for event in events if event.get('event') == kind]
        self.assertEqual(len(selected), count, f'missing {kind} observation; lines={lines!r}')
        return selected

    def assert_access(self, result, attempts, status):
        self.assertEqual(len(result.access), 1)
        self.assertIn(f'attempts={attempts}', result.access[0])
        self.assertIn(f'status={status}', result.access[0])
        self.assertEqual(len(result.usage), 1)
        self.assertEqual(result.usage[0][0]['attempts'], attempts)
        self.assertEqual(result.usage[0][0]['status'], status)

    def test_prepare_failure_and_bridge_failures_account_for_python_call_boundary(self):
        class NativeFailure:
            def __init__(self):
                self.calls = 0

            def CatpawStart(self, auth, body, conversation, error, size):
                self.calls += 1
                error.value = b'same synthetic bridge failure'
                return -1

        runs = []
        for mode in ('credential', 'load', 'native'):
            h, _, cd = self.handler([ide()])
            native = NativeFailure()
            credential = (catpaw_ide.CredentialError('synthetic credential failure')
                          if mode == 'credential' else None)
            library = (catpaw_ide.BridgeError('same synthetic bridge failure')
                       if mode == 'load' else native)
            result = self.run_request(h, credential=credential, start='real', library=library)
            self.assert_access(result, 1, 500)
            self.assertEqual((h._acc['status'], cd.calls), (500, []))
            self.assertEqual(result.start.call_count, 0 if mode == 'credential' else 1)
            self.assertEqual(native.calls, 1 if mode == 'native' else 0)
            self.assertEqual(result.urlopen.call_count, 0)
            runs.append((mode, h.wfile.getvalue(), result))
        self.assertEqual(runs[1][1], runs[2][1])
        for mode, _, result in runs:
            with self.subTest(mode=mode):
                event = self.events(result, 'attempt', 1)[0]
                self.assertEqual(event['stage'], 'prepare_fail' if mode == 'credential' else 'call_error')
                self.assertEqual(event['called'], '0' if mode == 'credential' else '1')
                self.assertEqual(event['disp'], 'local_500')
                self.assertEqual(event['round'], '1')
                self.assertNotIn('native_called', event)
                self.assertEqual(self.events(result, 'final', 1)[0]['status'], '500')

    def test_cooling_skip_only_reports_actual_scan(self):
        h, _, cd = self.handler([base._supply('A'), base._supply('B'), base._supply('C')])
        cd._cooling.add('A')
        with patch.object(cd, 'is_cooling', wraps=cd.is_cooling) as cooling:
            result = self.run_request(h, urlopen=lambda req, timeout: response_good())
        self.assert_access(result, 1, 200)
        self.assertEqual([c.args[0] for c in cooling.call_args_list], ['A', 'B'])
        self.assertEqual(result.urlopen.call_count, 1)
        self.assertEqual(cd.calls, [])
        self.assertEqual(h._acc['supply'], 'B')
        self.assertEqual(json.loads(h.wfile.getvalue())['content'][0]['text'], '正常回复')
        select = self.events(result, 'select', 1)[0]
        self.assertEqual(select['chosen'], 'B')
        self.assertEqual(select['selection'], 'scan')
        self.assertEqual(select['skip'], 'A:cooling')
        self.assertNotIn('C', select['skip'])
        self.assertEqual(self.events(result, 'attempt', 1)[0]['called'], '1')
        self.assertEqual(self.events(result, 'final', 1)[0]['status'], '200')

    def test_400_rotate_to_legacy_success_has_two_attempts_and_one_final(self):
        h, _, cd = self.handler([ide('A'), base._supply('B')],
                                rules=[{'errorcode': [400], 'cooldown_seconds': 60}])
        def first(*args):
            raise catpaw_ide.UpstreamError(400, '{"error":{"type":"invalid_request_error","message":"different"}}')
        sent = []
        def second(req, timeout):
            sent.append(json.loads(req.data))
            return response_good()
        result = self.run_request(h, start=first, urlopen=second)
        self.assert_access(result, 2, 200)
        self.assertEqual((result.start.call_count, result.urlopen.call_count), (1, 1))
        self.assertEqual(cd.calls, [('A', 60, 'http_400')])
        self.assertEqual(sent[0]['messages'][1]['content'][0]['content'][1]['type'], 'tool_reference')
        self.assertEqual(json.loads(h.wfile.getvalue())['content'][0]['text'], '正常回复')
        attempts = self.events(result, 'attempt', 2)
        self.assertEqual([(e['round'], e['sid'], e['called'], e['convert'], e['disp']) for e in attempts],
                         [('1', 'A', '1', '0', 'rotate'), ('2', 'B', '1', '0', 'commit')])
        final = self.events(result, 'final', 1)[0]
        self.assertEqual((final['round'], final['status']), ('2', '200'))
        self.assertEqual({e['req_id'] for e in attempts + [final]}, {'abc12345'})
        self.assertIn('req_id=abc12345', result.access[0])

    def test_failed_probe_does_not_convert_legacy_fallback(self):
        h, ns, cd = self.handler([ide('A'), base._supply('B')],
                                 rules=[{'errorcode': [400], 'cooldown_seconds': 60}])
        bodies = []
        def first(_lib, _cred, data):
            bodies.append(json.loads(data))
            raise catpaw_ide.UpstreamError(400, ERROR)
        def second(req, timeout):
            bodies.append(json.loads(req.data))
            return response_good()
        result = self.run_request(h, start=first, urlopen=second)
        self.assert_access(result, 3, 200)
        self.assertEqual((result.start.call_count, result.urlopen.call_count), (2, 1))
        self.assertEqual([b['messages'][1]['content'][0]['content'][1]['type'] for b in bodies],
                         ['tool_reference', 'text', 'tool_reference'])
        self.assertFalse(ns.toolref_store.snapshot('A'))
        self.assertEqual(cd.calls, [('A', 60, 'http_400')])
        self.assertEqual(json.loads(h.wfile.getvalue())['content'][0]['text'], '正常回复')
        attempts = self.events(result, 'attempt', 3)
        self.assertEqual([(e['round'], e['sid'], e['called'], e['convert'], e['disp']) for e in attempts],
                         [('1', 'A', '1', '0', 'reissue'), ('2', 'A', '1', '1', 'rotate'),
                          ('3', 'B', '1', '0', 'commit')])
        final = self.events(result, 'final', 1)[0]
        self.assertEqual((final['round'], final['status']), ('3', '200'))
        self.assertEqual({e['req_id'] for e in attempts + [final]}, {'abc12345'})

    def test_probe_learns_only_selected_sid_and_next_call_converts(self):
        h, ns, cd = self.handler([ide('A'), ide('B')])
        sent = []
        def send(_lib, _cred, data):
            sent.append(json.loads(data))
            if len(sent) == 1:
                raise catpaw_ide.UpstreamError(400, ERROR)
            return response_good()
        first = self.run_request(h, start=send)
        self.assert_access(first, 2, 200)
        self.assertTrue(ns.toolref_store.snapshot('A'))
        self.assertFalse(ns.toolref_store.snapshot('B'))
        second_h = base._make_handler(ns, fixture())
        second_h._write_buffered_response = ModelProxyHandler._write_buffered_response.__get__(second_h)
        second = self.run_request(second_h, start=send)
        self.assert_access(second, 1, 200)
        cd._cooling.add('A')
        third_h = base._make_handler(ns, fixture())
        third_h._write_buffered_response = ModelProxyHandler._write_buffered_response.__get__(third_h)
        third = self.run_request(third_h, start=send)
        self.assert_access(third, 1, 200)
        self.assertEqual([b['messages'][1]['content'][0]['content'][1]['type'] for b in sent],
                         ['tool_reference', 'text', 'text', 'tool_reference'])
        self.assertEqual((h._acc['supply'], second_h._acc['supply'], third_h._acc['supply']), ('A', 'A', 'B'))
        first_attempts = self.events(first, 'attempt', 2)
        self.assertEqual([(e['convert'], e['disp']) for e in first_attempts], [('0', 'reissue'), ('1', 'commit')])
        first_selects = self.events(first, 'select', 2)
        self.assertEqual([(e['chosen'], e['selection']) for e in first_selects], [('A', 'scan'), ('A', 'probe')])
        self.assertEqual(self.events(second, 'attempt', 1)[0]['convert'], '1')
        self.assertEqual(self.events(third, 'attempt', 1)[0]['convert'], '0')

    def test_budget_reissue_reselects_after_cooldown_expires(self):
        h, ns, cd = self.handler([base._supply('A', 'http://a/v1/messages'),
                                  base._supply('B', 'http://b/v1/messages')])
        ns.config_store.get_budget_retry = lambda: {'enabled': True, 'max_retries': 1}
        cd._cooling.add('A')
        sent = []
        def upstream(req, timeout):
            sent.append((req.full_url, json.loads(req.data)['max_tokens']))
            if len(sent) == 1:
                cd._cooling.clear()
                truncated = base._anth_good()
                truncated.update(content=[], stop_reason='max_tokens')
                return base._FakeResp(truncated)
            return response_good()
        with patch.object(cd, 'is_cooling', wraps=cd.is_cooling) as cooling:
            result = self.run_request(h, urlopen=upstream)
        self.assert_access(result, 2, 200)
        self.assertEqual(sent, [('http://b/v1/messages', 4096), ('http://a/v1/messages', 8192)])
        self.assertEqual([c.args[0] for c in cooling.call_args_list], ['A', 'B', 'A'])
        self.assertEqual(cd.calls, [])
        self.assertEqual(json.loads(h.wfile.getvalue())['content'][0]['text'], '正常回复')
        attempts = self.events(result, 'attempt', 2)
        self.assertEqual([(e['sid'], e['outcome'], e['disp']) for e in attempts],
                         [('B', 'truncated', 'reissue'), ('A', 'ok', 'commit')])
        selects = self.events(result, 'select', 2)
        self.assertEqual([e['chosen'] for e in selects], ['B', 'A'])
        self.assertEqual(selects[0]['skip'], 'A:cooling')
        self.assertEqual(self.events(result, 'final', 1)[0]['status'], '200')

    def test_observation_omits_sensitive_values_and_escapes_sid(self):
        body = fixture()
        body['tools'][0]['name'] = 'SENTINEL_TOOL'
        body['messages'][1]['content'][0]['content'][1]['tool_name'] = 'SENTINEL_TOOL'
        body['messages'][1]['content'][0]['content'][0]['text'] = 'SENTINEL_BODY'
        sid = 'route\ninjected=value'
        h, _, cd = self.handler([ide(sid)], body=body)
        credential = {'accessToken': 'SENTINEL_CREDENTIAL', 'refreshToken': 'synthetic-rt',
                      'attestation': 'synthetic-a', 'mis': 'synthetic-user'}
        def fail(*args):
            raise catpaw_ide.BridgeError('SENTINEL_EXCEPTION')
        result = self.run_request(h, credential=credential, start=fail)
        self.assert_access(result, 1, 500)
        self.assertEqual(cd.calls, [])
        self.assertEqual(result.start.call_count, 1)
        attempt = self.events(result, 'attempt', 1)[0]
        self.events(result, 'final', 1)
        for line in result.attempt.lines:
            self.assertEqual(len(line.splitlines()), 1)
            for secret in ('SENTINEL_TOOL', 'SENTINEL_BODY', 'SENTINEL_CREDENTIAL',
                           'SENTINEL_EXCEPTION', 'injected=value'):
                self.assertNotIn(secret, line)
            self.assertNotRegex(line, r'\b(?:usage_in|usage_out|input_tokens|output_tokens)=')
        self.assertNotIn('\n', attempt['sid'])

    def test_bridge_400_safe_message_requires_unique_exact_structured_match(self):
        from core import toolref_guard
        safe_message = getattr(toolref_guard, 'bridge_400_safe_message', None)
        self.assertTrue(callable(safe_message), 'missing bridge 400 safe message helper')
        known = ERROR.encode('utf-8')
        duplicate = ('{"error":{"type":"invalid_request_error",'
                     '"message":"不支持的消息内容类型","message":"SENTINEL"}}').encode('utf-8')
        unknown = json.dumps({'error': {'type': 'invalid_request_error',
                                        'message': 'SENTINEL\n\x1b'}}, ensure_ascii=False).encode('utf-8')
        wrong_type = json.dumps({'error': {'type': 'api_error',
                                           'message': '不支持的消息内容类型'}}, ensure_ascii=False).encode('utf-8')
        self.assertEqual(safe_message(400, known), '不支持的消息内容类型')
        for status, body in ((502, known), (400, duplicate), (400, unknown),
                             (400, wrong_type), (400, b'{')):
            with self.subTest(status=status, body=body):
                self.assertEqual(safe_message(status, body), '')

    def test_bridge_400_mapping_requires_exact_type_and_status(self):
        from core import toolref_guard
        classify = getattr(toolref_guard, 'classify_bridge_400', None)
        self.assertTrue(callable(classify), 'missing bridge 400 classifier')
        known = {
            'CatPaw IDE 没有已验证的结构化输出参数': 'format_unsupported',
            '当前账号目录中没有该模型，请刷新模型列表': 'model_absent',
            'CatPaw IDE 需要函数工具名称与 input_schema': 'tool_shape',
            '工具名称重复': 'name_duplicate',
            '工具名称映射冲突': 'alias_conflict',
            '指定工具不存在': 'tool_missing',
            '消息内容必须是字符串或数组': 'content_shape',
            '消息角色无效': 'role_invalid',
            '文件文字总计超过 500000 字符': 'doc_limit',
            '不支持的消息内容类型': 'unknown_block',
            '工具调用格式无效': 'call_shape',
            '工具结果缺少匹配调用': 'result_unmatched',
            '工具调用缺少结果': 'pending_unclosed',
            '消息不能为空': 'empty_messages',
            '请求不是有效 JSON': 'bad_json',
            '系统指令仅支持文本': 'system_non_text',
            '系统指令格式无效': 'system_format',
            '缺少 messages': 'no_messages',
        }
        for message, reason in known.items():
            payload = json.dumps({'error': {'type': 'invalid_request_error', 'message': message}},
                                 ensure_ascii=False).encode()
            with self.subTest(reason=reason):
                self.assertEqual(classify(400, payload), reason)
                self.assertEqual(classify(502, payload), 'unknown')
        for payload in (b'{', b'[]', b'{"error":{}}',
                        b'{"error":{"type":"api_error","message":"unknown"}}'):
            self.assertEqual(classify(400, payload), 'unknown')

    def test_diagnostic_classifies_only_exact_ide_400(self):
        cases = [('ide_known', 400, ERROR, 'bridge_local_reject', 'unknown_block'),
                 ('legacy_same', 400, ERROR, 'returned', 'unknown'),
                 ('ide_unknown', 400, '{"error":{"type":"invalid_request_error","message":"other"}}', 'returned', 'unknown'),
                 ('ide_502', 502, ERROR, 'returned', 'unknown')]
        runs = []
        for mode, status, body, stage, reason in cases:
            supply = base._supply('A') if mode == 'legacy_same' else ide('A')
            h, _, cd = self.handler([supply], body=base._anth_client_body(), failover='off')
            def ide_fail(*args):
                raise catpaw_ide.UpstreamError(status, body)
            def legacy_fail(req, timeout):
                raise urllib.error.HTTPError(req.full_url, status, 'bad', {}, io.BytesIO(body.encode()))
            result = self.run_request(h, start=ide_fail, urlopen=legacy_fail)
            self.assert_access(result, 1, status)
            self.assertEqual(cd.calls, [])
            self.assertEqual(json.loads(h.wfile.getvalue())['error']['message'].startswith(f'upstream error {status}:'), True)
            runs.append((mode, stage, reason, result))
        for mode, stage, reason, result in runs:
            with self.subTest(mode=mode):
                attempt = self.events(result, 'attempt', 1)[0]
                self.assertEqual(attempt['stage'], stage)
                self.assertEqual(attempt.get('go_reason', 'unknown'), reason)
                if reason != 'unknown':
                    self.assertEqual(attempt['go_stage'], 'go_bridge')
                self.assertEqual(self.events(result, 'final', 1)[0]['status'],
                                 '502' if mode == 'ide_502' else '400')

    def test_committed_sse_error_is_failed_not_successful(self):
        body = fixture()
        body['stream'] = True
        h, _, cd = self.handler([ide('A'), base._supply('B')], body=body)
        raw = (base._sse_event('message_start', {'type': 'message_start', 'message': {'usage': {}}})
               + base._sse_event('error', {'type': 'error', 'error': {'type': 'api_error', 'message': 'fake'}})).encode()
        result = self.run_request(h, start=lambda *_: base._ChunkedResp([raw]))
        self.assert_access(result, 1, 200)
        self.assertEqual((result.start.call_count, result.urlopen.call_count), (1, 0))
        self.assertEqual(cd.calls, [])
        self.assertEqual((h._acc['response_committed'], h._acc['stream_integrity'], h._acc['terminal_status']),
                         (1, 'valid', 'failed'))
        self.assertEqual(base._decode_chunked(h.wfile.getvalue()), raw)
        attempt = self.events(result, 'attempt', 1)[0]
        self.assertEqual((attempt['stage'], attempt['outcome'], attempt['disp']), ('stream_end', 'fail_stream', 'commit'))
        self.assertEqual((attempt['response_committed'], attempt['stream_integrity'], attempt['terminal_status']),
                         ('1', 'valid', 'failed'))
        final = self.events(result, 'final', 1)[0]
        self.assertEqual((final['status'], final['final']), ('200', 'failed'))

    def test_body_error_rotation_and_unconfigured_passthrough_are_not_ok(self):
        runs = []
        for configured in (True, False):
            with self.subTest(configured=configured):
                supplies = [base._supply('A'), base._supply('B')]
                rules = [{'errorcode': ['body_problem'], 'cooldown_seconds': 60}] if configured else []
                h, ns, cd = self.handler(supplies, body=base._anth_client_body(), rules=rules)
                ns.config_store._body_rules = [{'pattern': 'synthetic quota', 'errorcode': 'body_problem'}]
                queue = iter([base._FakeResp(base._anth_body_error('synthetic quota')), response_good()])
                result = self.run_request(h, urlopen=lambda req, timeout: next(queue))
                self.assert_access(result, 2 if configured else 1, 200)
                self.assertEqual(result.urlopen.call_count, 2 if configured else 1)
                self.assertEqual(cd.calls, [('A', 60, 'body_problem')] if configured else [])
                runs.append((configured, result))
        for configured, result in runs:
            with self.subTest(configured=configured):
                attempts = self.events(result, 'attempt', 2 if configured else 1)
                self.assertEqual((attempts[0]['outcome'], attempts[0]['disp']),
                                 ('fail_body', 'rotate' if configured else 'passthrough'))
                if configured:
                    self.assertEqual((attempts[1]['outcome'], attempts[1]['disp']), ('ok', 'commit'))

    def test_stream_unexpected_eof_and_bridge_read_failure_close_one_attempt(self):
        class BridgeReadError(base._ChunkedResp):
            def read(self, n=-1):
                raise catpaw_ide.BridgeError('synthetic bridge read failure')
        runs = []
        for mode in ('eof', 'bridge_error'):
            with self.subTest(mode=mode):
                body = fixture()
                body['stream'] = True
                h, _, cd = self.handler([ide('A')], body=body)
                if mode == 'eof':
                    raw = base._sse_event('message_start', {'type': 'message_start',
                                          'message': {'usage': {}}}).encode()
                    response = base._ChunkedResp([raw])
                else:
                    response = BridgeReadError([])
                result = self.run_request(h, start=lambda *_: response)
                self.assert_access(result, 1, 200)
                self.assertEqual((result.start.call_count, result.urlopen.call_count, cd.calls), (1, 0, []))
                self.assertEqual((h._acc['response_committed'], h._acc['stream_integrity'],
                                  h._acc['terminal_status']), (1, 'invalid', 'open'))
                runs.append((mode, result))
        for mode, result in runs:
            with self.subTest(mode=mode):
                attempt = self.events(result, 'attempt', 1)[0]
                self.assertEqual((attempt['stage'], attempt['outcome'], attempt['disp']),
                                 ('stream_end', 'fail_stream', 'commit'))
                self.assertEqual((attempt['response_committed'], attempt['stream_integrity'],
                                  attempt['terminal_status']), ('1', 'invalid', 'open'))
                self.assertEqual(self.events(result, 'final', 1)[0]['final'], 'failed')

    def test_candidate_exhaustion_emits_previous_attempt_before_empty_select(self):
        h, ns, cd = self.handler([base._supply('A'), base._supply('B')], body=base._anth_client_body(),
                                 rules=[{'errorcode': [400], 'cooldown_seconds': 60}])
        ns.config_store._routes_map['r1']['tiers']['opus'] = ['A']
        ns.config_store._routes_map['r2'] = {'id': 'r2', 'tiers': {'opus': ['B']}, 'failover': 'on'}
        ns.config_store._strategies[0].pop('route_id')
        ns.config_store._strategies[0]['route_pool'] = [{'route_id': 'r1', 'weight': 1},
                                                        {'route_id': 'r2', 'weight': 1}]
        calls = []
        def upstream(req, timeout):
            calls.append(json.loads(req.data))
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 400, 'bad', {}, io.BytesIO(b'{"error":{"message":"x"}}'))
            return response_good()
        with patch.object(cd, 'is_cooling', wraps=cd.is_cooling) as cooling:
            result = self.run_request(h, urlopen=upstream)
        self.assert_access(result, 2, 200)
        self.assertEqual((len(calls), cd.calls), (2, [('A', 60, 'http_400')]))
        self.assertEqual([item.args[0] for item in cooling.call_args_list], ['A', 'B'])
        fields = [dict(re.findall(r'(?:^|\s)([^\s=]+)=([^\s]+)', line))
                  for line in result.attempt.lines]
        self.assertEqual([(e['event'], e.get('round'), e.get('chosen')) for e in fields],
                         [('select', '1', 'A'), ('attempt', '1', None), ('select', '1', 'none'),
                          ('select', '2', 'B'), ('attempt', '2', None), ('final', '2', None)])
        self.assertEqual((fields[2]['candidate_idx'], fields[3]['candidate_idx']), ('0', '1'))

    def test_lost_first_attempt_is_not_replayed(self):
        class DropFirst(_CapturedLogs):
            def emit(self, record):
                text = self.format(record)
                if 'event=attempt ' in text and 'round=1 ' in text:
                    raise OSError('synthetic attempt write failure')
                self.lines.append(text)
        h, _, cd = self.handler([base._supply('A'), base._supply('B')], body=base._anth_client_body(),
                                rules=[{'errorcode': [400], 'cooldown_seconds': 60}])
        calls = []
        def upstream(req, timeout):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 400, 'bad', {}, io.BytesIO(b'{"error":{"message":"x"}}'))
            return response_good()
        result = self.run_request(h, urlopen=upstream, attempt_handler=DropFirst())
        self.assert_access(result, 2, 200)
        self.assertEqual((len(calls), cd.calls), (2, [('A', 60, 'http_400')]))
        self.assertEqual([a['round'] for a in self.events(result, 'attempt', 1)], ['2'])
        self.assertEqual(self.events(result, 'final', 1)[0]['round'], '2')

    def test_final_attempt_is_emitted_after_health_access_and_usage(self):
        h, ns, cd = self.handler([base._supply('A')], body=base._anth_client_body())
        timeline = []
        ns.stream_health_store = SimpleNamespace(record=lambda sid, integrity: timeline.append('health'))
        result = self.run_request(h, urlopen=lambda req, timeout: response_good(), timeline=timeline)
        self.assert_access(result, 1, 200)
        self.assertEqual((result.urlopen.call_count, cd.calls), (1, []))
        self.assertEqual(timeline, ['event=select', 'health', 'access', 'usage',
                                    'event=attempt', 'event=final'])
        self.assertEqual(self.events(result, 'final', 1)[0]['round'], '1')

    def test_no_supply_does_not_create_attempt(self):
        h, _, cd = self.handler([base._supply('A')], body=base._anth_client_body())
        cd._cooling.add('A')
        with patch.object(cd, 'is_cooling', wraps=cd.is_cooling) as cooling:
            result = self.run_request(h)
        self.assert_access(result, 0, 503)
        self.assertEqual((result.start.call_count, result.urlopen.call_count), (0, 0))
        self.assertEqual([call.args[0] for call in cooling.call_args_list], ['A'])
        self.assertEqual(self.events(result, 'select', 1)[0]['chosen'], 'none')
        self.events(result, 'attempt', 0)
        final = self.events(result, 'final', 1)[0]
        self.assertEqual((final['round'], final['status']), ('0', '503'))

    def test_cached_stream_completion_is_not_reused_for_next_failed_stream(self):
        class BridgeReadError(base._ChunkedResp):
            def read(self, n=-1):
                raise catpaw_ide.BridgeError('synthetic bridge read failure')
        body = fixture()
        body['stream'] = True
        h, ns, cd = self.handler([ide('A'), ide('B')], body=body)
        ns.config_store._body_rules = [{'pattern': 'synthetic quota', 'errorcode': 'body_problem'}]
        ns.config_store._cooldown_rules = [{'errorcode': ['body_problem'], 'cooldown_seconds': 60}]
        seen = []
        def start(_lib, _cred, data):
            seen.append(json.loads(data))
            if len(seen) == 1:
                return base._ChunkedResp([base._anth_sse_text('synthetic quota')])
            return BridgeReadError([])
        result = self.run_request(h, start=start, sniff=True)
        self.assert_access(result, 2, 502)
        self.assertEqual((len(seen), result.urlopen.call_count), (2, 0))
        self.assertEqual(cd.calls, [('A', 60, 'body_problem')])
        self.assertEqual((h._acc['response_committed'], h._acc['stream_integrity'],
                          h._acc['terminal_status']), (0, '', ''))
        attempts = self.events(result, 'attempt', 2)
        self.assertEqual((attempts[0]['sid'], attempts[0]['outcome'], attempts[0]['disp']),
                         ('A', 'fail_body', 'rotate'))
        self.assertEqual(attempts[1]['sid'], 'B')
        self.assertNotEqual(attempts[1]['outcome'], 'ok')
        self.assertNotEqual(attempts[1].get('terminal_status'), 'completed')
        self.assertEqual(self.events(result, 'final', 1)[0]['status'], '502')
        committed_h, committed_ns, committed_cd = self.handler([ide('A'), base._supply('B')], body=body)
        committed_ns.config_store._body_rules = [{'pattern': 'synthetic quota', 'errorcode': 'body_problem'}]
        committed_ns.config_store._cooldown_rules = [{'errorcode': ['body_problem'], 'cooldown_seconds': 60}]
        committed = self.run_request(committed_h,
            start=lambda *_: base._ChunkedResp([base._anth_sse_text('synthetic quota')]),
            urlopen=lambda req, timeout: BridgeReadError([]), sniff=True)
        self.assert_access(committed, 2, 200)
        self.assertEqual((committed.start.call_count, committed.urlopen.call_count, committed_cd.calls),
                         (1, 1, [('A', 60, 'body_problem')]))
        self.assertEqual((committed_h._acc['response_committed'], committed_h._acc['stream_integrity'],
                          committed_h._acc['terminal_status']), (1, 'invalid', 'open'))
        committed_attempts = self.events(committed, 'attempt', 2)
        self.assertEqual((committed_attempts[1]['sid'], committed_attempts[1]['outcome'],
                          committed_attempts[1]['disp'], committed_attempts[1]['terminal_status']),
                         ('B', 'fail_stream', 'commit', 'open'))

    def test_translated_stream_failures_record_existing_terminal_state(self):
        cases = [
            ('chat', 'anthropic', 'data: {"error":{"type":"api_error","message":"synthetic"}}\n\n'.encode()),
            ('responses', 'anthropic', base._sse_event('response.failed', {'type': 'response.failed',
                         'response': {'status': 'failed', 'error': {'type': 'server_error', 'message': 'synthetic'}}}).encode()),
            ('anthropic', 'responses', base._sse_event('error', {'type': 'error',
                          'error': {'type': 'api_error', 'message': 'synthetic'}}).encode()),
        ]
        runs = []
        for target, source, raw in cases:
            with self.subTest(target=target, source=source):
                url = {'chat': 'http://up/v1/chat/completions', 'responses': 'http://up/v1/responses',
                       'anthropic': 'http://up/v1/messages'}[target]
                supply = dict(base._supply('A', url), protocol=target)
                body = (base._anth_client_body(stream=True) if source == 'anthropic'
                        else {'model': 'claude-opus', 'input': 'hi', 'stream': True})
                h, _, cd = self.handler([supply], body=body)
                if source == 'responses':
                    h.path = '/v1/responses'
                response = base._ChunkedResp([raw])
                result = self.run_request(h, urlopen=lambda req, timeout: response)
                self.assert_access(result, 1, 200)
                self.assertEqual((result.urlopen.call_count, cd.calls, response.closed), (1, [], True))
                self.assertEqual((h._acc['response_committed'], h._acc['stream_integrity'],
                                  h._acc['terminal_status']), (1, 'valid', 'failed'))
                self.assertEqual(self.events(result, 'final', 1)[0]['final'], 'failed')
                self.assertIn(b'error', h.wfile.getvalue())
                runs.append((target, source, result))
        for target, source, result in runs:
            with self.subTest(target=target, source=source):
                attempt = self.events(result, 'attempt', 1)[0]
                self.assertEqual((attempt['stage'], attempt['outcome'], attempt['disp']),
                                 ('stream_end', 'fail_stream', 'commit'))
                self.assertEqual((attempt['response_committed'], attempt['stream_integrity'],
                                  attempt['terminal_status']), ('1', 'valid', 'failed'))
                self.assertEqual((attempt['called'], attempt['http_status'], attempt['req_id']),
                                 ('1', '200', 'abc12345'))
                self.assertIn('usage_in=0 usage_out=0', result.access[0])

    def test_translated_buffered_known_failures_are_not_unknown(self):
        cases = [('chat_bad_json', 'chat'), ('responses_bad_json', 'responses'),
                 ('anthropic_error_envelope', 'anthropic')]
        runs = []
        for case, target in cases:
            with self.subTest(case=case):
                url = {'chat': 'http://up/v1/chat/completions', 'responses': 'http://up/v1/responses',
                       'anthropic': 'http://up/v1/messages'}[target]
                supply = dict(base._supply('A', url), protocol=target)
                body = (base._anth_client_body() if target != 'anthropic'
                        else {'model': 'claude-opus', 'input': 'hi'})
                h, _, cd = self.handler([supply], body=body)
                if target == 'anthropic':
                    h.path = '/v1/responses'
                payload = (b'{invalid' if target != 'anthropic' else
                           {'type': 'error', 'error': {'type': 'api_error', 'message': 'synthetic'}})
                response = base._FakeResp(payload)
                result = self.run_request(h, urlopen=lambda req, timeout: response)
                status = 200 if target == 'anthropic' else 500
                self.assert_access(result, 1, status)
                self.assertEqual((result.urlopen.call_count, cd.calls, response.closed), (1, [], True))
                if target == 'anthropic':
                    self.assertEqual(json.loads(h.wfile.getvalue())['status'], 'failed')
                else:
                    self.assertIn(b'proxy translate failed', h.wfile.getvalue())
                runs.append((case, result))
        for case, result in runs:
            with self.subTest(case=case):
                attempt = self.events(result, 'attempt', 1)[0]
                self.assertEqual((attempt['http_status'], attempt['outcome'], attempt['disp']),
                                 ('200', 'fail_body', 'commit' if case == 'anthropic_error_envelope' else 'local_500'))
                if case == 'anthropic_error_envelope':
                    self.assertEqual(self.events(result, 'final', 1)[0]['final'], 'failed')

    def test_translation_non_500_errors_do_not_claim_local_500(self):
        cases = [
            ('chat', 429, {'error': {'type': 'rate_limit_error', 'message': 'synthetic rate'}}),
            ('responses', 400, {'status': 'failed', 'error': {'type': 'invalid_request_error',
                                                               'message': 'synthetic invalid'}}),
        ]
        runs = []
        for target, expected_status, payload in cases:
            with self.subTest(target=target):
                path = 'http://up/v1/chat/completions' if target == 'chat' else 'http://up/v1/responses'
                supply = dict(base._supply('A', path), protocol=target)
                h, _, cd = self.handler([supply], body=base._anth_client_body())
                response = base._FakeResp(payload)
                result = self.run_request(h, urlopen=lambda req, timeout: response)
                self.assert_access(result, 1, expected_status)
                self.assertEqual((result.urlopen.call_count, cd.calls, response.closed), (1, [], True))
                self.assertIn(b'proxy translate failed', h.wfile.getvalue())
                self.assertEqual((h._acc['status'], h._acc['usage_in'], h._acc['usage_out']),
                                 (expected_status, 0, 0))
                runs.append((target, result))
        for target, result in runs:
            with self.subTest(target=target):
                attempt = self.events(result, 'attempt', 1)[0]
                self.assertEqual((attempt['http_status'], attempt['outcome'], attempt['disp']),
                                 ('200', 'fail_body', 'unknown'))

    def test_translated_error_writeback_preserves_disconnect_and_short_write(self):
        payload = {'type': 'error', 'error': {'type': 'api_error', 'message': 'synthetic'}}
        class Broken(io.BytesIO):
            def write(self, data):
                raise BrokenPipeError()
        class Short(io.BytesIO):
            def write(self, data):
                return super().write(data[:-1])
        for mode, writer, expected_outcome, expected_final in (
                ('disconnect', Broken, 'client_disconnect', 'client_disconnect'),
                ('short', Short, 'unknown', 'failed')):
            with self.subTest(mode=mode):
                h, _, cd = self.handler([base._supply('A')],
                                         body={'model': 'claude-opus', 'input': 'hi'})
                h.path = '/v1/responses'
                h.wfile = writer()
                result = self.run_request(h, urlopen=lambda req, timeout: base._FakeResp(payload))
                self.assert_access(result, 1, 200)
                self.assertEqual((result.urlopen.call_count, cd.calls), (1, []))
                self.assertEqual(h._acc['client_writeback'], 'client_disconnect' if mode == 'disconnect' else 'short_write')
                attempt = self.events(result, 'attempt', 1)[0]
                self.assertEqual((attempt['outcome'], attempt['disp']), (expected_outcome, 'commit'))
                self.assertEqual(self.events(result, 'final', 1)[0]['final'], expected_final)

    def test_stream_body_error_after_commit_is_not_success(self):
        body = fixture()
        body['stream'] = True
        h, ns, cd = self.handler([ide('A')], body=body)
        ns.config_store._body_rules = [{'pattern': 'synthetic quota', 'errorcode': 'body_problem'}]
        ns.config_store._cooldown_rules = [{'errorcode': ['body_problem'], 'cooldown_seconds': 60}]
        raw = base._anth_sse_text('synthetic quota')
        result = self.run_request(h, start=lambda *_: base._ChunkedResp([raw]), sniff=False)
        self.assert_access(result, 1, 200)
        self.assertEqual((result.start.call_count, result.urlopen.call_count), (1, 0))
        self.assertEqual(base._decode_chunked(h.wfile.getvalue()), raw)
        self.assertEqual(cd.calls, [('A', 60, 'body_problem')])
        self.assertEqual(h._acc['_body_error_cooldown_attempt'], (1, 'A'))
        self.assertEqual((h._acc['response_committed'], h._acc['stream_integrity'],
                          h._acc['terminal_status']), (1, 'valid', 'completed'))
        attempt = self.events(result, 'attempt', 1)[0]
        self.assertEqual((attempt['outcome'], attempt['disp']), ('fail_body', 'commit'))
        self.assertNotEqual(self.events(result, 'final', 1)[0]['final'], 'completed')

    def test_sniff_body_error_without_cooldown_is_failed_attempt(self):
        body = fixture()
        body['stream'] = True
        h, ns, cd = self.handler([ide('A')], body=body)
        ns.config_store._body_rules = [{'pattern': 'synthetic quota', 'errorcode': 'body_problem'}]
        ns.config_store._cooldown_rules = []
        result = self.run_request(h, start=lambda *_: base._ChunkedResp(
                                  [base._anth_sse_text('synthetic quota')]), sniff=True)
        self.assert_access(result, 1, 503)
        self.assertEqual((result.start.call_count, result.urlopen.call_count, cd.calls), (1, 0, []))
        self.assertEqual(h._acc['response_committed'], 0)
        attempt = self.events(result, 'attempt', 1)[0]
        self.assertEqual(attempt['outcome'], 'fail_body')
        self.assertNotEqual(attempt['disp'], 'commit')
        self.assertEqual(self.events(result, 'final', 1)[0]['status'], '503')

    def test_incomplete_200_responses_do_not_claim_success(self):
        cases = [(mode, payload) for mode, payload in [
            ('anthropic', dict(base._anth_good(), stop_reason='tool_use')),
            ('anthropic', dict(base._anth_good(), content=[42])),
            ('responses', {'status': 'completed'})]]
        runs = []
        for mode, payload in cases:
            with self.subTest(payload=payload):
                if mode == 'responses':
                    supply = dict(base._supply('A', 'http://up/v1/responses'), protocol='responses')
                    h, _, cd = self.handler([supply], body={'model': 'claude-opus', 'input': 'hi'})
                    h.path = '/v1/responses'
                else:
                    h, _, cd = self.handler([base._supply('A')], body=base._anth_client_body())
                result = self.run_request(h, urlopen=lambda req, timeout: base._FakeResp(payload))
                self.assert_access(result, 1, 200)
                self.assertEqual((result.urlopen.call_count, cd.calls), (1, []))
                self.assertEqual(json.loads(h.wfile.getvalue()), payload)
                runs.append((mode, result))
        for mode, result in runs:
            with self.subTest(mode=mode):
                self.assertNotEqual(self.events(result, 'attempt', 1)[0]['outcome'], 'ok')

    def test_cross_protocol_budget_retry_is_recorded(self):
        from tests import test_budget_retry as budget
        cases = [('chat', budget._chat_truncated(), budget._chat_good(), 'max_completion_tokens'),
                 ('responses', budget._resp_truncated(), budget._resp_good(), 'max_output_tokens')]
        runs = []
        for protocol, truncated, success, field in cases:
            with self.subTest(protocol=protocol):
                h, ns, cd = self.handler([budget._supply('A', protocol)], body=base._anth_client_body(max_tokens=4096))
                ns.config_store.get_budget_retry = lambda: {'enabled': True, 'max_retries': 1}
                sent = []
                def upstream(req, timeout):
                    sent.append(json.loads(req.data))
                    return base._FakeResp(truncated if len(sent) == 1 else success)
                result = self.run_request(h, urlopen=upstream)
                self.assert_access(result, 2, 200)
                self.assertEqual([body[field] for body in sent], [4096, 8192])
                self.assertEqual(cd.calls, [])
                self.assertEqual(json.loads(h.wfile.getvalue())['stop_reason'], 'end_turn')
                runs.append((protocol, result))
        for protocol, result in runs:
            with self.subTest(protocol=protocol):
                attempts = self.events(result, 'attempt', 2)
                self.assertEqual((attempts[0]['outcome'], attempts[0]['disp']), ('truncated', 'reissue'))
                self.assertEqual(attempts[1]['disp'], 'commit')

    def test_adaptive_http_retries_are_observed_as_reissue(self):
        from core.thinking_guard import ToolStrictStore
        from tests.test_thinking_strip_retry import _SIG_400, _strip_client_body
        variants = [
            ('thinking', _strip_client_body(), base._supply('A'), _SIG_400),
            ('reasoning', base._anth_client_body(thinking={'type': 'adaptive'},
                                                  output_config={'effort': 'high'}),
             base._supply('A'), b'{"error":{"message":"output_config is not permitted"}}'),
            ('strict', base._anth_client_body(),
             dict(base._supply('A', 'http://up/v1/responses'), protocol='responses'),
             b'{"error":{"message":"strict mode requires additionalProperties"}}'),
        ]
        runs = []
        for mode, body, supply, error in variants:
            with self.subTest(mode=mode):
                h, ns, cd = self.handler([supply], body=body)
                ns.tool_strict_store = ToolStrictStore()
                bodies = []
                def upstream(req, timeout):
                    bodies.append(json.loads(req.data))
                    if len(bodies) == 1:
                        raise urllib.error.HTTPError(req.full_url, 400, 'bad', {}, io.BytesIO(error))
                    if mode == 'strict':
                        from tests.test_budget_retry import _resp_good
                        return base._FakeResp(_resp_good())
                    return response_good()
                result = self.run_request(h, urlopen=upstream)
                self.assert_access(result, 2, 200)
                self.assertEqual((len(bodies), cd.calls), (2, []))
                self.assertEqual(json.loads(h.wfile.getvalue())['stop_reason'], 'end_turn')
                runs.append((mode, result))
        for mode, result in runs:
            with self.subTest(mode=mode):
                attempts = self.events(result, 'attempt', 2)
                self.assertEqual((attempts[0]['outcome'], attempts[0]['disp']), ('fail_http', 'reissue'))
                self.assertEqual([item['chosen'] for item in self.events(result, 'select', 2)], ['A', 'A'])

    def test_pending_attempt_survives_select_exception(self):
        supply = base._supply('A')
        h, ns, cd = self.handler([supply], body=base._anth_client_body(),
                                 rules=[{'errorcode': [400], 'cooldown_seconds': 60}])
        ns.config_store._routes_map['r1']['tiers']['opus'].append({})
        def upstream(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 400, 'bad', {}, io.BytesIO(b'{"error":{"message":"x"}}'))
        result = self.run_request(h, urlopen=upstream)
        self.assert_access(result, 1, 502)
        self.assertEqual((result.urlopen.call_count, cd.calls), (1, [('A', 60, 'http_400')]))
        attempt = self.events(result, 'attempt', 1)[0]
        self.assertEqual((attempt['round'], attempt['sid'], attempt['disp']), ('1', 'A', 'rotate'))
        self.assertEqual(self.events(result, 'final', 1)[0]['status'], '502')

    def test_unknown_200_body_does_not_become_success(self):
        h, _, cd = self.handler([base._supply('A')], body=base._anth_client_body())
        result = self.run_request(h, urlopen=lambda req, timeout: base._FakeResp(b'not-json'))
        self.assert_access(result, 1, 200)
        self.assertEqual((h.wfile.getvalue(), cd.calls), (b'not-json', []))
        self.assertNotEqual(self.events(result, 'attempt', 1)[0]['outcome'], 'ok')

    def test_successful_200_error_envelope_never_records_ok(self):
        payload = {'type': 'error', 'error': {'type': 'api_error', 'message': 'synthetic'}}
        h, _, cd = self.handler([base._supply('A')], body=base._anth_client_body())
        result = self.run_request(h, urlopen=lambda req, timeout: base._FakeResp(payload))
        self.assert_access(result, 1, 200)
        self.assertEqual((result.urlopen.call_count, cd.calls), (1, []))
        self.assertEqual(json.loads(h.wfile.getvalue()), payload)
        attempt = self.events(result, 'attempt', 1)[0]
        self.assertNotEqual(attempt['outcome'], 'ok')

    def test_count_tokens_is_outside_attempt_observation(self):
        body = base._anth_client_body()
        h, ns, cd = self.handler([base._supply('A')], body=body)
        h.path = '/v1/messages/count_tokens'
        result = self.run_request(h, urlopen=lambda req, timeout: base._FakeResp({'input_tokens': 3}))
        self.assert_access(result, 1, 200)
        self.assertEqual((result.urlopen.call_count, cd.calls), (1, []))
        self.assertEqual(json.loads(h.wfile.getvalue()), {'input_tokens': 3})
        self.assertEqual(result.attempt.lines, [])

    def test_logging_exceptions_preserve_business_access_and_usage(self):
        results = []
        for mode in ('normal', 'writer', 'formatter'):
            h, _, cd = self.handler([base._supply('A'), base._supply('B')],
                                    rules=[{'errorcode': [400], 'cooldown_seconds': 60}])
            sent = []
            def upstream(req, timeout):
                sent.append(req.full_url)
                if len(sent) == 1:
                    raise urllib.error.HTTPError(req.full_url, 400, 'bad', {}, io.BytesIO(b'{"error":{"message":"fake"}}'))
                return response_good()
            broken = None if mode == 'normal' else _BrokenLogs(mode)
            result = self.run_request(h, urlopen=upstream, attempt_handler=broken)
            self.assert_access(result, 2, 200)
            results.append((mode, h.wfile.getvalue(), copy.deepcopy(h._acc), list(cd.calls),
                            sent, result.access, result.usage, result.attempt))
        baseline = results[0][1:5]
        for mode, *values in results[1:]:
            with self.subTest(mode=mode):
                self.assertEqual(tuple(values[:4]), baseline)
                normalize_ms = lambda lines: [re.sub(r'\bms=\d+', 'ms=*', line) for line in lines]
                self.assertEqual(normalize_ms(values[4]), normalize_ms(results[0][5]))
                self.assertEqual([x[0] for x in values[5]], [x[0] for x in results[0][6]])
                self.assertGreater(values[6].calls, 0, 'missing attempt logging: failure was not exercised')
        self.events(SimpleNamespace(attempt=results[0][-1]), 'final', 1)


if __name__ == '__main__': unittest.main()
