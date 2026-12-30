"""Offline safety and isolation tests for CatPaw tool references."""
import copy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from core.toolref_guard import (ToolRefConvertStore, buffered_success,
                                convert_toolref_blocks, is_candidate_rejection)


def fixture():
    return {"model": "claude-opus", "max_tokens": 4096,
            "tools": [{"name": "fake_tool", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "fake-id",
                                                     "name": "fake_search", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "fake-id",
                                                  "content": [{"type": "text", "text": "hello"},
                                                              {"type": "tool_reference", "tool_name": "fake_tool", "extra": 1}]}]}]}


class GuardTests(unittest.TestCase):
    def test_bridge_structure_cases(self):
        cases = json.loads((Path(__file__).parent / 'samples/toolref_bridge_cases.json').read_text(encoding='utf-8'))
        self.assertEqual(len({case['id'] for case in cases}), len(cases))
        for case in cases:
            with self.subTest(case=case['id']):
                body = case['request']
                before = copy.deepcopy(body)
                converted, count = convert_toolref_blocks(body)
                self.assertEqual(body, before)
                self.assertEqual(count, case['eligible_count'])
                from core.toolref_guard import diagnose
                result = diagnose(body)
                self.assertEqual((result.count, result.reason), (count, case['expected_py_reason']))
                if count:
                    self.assertIsNot(converted, body)
                    self.assertEqual(converted, case['text_control'])
                    self.assertEqual(convert_toolref_blocks(converted)[1], 0)
                    if case['id'] == 'system_null':
                        raw_block = body['messages'][-1]['content'][0]['content'][1]
                        text_block = converted['messages'][-1]['content'][0]['content'][1]
                        self.assertEqual(json.loads(text_block['text'].split(' ', 1)[1]), raw_block)
                else:
                    self.assertIs(converted, body)

    def test_ctypes_bridge_fixture_cases(self):
        from core.providers.catpaw_ide import UpstreamError, start_request

        lib = os.environ.get('TOOLREF_FAKE_BRIDGE_LIB')
        if not lib:
            self.skipTest('explicit pocfake bridge library not provided')
        credential = {'accessToken': 'synthetic-at', 'refreshToken': 'synthetic-rt',
                      'attestation': 'synthetic-a', 'mis': 'synthetic-user'}
        cases = json.loads((Path(__file__).parent / 'samples/toolref_bridge_cases.json').read_text(encoding='utf-8'))
        for case in cases:
            with self.subTest(case=case['id'], body='original'):
                expected = case['expected_original']
                payload = json.dumps(case['request'], ensure_ascii=False).encode()
                if expected['status'] == 400:
                    with self.assertRaises(UpstreamError) as caught:
                        with start_request(lib, credential, payload) as response:
                            response.read()
                    self.assertEqual(caught.exception.status, 400)
                    error = json.loads(caught.exception.body)['error']
                    self.assertEqual((error['type'], error['message']),
                                     (expected['error_type'], expected['message']))
                else:
                    with start_request(lib, credential, payload) as response:
                        self.assertEqual(response.status, expected['status'])
                        response.read()
            if case['eligible_count']:
                with self.subTest(case=case['id'], body='converted'):
                    converted, count = convert_toolref_blocks(case['request'])
                    self.assertEqual(count, case['eligible_count'])
                    payload = json.dumps(converted, ensure_ascii=False).encode()
                    with start_request(lib, credential, payload) as response:
                        self.assertEqual(response.status, 200)
                        result = json.loads(response.read())
                        self.assertEqual(result['type'], 'message')
                        if case['id'] == 'excluded_duplicates':
                            self.assertEqual(result['stop_reason'], 'tool_use')
                            self.assertEqual(result['content'], [{
                                'type': 'tool_use', 'id': 'pocfake-toolref-call',
                                'name': 'fake_tool', 'input': {},
                            }])
                        else:
                            self.assertEqual(result['stop_reason'], 'end_turn')
                            self.assertEqual(result['content'], [
                                {'type': 'text', 'text': 'Hello CatPaw'}])

    def test_review_surrogate_names_do_not_raise_or_convert(self):
        # A valid JSON escaped surrogate must not break the no-reference path.
        body = fixture()
        body['tools'][0]['name'] = json.loads('"\\ud800"')
        body['messages'][1]['content'][0]['content'].pop()
        converted, count = convert_toolref_blocks(body)
        self.assertIs(converted, body)
        self.assertEqual(count, 0)
        body = fixture()
        body['tools'].append({'name': json.loads('"\\ud800"'), 'input_schema': {}})
        converted, count = convert_toolref_blocks(body)
        self.assertIs(converted, body)
        self.assertEqual(count, 0)

    def test_review_surrogate_no_reference_preserves_learned_supply_failover(self):
        from core.providers import catpaw_ide
        from tests import test_body_error as base
        from tests.test_toolref_server_flow import ToolRefFlowTests, ide, response_good

        body = fixture()
        body['tools'][0]['name'] = json.loads('"\\ud800"')
        body['messages'][1]['content'][0]['content'].pop()
        before = copy.deepcopy(body)
        ide_supply, fallback_supply = ide(), base._supply('fallback')
        ide_supply.pop('target_model')
        fallback_supply.pop('target_model')
        harness = ToolRefFlowTests()
        handler, server, cooldown = harness.handler([ide_supply, fallback_supply], body=body)
        server.toolref_store.learn('ide1')
        original_wire = json.dumps(body).encode()
        ide_requests, legacy_requests, conversions = [], [], []
        def start(_lib, _cred, data):
            ide_requests.append(data)
            raise catpaw_ide.UpstreamError(400, json.dumps({
                'type': 'error', 'error': {'type': 'invalid_request_error',
                                           'message': '当前账号目录中没有该模型，请刷新模型列表'}}))
        def legacy(req, timeout):
            legacy_requests.append(req.data)
            return response_good()
        def convert(value):
            result = convert_toolref_blocks(value)
            conversions.append(result[1])
            return result
        with patch.object(catpaw_ide, 'resolve_paths', return_value=('fake', 'fake')), \
             patch.object(catpaw_ide, 'read_credential', return_value={}), \
             patch.object(catpaw_ide, 'start_request', side_effect=start), \
             patch.object(catpaw_ide, 'sniff_body_error', return_value=True), \
             patch('core.server.urllib.request.urlopen', side_effect=legacy), \
             patch('core.server.convert_toolref_blocks', side_effect=convert):
            handler._forward('POST')
        self.assertEqual(ide_requests, [original_wire])
        self.assertEqual(legacy_requests, [original_wire])
        self.assertIn(b'\x5cud800', original_wire)
        self.assertEqual(body, before)
        self.assertEqual((handler._acc['status'], handler._acc['supply'], handler._acc['attempts']),
                         (200, 'fallback', 2))
        self.assertEqual([(sid, seconds) for sid, seconds, _ in cooldown.calls], [('ide1', 60)])
        self.assertEqual(conversions, [0])
        self.assertFalse(handler._acc.get('toolref_retry', 0))
        self.assertFalse(handler._acc.get('toolref_learn', 0))
        self.assertTrue(server.toolref_store.snapshot('ide1'))

    def test_review_normalized_message_view_keeps_original_coordinates(self):
        cases = json.loads((Path(__file__).parent / 'samples/toolref_bridge_cases.json').read_text(encoding='utf-8'))
        selected = {case['id']: case for case in cases}
        for ident, want in (('invalid_role_deferred_only', 1),
                            ('invalid_role_empty_with_deferred', 1),
                            ('invalid_role_empty_without_deferred', 0)):
            with self.subTest(case=ident):
                body = selected[ident]['request']
                self.assertEqual(convert_toolref_blocks(body)[1], want)
        from core.toolref_guard import diagnose
        bad = copy.deepcopy(selected['invalid_role_deferred_only']['request'])
        bad['messages'][2]['content'][0]['tool_use_id'] = 'wrong-id'
        result = diagnose(bad)
        self.assertEqual((result.msg, result.blk, result.block_type), (2, 0, 'tool_result'))

    def test_review_excluded_literal_cannot_borrow_selected_alias(self):
        cases = json.loads((Path(__file__).parent / 'samples/toolref_bridge_cases.json').read_text(encoding='utf-8'))
        body = next(case['request'] for case in cases if case['id'] == 'excluded_canonical_literal')
        converted, count = convert_toolref_blocks(body)
        self.assertIs(converted, body)
        self.assertEqual(count, 0)

    def test_review_diagnostic_enums_do_not_echo_unknown_type(self):
        from core.toolref_guard import diagnose
        sentinel = 'synthetic-secret\nnot-a-block-type'
        body = fixture()
        body['messages'][1]['content'][0]['content'].append({'type': sentinel})
        result = diagnose(body)
        self.assertEqual((result.count, result.reason, result.msg, result.blk, result.block_type),
                         (0, 'unknown_block', 1, 0, 'unknown'))
        self.assertNotIn(sentinel, repr(result))
        body = fixture()
        body['messages'][0]['content'].append({'type': sentinel})
        result = diagnose(body)
        self.assertEqual((result.count, result.reason, result.msg, result.blk, result.block_type),
                         (0, 'unknown_block', 0, 1, 'unknown'))
        self.assertNotIn(sentinel, repr(result))
        reasons = {'system_non_text', 'role_invalid', 'tool_shape',
                   'name_duplicate_registered', 'choice_excluded', 'addition_def_invalid',
                   'missing_definition', 'pairing_mismatch', 'pending_unclosed',
                   'format_unsupported', 'unknown_block'}
        block_types = {'text', 'thinking', 'image', 'document', 'tool_use', 'tool_result',
                       'tool_reference', 'tool_addition', 'tool_removal', 'tool_choice',
                       'system', 'unknown'}
        cases = json.loads((Path(__file__).parent / 'samples/toolref_bridge_cases.json').read_text(encoding='utf-8'))
        for case in cases:
            result = diagnose(case['request'])
            self.assertIn(result.reason, reasons | {None}, case['id'])
            self.assertIn(result.block_type, block_types | {None}, case['id'])

    def test_review_diagnostic_nonstring_type_is_unknown(self):
        from core.toolref_guard import diagnose

        for value in (17, {}, None):
            for nested in (False, True):
                with self.subTest(value=value, nested=nested):
                    body = fixture()
                    if nested:
                        body['messages'][1]['content'][0]['content'].append({'type': value})
                        position = (1, 0)
                    else:
                        body['messages'][0]['content'].append({'type': value})
                        position = (0, 1)
                    result = diagnose(body)
                    self.assertEqual((result.count, result.reason, result.msg, result.blk, result.block_type),
                                     (0, 'unknown_block', *position, 'unknown'))
        for nested in (False, True):
            body = fixture()
            if nested:
                body['messages'][1]['content'][0]['content'].append({})
            else:
                body['messages'][0]['content'].append({})
            self.assertIsNone(diagnose(body).block_type)

    def test_bridge_diagnostic_positions_and_pairing(self):
        from core.toolref_guard import diagnose
        body = fixture()
        body['messages'].insert(0, {'role': 'system', 'content': None})
        body['messages'][2]['content'][0]['tool_use_id'] = 'wrong-id'
        result = diagnose(body)
        self.assertEqual((result.count, result.reason, result.msg, result.blk, result.block_type),
                         (0, 'pairing_mismatch', 2, 0, 'tool_result'))
        body = fixture()
        body['messages'][0]['content'].append(copy.deepcopy(body['messages'][0]['content'][0]))
        body['messages'][1]['content'][0]['content'].append({'type': 'unknown'})
        result = diagnose(body)
        self.assertEqual((result.count, result.reason, result.msg, result.blk, result.block_type),
                         (0, 'pairing_mismatch', 0, 1, 'tool_use'))

    def test_deferred_blocks_are_removed_before_system_validation(self):
        body = fixture()
        body['messages'].insert(0, {'role': 'system', 'content': [
            {'type': 'tool_removal', 'tool_name': 'fake_tool'},
            {'type': 'text', 'text': 'synthetic rule'},
        ]})
        self.assertEqual(convert_toolref_blocks(body)[1], 1)

    def test_registered_aliases_and_conflicts_fail_closed(self):
        body = fixture()
        body['messages'][1]['content'][0]['content'][1]['tool_name'] = 'mcp_tool_catboss_fake_tool'
        self.assertEqual(convert_toolref_blocks(body)[1], 1)
        body['tools'].append({'name': 'mcp_tool_catboss_fake_tool', 'input_schema': {}})
        self.assertEqual(convert_toolref_blocks(body)[1], 0)
        # Reverse insertion exposes the Go overwrite shape; stay conservative.
        body['tools'].reverse()
        self.assertEqual(convert_toolref_blocks(body)[1], 0)

    def test_copy_conversion_preserves_fields_and_is_idempotent(self):
        body = fixture(); before = copy.deepcopy(body)
        converted, count = convert_toolref_blocks(body)
        self.assertEqual(count, 1); self.assertEqual(body, before)
        item = converted["messages"][1]["content"][0]["content"][1]
        self.assertEqual(item["type"], "text")
        self.assertEqual(json.loads(item["text"].split(" ", 1)[1]),
                         before["messages"][1]["content"][0]["content"][1])
        self.assertEqual(convert_toolref_blocks(converted)[1], 0)

    def test_no_definition_or_other_unknown_rejects_entire_conversion(self):
        for mutation in (lambda b: b.update(tools=[]),
                         lambda b: b['tools'].append(b['tools'][0].copy()),
                         lambda b: b['messages'][1]['content'][0]['content'].append({'type': 'unknown'}),
                         lambda b: b['messages'][1]['content'].append({'type': 'unknown'}),
                         lambda b: b['messages'][1]['content'][0]['content'][1].pop('tool_name')):
            body = fixture(); mutation(body)
            result, count = convert_toolref_blocks(body)
            self.assertIs(result, body); self.assertEqual(count, 0)

    def test_only_user_tool_result_inner_reference_changes(self):
        body = fixture(); body['messages'][1]['content'].insert(0, {'type': 'tool_reference', 'tool_name': 'fake_tool'})
        body['messages'].append({'role': 'assistant', 'content': [{'type':'tool_reference','tool_name':'fake_tool'}]})
        body['messages'].append({'role': 'assistant', 'content': [{'type':'tool_use', 'id':'second-id', 'name':'fake_search', 'input': {}}]})
        body['messages'].append({'role': 'user', 'content': [{'type':'tool_result', 'tool_use_id':'second-id', 'content':'fake'}]})
        result, count = convert_toolref_blocks(body)
        self.assertEqual(count, 1)
        self.assertEqual(result['messages'][1]['content'][0], body['messages'][1]['content'][0])
        self.assertEqual(result['messages'][-2:], body['messages'][-2:])

    def test_tool_choice_and_deferred_definition_must_reach_registry(self):
        body = fixture()
        for choice in ({'type':'none'}, {'type':'tool', 'name':'different'}):
            body['tool_choice'] = choice
            self.assertEqual(convert_toolref_blocks(body)[1], 0)
        body['tool_choice'] = {'type':'tool', 'name':'fake_tool'}
        self.assertEqual(convert_toolref_blocks(body)[1], 1)
        body['tools'] = []
        body['messages'][0]['content'].insert(0, {'type':'tool_addition', 'tool': {
            'type':'tool_definition', 'definition': {'name':'fake_tool', 'input_schema':{}}}})
        self.assertEqual(convert_toolref_blocks(body)[1], 1)
        body.pop('tools')
        self.assertEqual(convert_toolref_blocks(body)[1], 1)
        body['tools'] = [{'name':'fake_tool'}]  # invalid top-level wins over addition
        self.assertEqual(convert_toolref_blocks(body)[1], 0)

    def test_malformed_buffered_tool_use_does_not_learn(self):
        body = {'type':'message', 'role':'assistant', 'stop_reason':'tool_use', 'content': []}
        self.assertFalse(buffered_success(json.dumps(body).encode()))
        body['content'] = [{'type':'tool_use', 'id':'x', 'name':'fake', 'input':{}}]
        self.assertTrue(buffered_success(json.dumps(body).encode()))
        body['content'].append(body['content'][0].copy())
        self.assertFalse(buffered_success(json.dumps(body).encode()))
        body.update(stop_reason='end_turn', content=[{'type':'text'}])
        self.assertFalse(buffered_success(json.dumps(body).encode()))
        body.update(stop_reason='end_turn', content=[{'type':'tool_use','id':'x','name':'fake','input':{}}])
        self.assertFalse(buffered_success(json.dumps(body).encode()))
        self.assertFalse(buffered_success(b'{"type":"message","type":"message","role":"assistant","content":[{"type":"text","text":"x"}],"stop_reason":"end_turn"}'))

    def test_error_classification_requires_exact_json_message(self):
        good = json.dumps({'type':'error','error':{'type':'invalid_request_error','message':'不支持的消息内容类型'}}, ensure_ascii=False).encode()
        self.assertTrue(is_candidate_rejection(good))
        for bad in (b'', b'{}', b'{', good.replace(b'invalid_request_error', b'other'),
                    json.dumps({'error': {'type':'invalid_request_error','message':'不支持的消息内容类型 extra'}},ensure_ascii=False).encode()):
            self.assertFalse(is_candidate_rejection(bad))

    def test_buffered_success_requires_structural_and_terminal_success(self):
        body = {'type':'message','role':'assistant','content':[{'type':'text','text':'ok'}],'stop_reason':'end_turn'}
        self.assertTrue(buffered_success(json.dumps(body).encode()))
        for patcher in ({'stop_reason':'max_tokens'}, {'stop_reason':None}, {'stop_reason':'refusal'},
                        {'type':'error'}, {'role':'user'}, {'error':{}}, {'content':None}):
            self.assertFalse(buffered_success(json.dumps(dict(body, **patcher)).encode()))

    def test_parallel_learning_retains_first_live_timestamp(self):
        import threading
        store = ToolRefConvertStore()
        workers = [threading.Thread(target=store.learn, args=('a',)) for _ in range(24)]
        with patch('core.toolref_guard.time.monotonic', return_value=42):
            for worker in workers: worker.start()
            for worker in workers: worker.join()
        self.assertEqual(store._cache, {'a': 42})
        with patch('core.toolref_guard.time.monotonic', return_value=43):
            self.assertTrue(store.snapshot('a'))
        self.assertFalse(ToolRefConvertStore().snapshot('a'))

    def test_store_expires_and_concurrent_learns_do_not_extend(self):
        store=ToolRefConvertStore()
        with patch('core.toolref_guard.time.monotonic', return_value=10): store.learn('a')
        with patch('core.toolref_guard.time.monotonic', return_value=20): store.learn('a')
        with patch('core.toolref_guard.time.monotonic', return_value=10+store._TTL):
            self.assertFalse(store.snapshot('a')); self.assertFalse(store.snapshot('b'))
            store.learn('a'); self.assertTrue(store.snapshot('a'))
