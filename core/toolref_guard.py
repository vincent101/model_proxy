"""Conservative CatPaw IDE tool-reference compatibility; no network access."""
from __future__ import annotations

import copy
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


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _analysis(body):
    """Return eligible count, rejecting ambiguous or other unsupported blocks.

    Match bridge's media whitelist. We do not add tool definitions or attempt
    to transform any other message type; missing definitions fail closed.
    """
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return 0
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        return 0
    # A tool_choice that excludes a definition also excludes it from the IDE
    # registry; text alone cannot make such a tool available.
    choice = body.get("tool_choice")
    if choice is not None and not isinstance(choice, dict):
        return 0
    choice = choice or {}
    choice_type = choice.get("type")
    if choice_type == "none":
        return 0
    definitions = {}
    seen_names = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name, schema = tool.get("name"), tool.get("input_schema")
        if isinstance(name, str) and name:
            if name in seen_names:
                return 0
            seen_names.add(name)
            if isinstance(schema, dict):
                definitions[name] = 1
    # normalizeDeferredTools can append definitions carried in tool_addition.
    # Count those, without modifying the original body, to avoid guessing that
    # an ambiguous name is executable.
    for message in body["messages"]:
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for block in message["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_addition":
                continue
            tool = block.get("tool")
            definition = tool.get("definition") if isinstance(tool, dict) and tool.get("type") == "tool_definition" else None
            name = definition.get("name") if isinstance(definition, dict) else None
            if isinstance(name, str) and name and name not in seen_names:
                seen_names.add(name)
                if isinstance(definition.get("input_schema"), dict):
                    definitions[name] = 1
    count = 0
    for message in body["messages"]:
        if not isinstance(message, dict):
            return 0
        role, content = message.get("role"), message.get("content")
        if role not in ("user", "assistant"):
            return 0
        if isinstance(content, str) or content is None:
            continue
        if not isinstance(content, list):
            return 0
        for block in content:
            if not isinstance(block, dict):
                return 0
            kind = block.get("type")
            # Existing Go normalization handles these at the message level.
            if kind in ("tool_addition", "tool_removal", "tool_reference"):
                continue
            if kind == "tool_use":
                if role != "assistant":
                    return 0
                continue
            if kind == "tool_result":
                if role != "user":
                    return 0
                nested = block.get("content")
                if isinstance(nested, str) or nested is None:
                    continue
                if not isinstance(nested, list):
                    return 0
                for item in nested:
                    if not isinstance(item, dict):
                        return 0
                    typ = item.get("type")
                    if typ == "tool_reference":
                        name = item.get("tool_name")
                        if (not isinstance(name, str) or definitions.get(name) != 1
                                or (choice_type == "tool" and choice.get("name") != name)):
                            return 0
                        count += 1
                    elif typ not in ("text", "thinking", "image", "document"):
                        return 0
            elif kind not in ("text", "thinking", "image", "document"):
                return 0
    return count


def convert_toolref_blocks(body):
    """Return isolated transformed payload and count, or original and zero."""
    count = _analysis(body)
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
