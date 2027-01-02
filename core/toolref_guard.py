"""Conservative CatPaw IDE tool-reference compatibility; no network access."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import json
import threading
import time


class ToolRefConvertStore:
    """Per-supply, process-local preference; ordinary requests do not extend TTL."""
    _TTL = 48 * 3600

    def __init__(self):
        self._cache = {}
        self._lock = threading.Lock()

    def snapshot(self, supply_id: str) -> bool:
        with self._lock:
            entry = self._cache.get(supply_id)
            return entry is not None and time.monotonic() - entry < self._TTL

    def learn(self, supply_id: str) -> None:
        with self._lock:
            # Concurrent successful probes do not extend a live preference.
            now = time.monotonic()
            previous = self._cache.get(supply_id)
            if previous is None or now - previous >= self._TTL:
                self._cache[supply_id] = now


def is_candidate_rejection(body: bytes) -> bool:
    """Exact observed generic bridge error, not proof of its cause."""
    try:
        payload = json.loads(body)
        error = payload.get("error") if isinstance(payload, dict) else None
        return (isinstance(error, dict)
                and error.get("type") == "invalid_request_error"
                and error.get("message") == "不支持的消息内容类型")
    except (TypeError, ValueError, UnicodeError):
        return False


_BRIDGE_400_REASONS = {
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


def bridge_400_safe_message(status: int, body: bytes) -> str:
    """Return only an exact, structured, allowlisted bridge message."""
    if status != 400 or not isinstance(body, bytes):
        return ''
    try:
        payload = json.loads(body, object_pairs_hook=_unique_object)
        error = payload.get('error') if isinstance(payload, dict) else None
        if not isinstance(error, dict) or error.get('type') != 'invalid_request_error':
            return ''
        message = error.get('message')
        return message if isinstance(message, str) and message in _BRIDGE_400_REASONS else ''
    except (TypeError, ValueError, UnicodeError):
        return ''


def bridge_400_reason_for_safe_message(message: str) -> str:
    """Map a previously checked bridge message to its diagnostic code."""
    return _BRIDGE_400_REASONS.get(message, 'unknown')


def classify_bridge_400(status: int, body: bytes) -> str:
    """Classify only an exact, structured local bridge rejection."""
    return bridge_400_reason_for_safe_message(bridge_400_safe_message(status, body))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


@dataclass(frozen=True)
class GateResult:
    count: int
    reason: str | None = None
    msg: int | None = None
    blk: int | None = None
    block_type: str | None = None


def _alias(name):
    clean = ''.join(c if c.isascii() and (c.isalnum() or c in '_-') else '_'
                    for c in name)
    if clean != name or len(clean) > 47:
        digest = hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]
        clean = clean[:30] + '_' + digest
    return 'mcp_tool_catboss_' + clean


def _system_valid(value):
    return (value is None or isinstance(value, str)
            or isinstance(value, list) and all(
                isinstance(item, dict) and item.get('type') == 'text'
                and isinstance(item.get('text'), str) for item in value))


def _analysis(body):
    """Conservative structural eligibility of the hypothetical converted body."""
    def reject(reason, msg=None, blk=None, block_type=None):
        reason = {
            'message_shape': 'unknown_block',
            'message_role': 'role_invalid',
            'duplicate_tool': 'name_duplicate_registered',
            'alias_conflict': 'unknown_block',
            'tool_use_invalid': 'pairing_mismatch',
            'unmatched_result': 'pairing_mismatch',
        }.get(reason, reason)
        allowed_types = ('text', 'thinking', 'image', 'document', 'tool_use',
                         'tool_result', 'tool_reference', 'tool_addition',
                         'tool_removal', 'tool_choice', 'system', 'unknown')
        if block_type is not None and block_type not in allowed_types:
            block_type = 'unknown'
        return GateResult(0, reason, msg, blk, block_type)

    if not isinstance(body, dict) or not isinstance(body.get('messages'), list):
        return reject('message_shape')
    # Go normalizes deferred definitions once before system and IDE checks.
    raw_tools = body.get('tools')
    tools = [(tool, False, None, None) for tool in raw_tools] if isinstance(raw_tools, list) else []
    occupied = {tool['name'] for tool, _, _, _ in tools
                if isinstance(tool, dict) and isinstance(tool.get('name'), str) and tool['name']}
    deferred = ('tool_addition', 'tool_removal', 'tool_reference')
    for mi, message in enumerate(body['messages']):
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for bi, block in enumerate(content):
            if not isinstance(block, dict) or block.get('type') != 'tool_addition':
                continue
            tool = block.get('tool')
            definition = tool.get('definition') if isinstance(tool, dict) and tool.get('type') == 'tool_definition' else None
            name = definition.get('name') if isinstance(definition, dict) else None
            if isinstance(name, str) and name and name not in occupied:
                occupied.add(name)
                tools.append((definition, True, mi, bi))

    changed = any(isinstance(message, dict) and isinstance(message.get('content'), list)
                  and any(isinstance(block, dict) and block.get('type') in deferred
                          for block in message['content']) for message in body['messages'])
    messages = []
    for mi, message in enumerate(body['messages']):
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list) and changed:
            content = [(bi, block) for bi, block in enumerate(content)
                       if not (isinstance(block, dict) and block.get('type') in deferred)]
            if not content:
                continue
        elif isinstance(content, list):
            content = list(enumerate(content))
        messages.append((mi, message, content))

    if not _system_valid(body.get('system')):
        return reject('system_non_text')
    for mi, message, content in messages:
        if not isinstance(message, dict) or message.get('role') != 'system':
            continue
        value = [block for _, block in content] if isinstance(content, list) else content
        if not _system_valid(value):
            return reject('system_non_text', mi)

    config = body.get('output_config')
    fmt = config.get('format') if isinstance(config, dict) else None
    if isinstance(fmt, dict) and fmt and fmt.get('type') != 'text':
        return reject('format_unsupported')

    choice = body.get('tool_choice')
    choice = choice if isinstance(choice, dict) else {}
    kind = choice.get('type')
    names = {}
    excluded = set()
    for tool, added, mi, bi in tools:
        name = tool.get('name') if isinstance(tool, dict) else None
        if not isinstance(name, str) or not name or not isinstance(tool.get('input_schema'), dict):
            return reject('addition_def_invalid' if added else 'tool_shape', mi, bi,
                          'tool_addition' if added else None)
        if kind == 'none' or kind == 'tool' and choice.get('name') != name:
            excluded.add(name)
            continue
        try:
            canonical = _alias(name)
            legacy = 'mcp_tool_magpie_' + hashlib.sha256(name.encode('utf-8')).hexdigest()[:24]
        except UnicodeEncodeError:
            # JSON may contain an isolated surrogate; Go's alias is ambiguous.
            return reject('unknown_block')
        if canonical in names:
            return reject('duplicate_tool')
        names[canonical] = name
        for spelling in (name, legacy):
            if spelling in names and names[spelling] != name:
                return reject('alias_conflict')
            names[spelling] = name
    # Detect canonical insertion overwrites too, even where Go accepts them.
    for tool, _, _, _ in tools:
        name = tool['name']
        if kind != 'none' and (kind != 'tool' or choice.get('name') == name):
            if any(names.get(s) != name for s in (
                    _alias(name), name,
                    'mcp_tool_magpie_' + hashlib.sha256(name.encode('utf-8')).hexdigest()[:24])):
                return reject('alias_conflict')
    if kind == 'none':
        return reject('choice_excluded')

    count = 0
    seen_calls, pending = set(), set()
    allowed_media = ('text', 'thinking', 'image', 'document')
    for mi, message, content in messages:
        if not isinstance(message, dict):
            return reject('message_shape', mi)
        role = message.get('role')
        if role == 'system':
            continue
        if role not in ('user', 'assistant'):
            return reject('message_role', mi)
        if isinstance(content, str) or content is None:
            continue
        if not isinstance(content, list):
            return reject('message_shape', mi)
        for bi, block in content:
            if not isinstance(block, dict):
                return reject('unknown_block', mi, bi)
            typ = block.get('type')
            if typ in deferred:
                continue
            if typ == 'tool_use':
                ident, name, args = block.get('id'), block.get('name'), block.get('input')
                if (role != 'assistant' or not isinstance(ident, str) or not ident
                        or ident in seen_calls or not isinstance(name, str) or not name
                        or not isinstance(args, dict)):
                    return reject('tool_use_invalid', mi, bi, typ)
                seen_calls.add(ident)
                pending.add(ident)
            elif typ == 'tool_result':
                ident = block.get('tool_use_id')
                if role != 'user' or not isinstance(ident, str) or ident not in pending:
                    return reject('unmatched_result', mi, bi, typ)
                pending.remove(ident)
                nested = block.get('content')
                if isinstance(nested, str) or nested is None:
                    continue
                if not isinstance(nested, list):
                    return reject('message_shape', mi, bi, typ)
                for item in nested:
                    if not isinstance(item, dict):
                        return reject('unknown_block', mi, bi, typ)
                    inner_type = item.get('type')
                    if inner_type == 'tool_reference':
                        name = item.get('tool_name')
                        if not isinstance(name, str) or not name or name not in names or name in excluded:
                            return reject('choice_excluded' if isinstance(name, str) and name in excluded
                                          else 'missing_definition', mi, bi, inner_type)
                        count += 1
                    elif inner_type not in allowed_media:
                        return reject('unknown_block', mi, bi, ('unknown' if inner_type is None else inner_type) if 'type' in item else None)
            elif typ not in allowed_media:
                return reject('unknown_block', mi, bi, ('unknown' if typ is None else typ) if 'type' in block else None)
    if pending:
        return reject('pending_unclosed')
    return GateResult(count)


def diagnose(body):
    return _analysis(body)


def convert_toolref_blocks(body):
    """Return isolated transformed payload and count, or original and zero."""
    count = _analysis(body).count
    if not count:
        return body, 0
    converted = copy.deepcopy(body)
    for message in converted["messages"]:
        if message.get("role") != "user" or not isinstance(message.get("content"), list):
            continue
        for block in message["content"]:
            if block.get("type") != "tool_result" or not isinstance(block.get("content"), list):
                continue
            for idx, item in enumerate(block["content"]):
                if item.get("type") == "tool_reference":
                    block["content"][idx] = {
                        "type": "text",
                        "text": "[tool_reference] " + json.dumps(item, ensure_ascii=False),
                    }
    return converted, count


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


def buffered_success(body: bytes) -> bool:
    """Only an explicit, structurally complete Anthropic success can teach."""
    try:
        data = json.loads(body, object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
        if not (isinstance(data, dict) and "error" not in data
                and data.get("type") == "message" and data.get("role") == "assistant"
                and isinstance(data.get("content"), list) and bool(data["content"])
                and data.get("stop_reason") in ("end_turn", "stop_sequence", "tool_use")):
            return False
        blocks = data["content"]
        ids = set()
        for block in blocks:
            if not isinstance(block, dict):
                return False
            kind = block.get("type")
            if kind == "text":
                if not isinstance(block.get("text"), str):
                    return False
            elif kind == "thinking":
                if not isinstance(block.get("thinking"), str):
                    return False
            elif kind == "redacted_thinking":
                if not isinstance(block.get("data"), str):
                    return False
            elif kind == "tool_use":
                ident, name = block.get("id"), block.get("name")
                if (not isinstance(ident, str) or not ident or ident in ids
                        or not isinstance(name, str) or not name
                        or not isinstance(block.get("input"), dict)):
                    return False
                ids.add(ident)
            else:
                return False
        if data["stop_reason"] == "tool_use":
            return bool(ids)
        return not ids
    except (ValueError, TypeError, UnicodeError):
        return False
