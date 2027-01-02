"""Claudian 会话标题只读解析（vault/.claudian/sessions/conv-*.meta.json）。

$route 回执与 status 共用：把 session UUID 翻译成 Claudian 会话标题，展示形态
`标题 · uuid8`。

与 session_identity.py 的分工（2026-10-27 方案）：
- 注册表目录是个位数小文件 → session_identity 整文件 json.load；本目录可能含大文件，
  每文件最多只读 8 KiB；完整文件解析 JSON，大文件按实际容器作用域读取可见前缀
- 两者同为只读、按次扫描不缓存、容错跳坏、未命中由调用方回退
- 路径按包位置推导（parents[3] = vault 根），不加 config 字段：model_proxy
  物理在 vault 内是既成部署事实，脱离 vault / LAN 远端 session 的失效形态
  与 config 缺字段完全一致（静默回退 uuid8），config 只增加配置面

超限文件只解析前缀中完整行，字段归属按 JSON 对象/数组结构判定，不猜测未读尾部。
真实目录格式漂移冒烟仅在有权的相应环境中运行。
"""

import json
import os
import stat
from pathlib import Path

# 会话元数据默认位置。函数体内按调用时取值，测试可 patch 本属性注入临时目录。
DEFAULT_CLAUDIAN_SESSIONS_DIR = Path(__file__).resolve().parents[3] / ".claudian" / "sessions"

# 只读头部大小：实测最活跃会话（85 MB）的 title/sessionId 均在头部 600 B 内。
_HEAD_BYTES = 8192

# 足够容纳常规毫秒时间及安全比较，不受 Python 可配置的 int 位数限制影响。
_MAX_UPDATED_DIGITS = 128


def _reject_constant(value):
    raise ValueError("non-standard JSON constant")


def _complete_entry(chunk):
    """完整小文件严格解析，不从损坏 JSON 回退到头部匹配。"""
    try:
        data = json.loads(chunk.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(data, dict):
            return None
        title = data.get("title")
        updated = data.get("updatedAt", -1)
        sid = data.get("sessionId")
        if sid is None:
            provider = data.get("providerState")
            sid = provider.get("providerSessionId") if isinstance(provider, dict) else None
        if (not isinstance(title, str) or not title or not isinstance(sid, str) or not sid
                or type(updated) is not int or (updated != -1 and updated < 0)
                or ("updatedAt" in data and updated == -1)
                or len(str(updated)) > _MAX_UPDATED_DIGITS):
            return None
        return sid, title, updated
    except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
        return None


def _prefix_entry(head):
    """读取有限前缀的实际容器结构，仅保留展示所需的直属字段。"""
    decoder = json.JSONDecoder(parse_constant=_reject_constant)
    missing = object()
    invalid_value = object()
    root = {"title": missing, "sessionId": missing, "updatedAt": missing}
    provider = missing
    provider_count = 0
    provider_invalid = False
    root_seen = set()
    provider_seen = set()
    stack = []
    pos = 0
    size = len(head)

    class Invalid(Exception):
        pass

    def add_value(parent, key, value, complete=True):
        nonlocal provider, provider_invalid
        if parent == "root" and key in root:
            if key in root_seen:
                raise Invalid()
            root_seen.add(key)
            root[key] = value if complete else missing
        elif parent == "provider" and key == "providerSessionId":
            if key in provider_seen:
                provider_invalid = True
            provider_seen.add(key)
            provider = value if complete else missing

    def decode_string(start):
        try:
            return decoder.raw_decode(head, start)
        except (ValueError, RecursionError):
            raise Invalid() from None

    try:
        while True:
            while pos < size and head[pos] in " \t\r\n":
                pos += 1
            if pos >= size:
                if stack and stack[-1][1] in ("colon", "value") and stack[-1][0] == "object":
                    raise Invalid()
                break
            ch = head[pos]
            if not stack:
                if ch != "{":
                    raise Invalid()
                stack.append(["object", "key", "root", None, False])
                pos += 1
                continue
            frame = stack[-1]
            kind, state, scope, key, after_comma = frame
            if kind == "object" and state == "key":
                if ch == "}":
                    if after_comma:
                        raise Invalid()
                    stack.pop()
                    pos += 1
                    if not stack:
                        if head[pos:].strip(" \t\r\n"):
                            raise Invalid()
                        break
                    continue
                if ch != '"':
                    raise Invalid()
                key, pos = decode_string(pos)
                if scope == "root" and key == "providerState":
                    provider_count += 1
                frame[3] = key
                frame[1] = "colon"
                continue
            if kind == "object" and state == "colon":
                if ch != ":":
                    raise Invalid()
                frame[1] = "value"
                pos += 1
                continue
            if state == "after":
                closing = "}" if kind == "object" else "]"
                if ch == ",":
                    frame[1] = "key" if kind == "object" else "value"
                    frame[4] = True
                    pos += 1
                    continue
                if ch == closing:
                    stack.pop()
                    pos += 1
                    if not stack:
                        if head[pos:].strip(" \t\r\n"):
                            raise Invalid()
                        break
                    continue
                raise Invalid()
            if kind == "array" and state == "value" and ch == "]":
                if after_comma:
                    raise Invalid()
                stack.pop()
                pos += 1
                continue
            if ch in "{[":
                child_scope = "provider" if scope == "root" and key == "providerState" and ch == "{" else None
                if scope == "root" and key == "providerState":
                    add_value(scope, key, "object" if child_scope else "invalid")
                else:
                    add_value(scope, key, invalid_value)
                frame[1] = "after"
                stack.append(["object" if ch == "{" else "array",
                              "key" if ch == "{" else "value", child_scope, None, False])
                pos += 1
                continue
            if ch == '"':
                value, pos = decode_string(pos)
            else:
                try:
                    value, end = decoder.raw_decode(head, pos)
                except (ValueError, RecursionError):
                    raise Invalid() from None
                pos = end
            if scope == "root" and key == "providerState":
                add_value(scope, key, "invalid")
            else:
                add_value(scope, key, value)
            frame[1] = "after"
    except Invalid:
        return None
    title = root["title"]
    sid = root["sessionId"]
    updated = root["updatedAt"]
    if sid is missing or sid is None:
        if provider_count != 1 or provider_invalid:
            return None
        sid = provider
    if updated is missing:
        updated = -1
    if (not isinstance(title, str) or not title or not isinstance(sid, str) or not sid
            or type(updated) is not int or ("updatedAt" in root_seen and updated < 0)
            or len(str(updated)) > _MAX_UPDATED_DIGITS):
        return None
    return sid, title, updated


def _iter_title_entries(sessions_dir=None):
    """每文件读取不超过 8KiB；异常或读中变化时只跳过当前文件。"""
    d = Path(sessions_dir) if sessions_dir is not None else DEFAULT_CLAUDIAN_SESSIONS_DIR
    try:
        files = sorted(d.glob("*.meta.json"))
    except OSError:
        return
    for p in files:
        try:
            with open(p, "rb", buffering=0) as f:
                before = os.fstat(f.fileno())
                if not stat.S_ISREG(before.st_mode):
                    continue
                chunk = f.read(_HEAD_BYTES)
                after = os.fstat(f.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                continue
            if len(chunk) != min(before.st_size, _HEAD_BYTES):
                continue
            if before.st_size <= _HEAD_BYTES:
                entry = _complete_entry(chunk)
                if entry is not None:
                    yield entry
                continue
            cut = chunk.rfind(b"\n")
            if cut < 0:
                continue
            head = chunk[:cut + 1].decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        entry = _prefix_entry(head)
        if entry is not None:
            yield entry


def load_session_titles(sessions_dir=None) -> dict[str, str]:
    """扫描会话元数据目录一次，返回 {sessionUuid: title}。

    同 UUID 多 conv（fork/演进）→ updatedAt 最新者胜（无 updatedAt 视为最旧；
    相等时取文件名序靠前者，任取其一语义等价）。
    """
    best: dict[str, tuple[int, str]] = {}
    for session_uuid, title, updated in _iter_title_entries(sessions_dir):
        prev = best.get(session_uuid)
        if prev is None or updated > prev[0]:
            best[session_uuid] = (updated, title)
    return {k: v[1] for k, v in best.items()}


def lookup_session_title(session_id, sessions_dir=None) -> str | None:
    """单次扫描并返回 session 对应的会话标题；未命中/非法输入 → None。

    session_key 恒为完整 UUID，只做精确匹配（不做前缀匹配：宁缺勿错）。
    """
    if not isinstance(session_id, str) or not session_id:
        return None
    return load_session_titles(sessions_dir).get(session_id)
