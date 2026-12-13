"""Offline attempt/learn checks using fake providers and fake credentials."""
import copy
import io
import json
import unittest
from unittest.mock import patch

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


class ToolRefFlowTests(unittest.TestCase):
    def handler(self, supplies=None, body=None, cooldown_rules=None):
        supplies = supplies or [ide()]
        ns, cd = base._make_server(supplies, [s['id'] for s in supplies],
                                   cooldown_rules=cooldown_rules or [{"errorcode":[400], "cooldown_seconds":60}])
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


if __name__ == '__main__': unittest.main()
