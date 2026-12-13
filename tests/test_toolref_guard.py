"""Offline safety and isolation tests for CatPaw tool references."""
import copy
import json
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
        body['messages'].append({'role': 'user', 'content': [{'type':'tool_result','content':'fake'}]})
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
