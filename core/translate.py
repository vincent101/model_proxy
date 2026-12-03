"""model_proxy 多协议结构转换器。

职责边界：本文件只负责协议之间**结构字段**（messages/tools/tool_result/system/
content blocks/流式事件）的转换；reasoning 强度的解析与钳位由 `core.reasoning.*`
完成，本文件各 `*_request` 函数只接收调用方（server.py）已经算好的
`reasoning_fields` 片段，原地 merge 进目标 body，不自行判断/计算强度。

涵盖三组协议组合：

  §1 Anthropic ⇄ OpenAI Chat
      Anthropic /v1/messages 请求 → OpenAI Chat Completions；
      OpenAI Chat 响应（含流式）→ Anthropic。
        请求转换   anthropic_to_openai_request(body, reasoning_fields=None) -> (openai_body, ctx)
        非流式响应 openai_to_anthropic_response(resp, ctx=None) -> anthropic_dict
        流式       class OpenAIToAnthropicStreamAdapter: feed(chunk)->list, finalize()->list

  §2 Responses ⇄ Anthropic（客户端讲 Responses，后端为 Anthropic）
      OpenAI Responses 请求 → Anthropic /v1/messages；
      Anthropic 响应（含流式）→ Responses。
        请求转换   responses_to_anthropic_request(body, max_tokens_default=4096, reasoning_fields=None) -> anthropic_body
        非流式响应 anthropic_to_responses_response(resp, model, ...) -> responses_dict
        流式       class AnthropicToResponsesStreamAdapter: feed(type, data)->list, finalize()->list

  §3 Anthropic ⇄ Responses（客户端讲 Anthropic，后端为 Responses）
      Anthropic /v1/messages 请求 → OpenAI Responses；
      Responses 响应（含流式）→ Anthropic。
        请求转换   anthropic_to_responses_request(body, reasoning_fields=None) -> (responses_body, ctx)
        非流式响应 responses_to_anthropic_response(resp, ctx=None) -> anthropic_dict
        流式       class ResponsesToAnthropicStreamAdapter: feed(event)->list, finalize()->list

严格照 docs/designs/model_proxy_translate_spec.md 的规格实现，字段映射不得自创。
纯标准库（json / hashlib / secrets / time），无网络 IO，可脱离 HTTP 单测。

历史脚注：本文件由原 model_proxy_translate.py（§1/§2 正向）与
model_proxy_translate_reverse.py（§2 反向）合并而来，§3 为后续新增协议组合。

§2/§3 涉及 Anthropic SSE 解析的 3 处实测修正：
  修正1 wire format：Anthropic SSE 是 `event:xxx\\ndata:{json}`（冒号后无空格）。
      本转换器 feed(event_type, data) 接收的是已解析好的 (type, dict)，SSE 拆行由主文件负责；
      本文件的输出侧 responses_sse_bytes 产出 Responses 侧 `data: {json}\\n\\n`。
  修正2 thinking 块必现：每次响应首块永远是 thinking(index 0)，text/tool_use 从 index 1 起。
      本状态机将 thinking/redacted_thinking 块映射为 Responses reasoning item
      （cur_item_kind="reasoning"），占用一个 output_index，故 output_index 与
      Anthropic index 解耦但顺序一致（thinking 在前则 reasoning 占 index 0）。
  修正3 usage 落点：message_start.message.usage 和 message_delta.usage 均可能带计数。
      R2A 流先取 start 中的有效 input/output，delta 中的有效字段覆盖已有值，不做累加。
"""

import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)                       # 正向/反向侧日志


# ---------------------------------------------------------------------------
# OPT-07：translate 降级/缺 usage 限流 helper
# key=事件 kind，60s 窗口，首条全量 + 窗口末 suppressed=N 汇总一条。
# 进程退出丢 suppressed 计数（可接受，方案已认可）。
# budget_retry warn 不挂此限流器（保持 WARNING + 完整阶梯轨迹）。
# ---------------------------------------------------------------------------

class _RateLimitedLogger:
    """按 key 限流的日志辅助器。

    每个 key 独立 60s 窗口：
    - 窗口首条：全量输出（原 msg）
    - 窗口内后续：计数吞掉，不输出
    - 窗口过期后首次调用：先输出旧窗口 suppressed=N 汇总条，再输出新窗口首条全量

    线程安全：translate 调用均在请求线程内（ThreadingHTTPServer），各 key 的
    dict 操作用 dict.setdefault + 赋值，Python GIL 下原子性足够（最坏丢一条计数，
    不影响正确性）。
    """

    _WINDOW = 60.0  # 秒

    def __init__(self):
        self._state: dict[str, tuple[float, int]] = {}  # key -> (window_start, suppressed)

    def warning(self, key: str, log_obj, msg: str, *args) -> None:
        """限流 WARNING 调用。

        Args:
            key: 事件 kind（用于去重，同 key 在窗口内只出首条）
            log_obj: logger
            msg: 原始日志消息（含 %s 占位符）
            *args: msg 的格式化参数
        """
        now = time.time()
        entry = self._state.get(key)
        if entry is None:
            # 首次：全量输出，开窗口
            log_obj.warning(msg, *args)
            self._state[key] = (now, 0)
            return
        window_start, suppressed = entry
        if now - window_start >= self._WINDOW:
            # 窗口过期：先出旧窗口汇总，再开新窗口
            if suppressed > 0:
                log_obj.warning("%s suppressed=%d (window=%.0fs)",
                                key, suppressed, self._WINDOW)
            log_obj.warning(msg, *args)
            self._state[key] = (now, 0)
        else:
            # 窗口内：计数吞掉
            self._state[key] = (window_start, suppressed + 1)


_rl = _RateLimitedLogger()

# OpenAI 工具名上限（正向规格 §1.5.1）
OPENAI_MAX_TOOL_NAME_LENGTH = 64


class TerminalStatus(str, Enum):
    OPEN = "open"
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    REFUSED = "refused"
    PAUSED = "paused"
    FAILED = "failed"


@dataclass(frozen=True)
class TerminalState:
    status: TerminalStatus
    reason: str


@dataclass(frozen=True)
class SSEEvent:
    raw: bytes
    event_type: str | None
    data: Any
    is_comment: bool = False
    is_done: bool = False


class SSEFramer:
    """增量 SSE framing；保留原始字节并严格解析业务事件。"""

    def __init__(self, *, allow_event_only: bool = False):
        self._allow_event_only = allow_event_only
        self._buffer = bytearray()
        self._scan_pos = 0
        self._line_start = 0
        self._after_cr = False
        self.saw_business_event = False

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, chunk: bytes, *, max_events: int | None = None) -> list[SSEEvent]:
        self._buffer.extend(chunk)
        events = []
        while (self._scan_pos < len(self._buffer)
               and (max_events is None or len(events) < max_events)):
            pos = self._scan_pos
            byte = self._buffer[pos]
            if self._after_cr:
                self._after_cr = False
                if byte == 10:
                    # CR 已终止该行；跨 chunk 后到的 LF 只配对，不再终止一行。
                    self._scan_pos += 1
                    self._line_start = self._scan_pos
                    continue
            if byte not in (10, 13):
                self._scan_pos += 1
                continue
            blank_line = pos == self._line_start
            self._scan_pos += 1
            self._line_start = self._scan_pos
            self._after_cr = byte == 13
            if not blank_line:
                continue
            # 空行的 CR 本身即可发布帧，不等待下一 chunk 来判定 CRLF。
            block = bytes(self._buffer[:pos])
            if (self._after_cr and self._scan_pos < len(self._buffer)
                    and self._buffer[self._scan_pos] == 10):
                # LF 已在 buffer 时仍保留在当前 raw；尚未到达时绝不等它。
                self._scan_pos += 1
                self._after_cr = False
            framed = bytes(self._buffer[:self._scan_pos])
            del self._buffer[:self._scan_pos]
            self._scan_pos = self._line_start = 0
            event = self._parse(block, framed, allow_event_only=self._allow_event_only)
            if event is not None:
                if not event.is_comment:
                    self.saw_business_event = True
                events.append(event)
        return events

    def finish(self) -> list[SSEEvent]:
        events = self.feed(b"")
        if not self._buffer or not bytes(self._buffer).strip():
            self._buffer.clear()
            self._scan_pos = self._line_start = 0
            self._after_cr = False
            return self._finish_events(events)
        block = bytes(self._buffer)
        self._buffer.clear()
        self._scan_pos = self._line_start = 0
        self._after_cr = False
        # 完整末尾事件可无空行；只有 event/data 字段才视为完整。
        if not any(line.lstrip().startswith((b"event:", b"data:"))
                   for line in block.splitlines()):
            if all(not line.strip() or line.lstrip().startswith((b":", b"id:", b"retry:"))
                   for line in block.splitlines()):
                return self._finish_events(events + [SSEEvent(block, None, None, is_comment=True)])
            raise TranslationError("malformed trailing SSE frame", reason="malformed_stream")
        event = self._parse(block, block, allow_event_only=self._allow_event_only)
        if event is not None:
            if not event.is_comment:
                self.saw_business_event = True
            events.append(event)
        return self._finish_events(events)

    def _finish_events(self, events: list[SSEEvent]) -> list[SSEEvent]:
        # Individual event-only frames are ignored. At normal EOF an entirely
        # non-business stream must not make a conversion adapter report success.
        if self._allow_event_only and not self.saw_business_event:
            raise TranslationError("empty SSE stream", reason="empty_stream")
        return events

    @staticmethod
    def _parse(block: bytes, raw: bytes, *, allow_event_only: bool = False) -> SSEEvent | None:
        event_type = None
        data_lines = []
        has_field = False
        only_comments = True
        for line in block.splitlines():
            line = line.rstrip(b"\r")
            if not line:
                continue
            if line.startswith(b":"):
                continue
            only_comments = False
            if line.startswith(b"event:"):
                has_field = True
                value = line[6:]
                if value.startswith(b" "):
                    value = value[1:]
                try:
                    event_type = value.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise TranslationError("malformed SSE UTF-8", reason="malformed_stream") from exc
            elif line == b"data" and allow_event_only:
                # A bare data field is present but empty; it is not event-only.
                has_field = True
                data_lines.append(b"")
            elif line.startswith(b"data:"):
                has_field = True
                value = line[5:]
                if value.startswith(b" "):
                    value = value[1:]
                data_lines.append(value)
        if only_comments or not has_field:
            return SSEEvent(raw, None, None, is_comment=True)
        if not data_lines:
            if allow_event_only and event_type is not None:
                return None
            raise TranslationError("SSE event has no data", reason="malformed_stream")
        payload = b"\n".join(data_lines)
        if payload == b"[DONE]":
            return SSEEvent(raw, event_type, None, is_done=True)
        try:
            data = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, ValueError) as exc:
            raise TranslationError("malformed SSE JSON", reason="malformed_stream") from exc
        data_type = data.get("type") if isinstance(data, dict) else None
        if event_type and data_type and event_type != data_type:
            raise TranslationError("SSE event/data type conflict", reason="malformed_stream")
        resolved = event_type or data_type
        # Chat Completions 的 data JSON 没有 type；由消费方按协议校验。
        return SSEEvent(raw, resolved, data)


@dataclass(frozen=True)
class ObservationResult:
    kind: str
    terminal_state: TerminalState | None
    reason: str
    first_event_ms: int | None


class PassthroughStreamObserver:
    """只读旁路观察器；任何解析异常均止于内部，不影响字节转发。"""

    def __init__(self, source: str, acc: dict | None = None):
        self._framer = SSEFramer()
        self._tracker = PassthroughTerminalTracker(source, acc)
        self._started = time.monotonic()
        self._first_event_ms: int | None = None
        self._error: Exception | None = None

    def feed(self, chunk: bytes) -> None:
        if self._error is not None:
            return
        try:
            for event in self._framer.feed(chunk):
                if not event.is_comment and self._first_event_ms is None:
                    self._first_event_ms = int((time.monotonic() - self._started) * 1000)
                self._tracker.feed(event)
        except Exception as exc:
            self._error = exc

    def finish(self) -> ObservationResult:
        if self._error is None:
            try:
                for event in self._framer.finish():
                    if not event.is_comment and self._first_event_ms is None:
                        self._first_event_ms = int((time.monotonic() - self._started) * 1000)
                    self._tracker.feed(event)
                terminal = self._tracker.finalize()
                return ObservationResult("terminal", terminal, terminal.reason,
                                         self._first_event_ms)
            except Exception as exc:
                if isinstance(exc, TranslationError) and exc.reason in {
                        "empty_stream", "unexpected_eof"}:
                    kind = ("no_business_event" if exc.reason == "empty_stream"
                            else "missing_terminal")
                    return ObservationResult(kind, None, exc.reason, self._first_event_ms)
                self._error = exc
        return ObservationResult("observer_error", None, "observer_error", self._first_event_ms)

    def body_text_state(self) -> tuple[str, int, bool]:
        """正文错误识别输入（透传 tracker 的旁路累计状态）。"""
        return self._tracker.body_text_state()


# 流式旁路 text 累计上限（防长流内存）：超出后只计数不存文本；任何合理配置的
# max_text_len（缺省 200）远小于该上限，长度条件判定不受影响。
_BODY_TEXT_ACCUM_CAP = 10000


class PassthroughTerminalTracker:
    """PASSTHROUGH 协议终态与 usage 旁路跟踪器。"""

    def __init__(self, source: str, acc: dict | None = None):
        self.source = source
        self.acc = acc if acc is not None else {}
        self.terminal = TerminalState(TerminalStatus.OPEN, "")
        self.confirmed = False
        self.saw_business_event = False
        self._anthropic_candidate: TerminalState | None = None
        # 正文错误识别旁路累计（设计 2026-10-10 §2.4）：text 全文 + tool/thinking
        # 结构标记。与 stream_content 标记并列，只记不说。
        self._body_text_parts: list[str] = []
        self._body_stored_len = 0
        self._body_text_len = 0
        self._body_saw_tool_or_thinking = False

    def feed(self, event: SSEEvent) -> None:
        if event.is_comment:
            return
        self.saw_business_event = True
        if event.is_done:
            if self.source != "chat":
                # mcli 等网关会在语义完整的非 chat 流（如 anthropic message_stop）之后
                # 追加 OpenAI 风格冗余 [DONE] 尾巴：终态已确认则忽略；
                # 未确认（真 malformed，[DONE] 早于终态事件）仍报错。
                if not self.confirmed:
                    raise TranslationError("unexpected [DONE]", reason="malformed_stream")
                return
            if self._anthropic_candidate is None:
                raise TranslationError("[DONE] before finish_reason", reason="missing_stop_reason")
            self.terminal = self._anthropic_candidate
            self.confirmed = True
            return
        data = event.data if isinstance(event.data, dict) else {}
        typ = event.event_type or ""
        if self.source in ("anthropic", "responses") and not typ:
            raise TranslationError("SSE event type missing", reason="malformed_stream")
        if self.source == "anthropic":
            if typ == "message_start":
                usage = ((data.get("message") or {}).get("usage") or {})
                self._usage(usage)
            elif typ == "message_delta":
                self._usage(data.get("usage") or {})
                reason = (data.get("delta") or {}).get("stop_reason")
                if reason is not None:
                    self._anthropic_candidate = map_anthropic_terminal(reason)
                    self.acc["stop_reason"] = reason
            elif typ == "message_stop":
                if self._anthropic_candidate is None:
                    raise TranslationError("message_stop before stop_reason", reason="missing_stop_reason")
                self.terminal = self._anthropic_candidate
                self.confirmed = True
            elif typ == "error":
                self.terminal = TerminalState(TerminalStatus.FAILED, "upstream_error")
                self.confirmed = True
            elif typ == "content_block_start":
                _cb_type = (data.get("content_block") or {}).get("type")
                if _cb_type in ("text", "tool_use"):
                    self.acc["stream_content"] = 1
                if _cb_type in ("tool_use", "thinking"):
                    self._body_saw_tool_or_thinking = True
            elif typ == "content_block_delta":
                _delta = data.get("delta") or {}
                if _delta.get("type") == "text_delta":
                    _t = _delta.get("text")
                    if isinstance(_t, str):
                        self._body_text_len += len(_t)
                        if self._body_stored_len < _BODY_TEXT_ACCUM_CAP:
                            _take = _t[:_BODY_TEXT_ACCUM_CAP - self._body_stored_len]
                            self._body_text_parts.append(_take)
                            self._body_stored_len += len(_take)
            # 未知非终态事件原样容忍。
        elif self.source == "responses":
            if typ in ("response.completed", "response.incomplete"):
                response = data.get("response") or {}
                status = response.get("status") or typ.split(".", 1)[1]
                details = response.get("incomplete_details") or {}
                self.terminal = map_responses_terminal(status, details.get("reason"))
                self.confirmed = True
                self._usage(response.get("usage") or {})
                self.acc["stop_reason"] = status
            elif typ in ("response.failed", "response.error", "error"):
                self.terminal = TerminalState(TerminalStatus.FAILED, "upstream_error")
                self.confirmed = True
            elif typ == "response.output_item.added":
                if (data.get("item") or {}).get("type") in ("message", "function_call"):
                    self.acc["stream_content"] = 1
        else:
            raise TranslationError(f"unsupported stream source: {self.source}", reason="malformed_stream")

    def _usage(self, usage: dict) -> None:
        if self.source == "anthropic":
            # Anthropic 的 input_tokens 不含缓存部分，须合并 cache_creation/cache_read
            # 才是真实输入量（见 _anthropic_input_total）。
            total_in = _anthropic_input_total(usage)
            if total_in is not None:
                self.acc["usage_in"] = total_in
        elif usage.get("input_tokens") is not None:
            # responses：input_tokens 已是总量（cached_tokens 是它的子集），
            # 再加缓存会重复计数。
            self.acc["usage_in"] = usage.get("input_tokens") or 0
        if usage.get("output_tokens") is not None:
            self.acc["usage_out"] = usage.get("output_tokens") or 0
        details = usage.get("output_tokens_details") or {}
        if details.get("reasoning_tokens") is not None:
            self.acc["usage_reasoning"] = details.get("reasoning_tokens") or 0

    def body_text_state(self) -> tuple[str, int, bool]:
        """正文错误识别输入：(累计 text 全文, 全文总长, 是否出现过 tool/thinking 块)。

        全文总长在超出 _BODY_TEXT_ACCUM_CAP 后仍继续计数（长度条件判定用全长）；
        累计文本本身截断在 cap 内。
        """
        return ("".join(self._body_text_parts), self._body_text_len,
                self._body_saw_tool_or_thinking)

    def finalize(self) -> TerminalState:
        if self.confirmed:
            return self.terminal
        reason = "unexpected_eof" if self.saw_business_event else "empty_stream"
        raise TranslationError(f"stream ended without terminal: {reason}", reason=reason)


class TranslationError(Exception):
    """协议转换失败；携带 HTTP 与 failover 决策所需的稳定分类。"""

    def __init__(self, message: str, *, phase: str = "response", path: str = "",
                 source_type: str = "", reason: str = "upstream_error",
                 error_type: str = "", error_code: Any = None,
                 http_status: int = 502, retry_class: str = "none"):
        super().__init__(message)
        self.phase = phase
        self.path = path
        self.source_type = source_type
        self.reason = reason
        self.error_type = error_type
        self.error_code = error_code
        self.http_status = http_status
        self.retry_class = retry_class


_ANTHROPIC_TERMINALS = {
    "end_turn": TerminalState(TerminalStatus.COMPLETED, "end_turn"),
    "stop_sequence": TerminalState(TerminalStatus.COMPLETED, "end_turn"),
    "tool_use": TerminalState(TerminalStatus.COMPLETED, "tool_use"),
    "max_tokens": TerminalState(TerminalStatus.INCOMPLETE, "max_tokens"),
    "refusal": TerminalState(TerminalStatus.REFUSED, "refusal"),
    "pause_turn": TerminalState(TerminalStatus.PAUSED, "pause_turn"),
    "model_context_window_exceeded": TerminalState(
        TerminalStatus.FAILED, "model_context_window_exceeded"),
}
_RESPONSES_TERMINALS = {
    "completed": TerminalState(TerminalStatus.COMPLETED, "end_turn"),
    "failed": TerminalState(TerminalStatus.FAILED, "upstream_error"),
    "cancelled": TerminalState(TerminalStatus.FAILED, "upstream_error"),
}
_FINISH_REASON_MAP = {
    "stop": TerminalState(TerminalStatus.COMPLETED, "end_turn"),
    "length": TerminalState(TerminalStatus.INCOMPLETE, "max_tokens"),
    "tool_calls": TerminalState(TerminalStatus.COMPLETED, "tool_use"),
    "content_filter": TerminalState(TerminalStatus.REFUSED, "refusal"),
}


def map_anthropic_terminal(stop_reason) -> TerminalState:
    state = _ANTHROPIC_TERMINALS.get(stop_reason)
    if state is None:
        raise TranslationError(
            f"unknown Anthropic stop_reason: {stop_reason!r}", path="stop_reason",
            source_type="anthropic", reason=f"unknown:{stop_reason}")
    return state


def map_responses_terminal(status, incomplete_reason=None) -> TerminalState:
    if status == "incomplete":
        if incomplete_reason == "max_output_tokens":
            return TerminalState(TerminalStatus.INCOMPLETE, "max_tokens")
        return TerminalState(TerminalStatus.FAILED, f"unknown:{incomplete_reason}")
    state = _RESPONSES_TERMINALS.get(status)
    if state is None:
        raise TranslationError(
            f"unknown Responses status: {status!r}", path="status",
            source_type="responses", reason=f"unknown:{status}")
    return state


def map_chat_terminal(finish_reason) -> TerminalState:
    state = _FINISH_REASON_MAP.get(finish_reason)
    if state is None:
        raise TranslationError(
            f"unknown Chat finish_reason: {finish_reason!r}", path="choices[0].finish_reason",
            source_type="chat", reason=f"unknown:{finish_reason}")
    return state


def classify_upstream_error(error: dict | None) -> TranslationError:
    err = error if isinstance(error, dict) else {}
    error_type = str(err.get("type") or "")
    code = err.get("code")
    message = str(err.get("message") or "upstream request failed")
    key = f"{error_type} {code or ''}".lower()
    if any(x in key for x in ("invalid", "validation", "bad_request")):
        status, retry = 400, "none"
    elif any(x in key for x in ("auth", "unauthorized")):
        status, retry = 401, "configured"
    elif any(x in key for x in ("permission", "forbidden")):
        status, retry = 403, "configured"
    elif any(x in key for x in ("rate", "quota")):
        status, retry = 429, "configured"
    elif any(x in key for x in ("overload", "unavailable")):
        status, retry = 503, "configured"
    elif any(x in key for x in ("internal", "server_error")):
        status, retry = 502, "configured"
    elif any(x in key for x in ("capability", "unsupported")):
        status, retry = 422, "capability_mismatch"
    else:
        status, retry = 502, "none"
    return TranslationError(message, source_type="upstream", error_type=error_type,
                            error_code=code, http_status=status, retry_class=retry)

# reasoning_content 空回答兜底：content 空但 reasoning_content 非空时，把思考内容填进
# text block，避免客户端收到空 content 数组。可整体关闭（改此常量）。
_ENABLE_REASONING_FALLBACK = True
_REASONING_FALLBACK_PREFIX = "[模型仅返回思考过程，未生成正式回答]\n\n"


# ############################################################################
# §0 公共辅助：id 生成 / SSE 序列化 / 通用映射
# ############################################################################

# ------------------------------------------------------------------
# id 生成（正向规格 §6.3）
# ------------------------------------------------------------------

def gen_msg_id() -> str:
    """message id：msg_ 前缀 + 唯一（正向侧，12 字节 hex）。"""
    return "msg_" + secrets.token_hex(12)


def gen_toolu_id() -> str:
    """tool_use id 兜底：toolu_ 前缀 + 唯一（正向侧）。"""
    return "toolu_" + secrets.token_hex(12)


# ------------------------------------------------------------------
# id 生成（反向规格 §6.3）
# ------------------------------------------------------------------

def gen_response_id() -> str:
    return "resp_" + secrets.token_hex(16)      # 32 位 hex


def gen_message_id() -> str:
    return "msg_" + secrets.token_hex(16)       # message item id


def gen_item_id() -> str:
    # fc_ 前缀：Responses 上游对 function_call item.id 有前缀校验（2026-11-06
    # 实测 terra 拒绝 item_ 前缀 "Expected an ID that begins with 'fc'"）。
    # r2a 产出的 item.id 会随 codex 历史回放到其他 Responses 上游，必须用
    # 跨上游兼容的标准前缀。
    return "fc_" + secrets.token_hex(16)      # function_call item id


def gen_call_id() -> str:
    return "call_" + secrets.token_hex(12)      # call_id 兜底


def gen_conversation_id() -> str:
    return "conv_" + secrets.token_hex(16)


def gen_reasoning_id() -> str:
    return "rs_" + secrets.token_hex(16)      # reasoning item id


# ------------------------------------------------------------------
# SSE 序列化
# ------------------------------------------------------------------

def anthropic_sse_bytes(event: dict) -> bytes:
    """把一个 Anthropic 事件 dict 序列化为 SSE wire bytes（正向规格 §3.3）。

    格式：
        event: <type>\n
        data: <紧凑JSON>\n
        \n
    event 行的值与 data JSON 里的 type 一致；JSON 用紧凑无空格。
    """
    etype = event.get("type", "")
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"event: {etype}\ndata: {data}\n\n".encode("utf-8")


def responses_sse_bytes(data: dict) -> bytes:
    """把一个 Responses 事件 dict 序列化为 SSE 字节（反向规格 §3.3）。

    格式：`data: <紧凑JSON>\\n\\n`（无 event: 行、无 [DONE] 哨兵，中文不转义）。
    data 需已含 "type" 键与已填好的 "sequence_number"。
    """
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return ("data: " + payload + "\n\n").encode("utf-8")


# ############################################################################
# §1 Anthropic ⇄ OpenAI Chat（正向）
# ############################################################################

# ============================================================
# 辅助：工具名截断（正向规格 §1.5.1）
# ============================================================

def truncate_tool_name(name: str) -> str:
    """OpenAI 工具名上限 64，超长则 name[:55] + '_' + sha256前8位。"""
    if len(name) <= OPENAI_MAX_TOOL_NAME_LENGTH:
        return name
    h = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    return f"{name[:55]}_{h}"  # 55 + 1 + 8 = 64


# ============================================================
# 辅助：命名空间工具摊平（Codex multi_agent_v1 等）
# ============================================================

# Responses 协议允许 `{"type": "namespace", "name": "multi_agent_v1", "tools": [...]}`
# 把一组 function 工具打包。Anthropic 没有命名空间概念，只能摊平成扁平工具名；
# 回程必须还原成 `name=<子工具> + namespace=<分组>`，否则 Codex 侧 dispatch 会
# 报 `unsupported call`（2026-11-26 实测）。
NAMESPACE_TOOL_SEP = "__"

# 命名空间工具（Codex 的 multi_agent_v1.*）参数填写约定，追加到摊平后的工具描述尾部。
# 背景（2026-11-26 实测）：上游模型会给可选参数补空值占位，例如
#   {"agent_type":"runner","fork_context":false,"items":[],"message":"...","model":"","reasoning_effort":""}
# Codex 侧校验 `Provide either message or items, but not both` 直接拒绝；模型拿不到明确
# 原因就重试，实测单次派单重试 28~68 次、烧数十万 token。
# 机理解同 11-06 的 strict 事故（schema 可选字段被填满），但 r2a 出站是 Anthropic 协议，
# 没有 `strict` 字段可设（对照 Responses 出口的 supply 级 strict 策略），只能在工具描述上约束。
NAMESPACE_TOOL_PARAM_HINT = (
    "参数填写约定：只填本工具实际需要的字段。"
    "`message` 与 `items` 二选一，绝不能同时出现（空数组也算出现）。"
    "不要给用不到的可选参数补空值，例如 `items: []`、`model: \"\"`、`reasoning_effort: \"\"`。"
)


def wants_namespace_param_hint(schema) -> bool:
    """该工具 schema 是否存在 `message`/`items` 互斥对，决定是否追加提示。

    只给真有这对参数的工具加（实测 `multi_agent_v1` 里只有 `spawn_agent`/`send_input`
    具备）；给 `close_agent` 这类只有 `target` 的工具加提示反而可能诱导模型补空值，
    正好制造本提示要消除的那类校验拒绝。
    """
    if not isinstance(schema, dict):
        return False
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False
    return "message" in props and "items" in props


def with_namespace_param_hint(description, schema=None) -> str:
    """给摊平后的命名空间工具描述追加参数填写约定（幂等）。

    schema 给出时按 `wants_namespace_param_hint` 判定适用范围；不给则无条件追加
    （仅供直接调用/测试）。
    """
    text = description if isinstance(description, str) else ""
    desc = text.rstrip()
    if schema is not None and not wants_namespace_param_hint(schema):
        return desc
    if not desc:
        return NAMESPACE_TOOL_PARAM_HINT
    if NAMESPACE_TOOL_PARAM_HINT in desc:
        return desc
    return f"{desc}\n\n{NAMESPACE_TOOL_PARAM_HINT}"


def namespace_tool_alias(namespace: str, name: str) -> str:
    """命名空间 + 工具名 → Anthropic 合法扁平名（确定性，请求/历史/响应三处共用）。"""
    return truncate_tool_name(f"{namespace}{NAMESPACE_TOOL_SEP}{name}")


def build_namespace_maps(responses_tools):
    """扫一遍 Responses tools，产出命名空间双向映射。

    返回 ``(alias_by_pair, pair_by_alias)``：
      - ``alias_by_pair[(namespace, name)] = alias``
      - ``pair_by_alias[alias] = (namespace, name)``

    扁平工具名与别名的冲突按确定性规则消解（重名时退化为「子工具名 + 哈希」），
    保证同一份 tools 列表在请求、历史回放、响应三处算出同一结果。
    """
    reserved = set()
    for tool in responses_tools or []:
        if isinstance(tool, dict) and tool.get("type") == "function" and tool.get("name"):
            reserved.add(truncate_tool_name(tool["name"]))

    alias_by_pair = {}
    pair_by_alias = {}
    for tool in responses_tools or []:
        if not isinstance(tool, dict) or tool.get("type") != "namespace":
            continue
        ns = tool.get("name") or ""
        if not ns:
            continue
        for sub in tool.get("tools") or []:
            if not isinstance(sub, dict) or sub.get("type") != "function":
                continue
            sub_name = sub.get("name") or ""
            if not sub_name:
                continue
            alias = namespace_tool_alias(ns, sub_name)
            if alias in reserved or alias in pair_by_alias:
                digest = hashlib.sha256(f"{ns}/{sub_name}".encode("utf-8")).hexdigest()[:8]
                alias = truncate_tool_name(f"{sub_name}_{digest}")
                while alias in reserved or alias in pair_by_alias:   # 极端兜底
                    alias = truncate_tool_name(f"{alias}_{digest}")
            alias_by_pair[(ns, sub_name)] = alias
            pair_by_alias[alias] = (ns, sub_name)
    return alias_by_pair, pair_by_alias


def _flatten_one_tool(tool: dict):
    """单个 Responses 工具 → Anthropic tool dict；不支持的类型返回 None。"""
    if tool.get("type") == "function":
        return {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "input_schema": tool.get("parameters") or {"type": "object", "properties": {}},
        }
    if tool.get("type") == "namespace":
        return None   # 由调用方展开
    return None


def _flatten_namespaced_tools(responses_tools, alias_by_pair) -> list:
    """把 namespace 分组摊平成扁平 Anthropic 工具；其余托管工具跳过。"""
    out = []
    for tool in responses_tools or []:
        if not isinstance(tool, dict):
            continue
        ttype = tool.get("type")
        if ttype == "function":
            out.append(_flatten_one_tool(tool))
            continue
        if ttype != "namespace":
            continue                                  # 托管工具（web_search 等）跳过
        ns = tool.get("name") or ""
        for sub in tool.get("tools") or []:
            if not isinstance(sub, dict) or sub.get("type") != "function":
                continue
            alias = alias_by_pair.get((ns, sub.get("name") or ""))
            if not alias:
                continue
            schema = sub.get("parameters") or {"type": "object", "properties": {}}
            out.append({
                "name": alias,
                "description": with_namespace_param_hint(sub.get("description", ""), schema),
                "input_schema": schema,
            })
    return out


# ============================================================
# reasoning 强度处理已迁移到 core.reasoning.*（ladder/capability/codecs/registry）。
# 本模块的 *_request 函数不再自己算强度/选语法，改为接收调用方（server.py）已算好的
# reasoning_fields dict，只负责 merge 进 body（详见各 *_request 函数签名变更）。
# ============================================================


# ============================================================
# 辅助：finish_reason 映射（正向规格 §2.2）
# ============================================================

def map_finish_reason(finish) -> str:
    """Chat finish_reason → Anthropic stop_reason；null/未知值显式失败。"""
    return map_chat_terminal(finish).reason


# ============================================================
# 辅助：预算截断判定（④b 反应式预算重试的检测谓词，架构审查 R1）
# ============================================================

def is_budget_truncated(target_protocol: str, raw_resp) -> bool:
    """在**原始上游响应**上判定「达到输出预算上限且正文缺失」（④b 重试触发条件）。

    target_protocol：响应所在协议（anthropic / chat / responses，即上游 supply 侧协议）。
    raw_resp：原始响应体（bytes/str/dict 均可）；无法解析一律返回 False（判不出就不重试，
    由调用方按正常路径处理/报错）。

    判定条件（三协议本质相同：思考与正文共享同一输出预算，预算耗尽即硬截断；
    「正文缺失」= 无 text 且无 tool_use/function_call，只有 thinking 或全空）：
      - anthropic：stop_reason=="max_tokens" 且 content 无 text/tool_use block；
      - chat：choices[0].finish_reason=="length"（与本模块 _FINISH_REASON_MAP 的
        "length"→"max_tokens" 映射同源）且 message.content 为空且无 tool_calls；
      - responses：status=="incomplete" 且 incomplete_details.reason==
        "max_output_tokens" 且 output 无文本项且无 function_call。

    必须在原始响应上判、不能在转换后的 anthropic 响应上判：chat 的空回答兜底
    （_ENABLE_REASONING_FALLBACK）会把 reasoning_content 填成 text block，转换后再判
    「无 text」恒为假，检测会被兜底掩盖。纯函数，无副作用；重试编排留在 server.py。
    """
    if isinstance(raw_resp, (bytes, bytearray, str)):
        try:
            raw_resp = json.loads(raw_resp)
        except (ValueError, TypeError):
            return False
    if not isinstance(raw_resp, dict):
        return False

    if target_protocol == "anthropic":
        if raw_resp.get("stop_reason") != "max_tokens":
            return False
        for block in raw_resp.get("content") or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "tool_use":
                return False
            if bt == "text" and (block.get("text") or "").strip():
                return False
        return True

    if target_protocol == "chat":
        choices = raw_resp.get("choices") or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        if choice.get("finish_reason") != "length":
            return False
        message = choice.get("message") or {}
        if (message.get("content") or "").strip():
            return False
        if message.get("tool_calls"):
            return False
        return True

    if target_protocol == "responses":
        if raw_resp.get("status") != "incomplete":
            return False
        if (raw_resp.get("incomplete_details") or {}).get("reason") != "max_output_tokens":
            return False
        for item in raw_resp.get("output") or []:
            if not isinstance(item, dict):
                continue
            it = item.get("type")
            if it == "function_call":
                return False
            if it == "message":
                for part in item.get("content") or []:
                    if (isinstance(part, dict)
                            and part.get("type") in ("output_text", "text")
                            and (part.get("text") or "").strip()):
                        return False
        return True

    return False


# ============================================================
# 辅助：图片转 data url（正向规格 §1.3.1）
# ============================================================

def anthropic_image_to_data_url(source: dict):
    """Anthropic image source → OpenAI image_url 的 url 字符串；无法转换返回 None。"""
    if not isinstance(source, dict):
        return None
    stype = source.get("type")
    if stype == "base64":
        media_type = source.get("media_type", "image/jpeg")
        return f'data:{media_type};base64,{source.get("data", "")}'
    if stype == "url":
        return source.get("url", "")
    return None


# ============================================================
# 辅助：tools 转换（正向规格 §1.5）
# ============================================================

def _translate_tools(anthropic_tools):
    """返回 (openai_tools, tool_name_mapping)。"""
    openai_tools = []
    tool_name_mapping = {}  # truncated → original
    for idx, tool in enumerate(anthropic_tools or []):
        original = tool.get("name") or f"litellm_unnamed_tool_{idx}"
        truncated = truncate_tool_name(original)
        if truncated != original:
            tool_name_mapping[truncated] = original
        func = {
            "name": truncated,
            "description": tool.get("description", ""),
            "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
        }
        # strict 语义保真（2026-11-06）：显式声明按原值保留；未声明不在此处
        # 填默认（a2r/chat 出口的缺省策略不同，见各自摊平点）。
        if "strict" in tool:
            func["strict"] = bool(tool["strict"])
        openai_tools.append({"type": "function", "function": func})
    return openai_tools, tool_name_mapping


# ============================================================
# 辅助：tool_choice 三态转换（正向规格 §1.6）
# ============================================================

def _translate_tool_choice(tc):
    """Anthropic tool_choice → OpenAI tool_choice。未知形态保守设 'auto'。"""
    if not isinstance(tc, dict):
        return "auto"
    t = tc.get("type")
    if t == "auto":
        return "auto"
    if t == "any":
        return "required"
    if t == "none":
        return "none"
    if t == "tool":
        return {
            "type": "function",
            "function": {"name": truncate_tool_name(tc.get("name", ""))},
        }
    return "auto"  # 其他：保守降级


# ============================================================
# 辅助：tool_result block → role:tool 消息（正向规格 §1.3.3）
# ============================================================

def _tool_result_to_openai(block: dict) -> dict:
    """一个 tool_result → 恰好一条 role:tool 消息（一个 tool_call_id）。"""
    tool_call_id = block.get("tool_use_id", "")
    inner = block.get("content")
    if isinstance(inner, str):
        content = inner
    elif isinstance(inner, list):
        text_blocks = [b for b in inner if isinstance(b, dict) and b.get("type") == "text"]
        image_blocks = [b for b in inner if isinstance(b, dict) and b.get("type") == "image"]
        if len(inner) == 1 and text_blocks:
            content = text_blocks[0].get("text", "")
        elif len(inner) == 1 and image_blocks:
            # 保守策略（§1.3.3 边界）：role:tool 图片支持未实测，降级为占位文本
            content = "[image omitted]"
            _rl.warning("tool_result_image_downgrade", logger,
                        "tool_result image content downgraded to placeholder")
        else:
            # 多块：文本原样、图片降级为占位文本，序列化为字符串数组
            parts = []
            for b in inner:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    parts.append({"type": "text", "text": b.get("text", "")})
                elif b.get("type") == "image":
                    parts.append({"type": "text", "text": "[image omitted]"})
            content = json.dumps(parts, ensure_ascii=False)
            _rl.warning("tool_result_multiblock_serialize", logger,
                        "tool_result multi-block content serialized to string")
    else:
        content = ""
    return {"role": "tool", "tool_call_id": tool_call_id, "content": content}


# ============================================================
# 辅助：system 转换（正向规格 §1.2）
# ============================================================

def _system_to_openai_message(system):
    """system（字符串或 content block 数组）→ role:system 消息 dict，或 None。"""
    if not system:
        return None
    if isinstance(system, str):
        return {"role": "system", "content": system}
    if isinstance(system, list):
        text_parts = []
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                text_parts.append(block.get("text", ""))
        return {"role": "system", "content": "\n".join(text_parts)}
    return None


# ============================================================
# 辅助：messages 转换（正向规格 §1.3）
# ============================================================

def _translate_messages(messages):
    """Anthropic messages → OpenAI messages（不含 system，system 由调用方 insert 到 index 0）。"""
    out = []
    for msg in messages or []:
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            out.extend(_translate_user_message(content))
        elif role == "assistant":
            out.append(_translate_assistant_message(content))
        else:
            # 未知 role：原样保留 role + 尽量取字符串 content
            if isinstance(content, str):
                out.append({"role": role, "content": content})
            else:
                _rl.warning("unknown_role_dropped", logger,
                            "unknown message role dropped: %r", role)
    return out


def _translate_user_message(content):
    """role==user 的 content → 0..N 条 OpenAI 消息（§1.3.1）。"""
    if isinstance(content, str):
        return [{"role": "user", "content": content}]
    if not isinstance(content, list):
        return []

    normal_parts = []      # 文本/图片 → 归到一条 user 消息
    tool_result_msgs = []  # 每个 tool_result → 一条独立 role:tool 消息
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            normal_parts.append({"type": "text", "text": block.get("text", "")})
        elif btype == "image":
            url = anthropic_image_to_data_url(block.get("source"))
            if url is not None:
                normal_parts.append({"type": "image_url", "image_url": {"url": url}})
            else:
                _rl.warning("unsupported_image_source", logger,
                            "unsupported image source dropped")
        elif btype == "tool_result":
            tool_result_msgs.append(_tool_result_to_openai(block))
        else:
            _rl.warning("unsupported_user_block", logger,
                        "unsupported user content block dropped: %r", btype)

    result = list(tool_result_msgs)  # 先 tool_result，再 normal（§1.3.1）
    if normal_parts:
        if len(normal_parts) == 1 and normal_parts[0].get("type") == "text":
            result.append({"role": "user", "content": normal_parts[0]["text"]})
        else:
            result.append({"role": "user", "content": normal_parts})
    return result


def _translate_assistant_message(content):
    """role==assistant 的 content → 一条 OpenAI 消息（§1.3.2）。"""
    if isinstance(content, str):
        return {"role": "assistant", "content": content}
    text_parts = []
    tool_calls = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text", ""))
            elif btype == "tool_use":
                tool_calls.append({
                    "id": block.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": truncate_tool_name(block.get("name", "")),
                        # tool_use.input 是 dict，OpenAI arguments 要求 JSON 字符串
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    },
                })
            elif btype in ("thinking", "redacted_thinking"):
                # native 端点不吃 thinking block，丢弃（§1.3.2）
                logger.debug("thinking block dropped in assistant message")
            else:
                _rl.warning("unsupported_assistant_block", logger,
                            "unsupported assistant content block dropped: %r", btype)
    msg = {"role": "assistant"}
    msg["content"] = "\n".join(text_parts) if text_parts else None
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg


# ============================================================
# 模块 A：请求转换 Anthropic → OpenAI（正向规格 §1）
# ============================================================

def _merge_reasoning_fields(target: dict, fields: "dict | None") -> None:
    """把 core.reasoning codec.encode() 产出的字段片段 merge 进 target（原地修改）。

    约定：value 为 None → 删除该 key；其余 → 设置该 key；fields 为空/None → 不动。
    与 core.reasoning.registry.apply_fields 语义一致（此处独立实现，保持
    translate.py 不反向依赖 core.reasoning，维持依赖单向性）。
    """
    for key, value in (fields or {}).items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value


def anthropic_to_openai_request(body: dict, reasoning_fields: "dict | None" = None):
    """Anthropic /v1/messages body → (openai_body, ctx)。

    ctx = {
        "tool_name_mapping": dict[str,str],  # truncated → original，响应侧还原用
        "stream": bool,
        "request_model": str,                # 回填响应 model 字段
    }
    采用白名单：只转换规格 §1.1 列出字段，其余（container/mcp_servers 等）丢弃。
    reasoning_fields：调用方（server.py）用 core.reasoning 已经 decode→align→encode 好的
    reasoning 字段片段（ChatReasoningCodec.encode 产出），本函数只负责 merge，不再自己算强度。
    非 reasoning 模型场景由调用方传 None/{} 实现"不发 reasoning_effort"。
    """
    openai_body = {}
    ctx = {"tool_name_mapping": {}, "stream": False, "request_model": ""}

    # model：原样透传（上游 model_map 已处理）
    if "model" in body:
        openai_body["model"] = body["model"]
        ctx["request_model"] = body["model"]

    # max_tokens → max_completion_tokens
    if "max_tokens" in body:
        openai_body["max_completion_tokens"] = body["max_tokens"]

    # messages（含 system insert 到 index 0）
    messages = _translate_messages(body.get("messages"))
    sys_msg = _system_to_openai_message(body.get("system"))
    if sys_msg is not None:
        messages.insert(0, sys_msg)
    openai_body["messages"] = messages

    # reasoning 字段（已由调用方算好，本函数只 merge）
    _merge_reasoning_fields(openai_body, reasoning_fields)

    # tools
    if body.get("tools"):
        openai_tools, tool_name_mapping = _translate_tools(body["tools"])
        openai_body["tools"] = openai_tools
        ctx["tool_name_mapping"] = tool_name_mapping

    # tool_choice
    if "tool_choice" in body:
        openai_body["tool_choice"] = _translate_tool_choice(body["tool_choice"])

    # stop_sequences → stop
    if "stop_sequences" in body:
        openai_body["stop"] = body["stop_sequences"]

    # temperature / top_p 原样透传
    if "temperature" in body:
        openai_body["temperature"] = body["temperature"]
    if "top_p" in body:
        openai_body["top_p"] = body["top_p"]

    # metadata.user_id → user（可选）
    metadata = body.get("metadata") or {}
    if metadata.get("user_id"):
        openai_body["user"] = metadata["user_id"]

    # stream 与 usage（§1.7）
    stream = bool(body.get("stream"))
    openai_body["stream"] = stream
    ctx["stream"] = stream
    if stream:
        openai_body["stream_options"] = {"include_usage": True}

    return openai_body, ctx


# ============================================================
# 模块 B：非流式响应转换 OpenAI → Anthropic（正向规格 §2）
# ============================================================

def openai_to_anthropic_response(resp: dict, ctx: dict = None) -> dict:
    """Chat 非流式响应 → Anthropic；严格校验 envelope 与终态。"""
    if not isinstance(resp, dict):
        raise TranslationError("Chat response must be an object", source_type="chat",
                               reason="malformed_response")
    if isinstance(resp.get("error"), dict):
        raise classify_upstream_error(resp.get("error"))
    if not isinstance(resp.get("choices"), list) or not resp["choices"]:
        raise TranslationError("Chat response.choices must be a non-empty array", path="choices",
                               source_type="chat", reason="malformed_response")
    if not isinstance(resp["choices"][0], dict) or not isinstance(resp["choices"][0].get("message"), dict):
        raise TranslationError("Chat choice.message must be an object", path="choices[0].message",
                               source_type="chat", reason="malformed_response")
    ctx = ctx or {}
    tool_name_mapping = ctx.get("tool_name_mapping", {})
    request_model = ctx.get("request_model", "")

    choices = resp.get("choices") or []
    choice = choices[0] if choices else {}       # n>1 只取 choices[0]（§5.3）
    message = choice.get("message") or {}

    content_blocks = []

    # 文本
    text = message.get("content")
    if text:  # 非空字符串
        content_blocks.append({"type": "text", "text": text})

    # 工具调用
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "") or "{}"
        try:
            parsed = json.loads(raw_args)
        except (ValueError, TypeError):
            parsed = {}  # 参数非法 JSON 降级为空对象
            _rl.warning("tool_call_bad_json", logger,
                        "tool_call arguments not valid JSON, downgraded to {}")
        name = tool_name_mapping.get(fn.get("name", ""), fn.get("name", ""))  # 还原原名
        content_blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or gen_toolu_id(),
            "name": name,
            "input": parsed,
        })

    # ①b-chat 镜像：reasoning_content → thinking block（置前，对齐 anthropic 原生
    # "thinking 在前"约定）。仅在已有正文/工具块（content 非空场景）时镜像；
    # content 空场景由下方兜底把 reasoning_content 填成 text——两条路径互斥不双写。
    # signature 无来源（与 ①b 一致），不产出 signature 字段。
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip() and content_blocks:
        content_blocks.insert(0, {"type": "thinking", "thinking": reasoning})

    # 空回答兜底：content 与 tool_calls 都为空，但 reasoning_content 非空
    if _ENABLE_REASONING_FALLBACK and not content_blocks:
        if isinstance(reasoning, str) and reasoning.strip():
            content_blocks.append({
                "type": "text",
                "text": _REASONING_FALLBACK_PREFIX + reasoning,
            })
            _rl.warning("empty_content_fallback", logger,
                        "empty content fallback: filled reasoning_content into text block")

    # stop_reason 映射
    stop_reason = map_finish_reason(choice.get("finish_reason"))

    # usage 映射
    if not resp.get("usage"):
        _rl.warning("missing_usage_chat", logger,
                    "upstream chat completion response missing usage field, "
                    "anthropic usage will be all-zero")
    u = resp.get("usage") or {}
    anthropic_usage = {
        "input_tokens": u.get("prompt_tokens", 0),
        "output_tokens": u.get("completion_tokens", 0),
    }
    _rt = _extract_reasoning_tokens(u)      # 统一 helper，读 completion_tokens_details.reasoning_tokens
    if _rt:                                 # 有值才加 details，无值保持旧结构（不加空字段）
        anthropic_usage["output_tokens_details"] = {"reasoning_tokens": _rt}

    # content_filter_results：丢弃 + 记 log（§2.4）
    if resp.get("content_filter_results") or (choice.get("finish_reason") == "content_filter"):
        _rl.warning("content_filter", logger,
                    "content_filter triggered (dropped from anthropic response)")

    return {
        "id": resp.get("id") or gen_msg_id(),
        "type": "message",
        "role": "assistant",
        "model": request_model,
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,  # 网关未返回命中序列，固定 null
        "usage": anthropic_usage,
    }


# ============================================================
# 模块 C+D：流式状态机（正向规格 §3 + §4）
# ============================================================

class _AnthropicStreamBlocks:
    """Local output queue for the two Anthropic-output adapters, not an identity map."""

    def __init__(self, adapter):
        self.adapter = adapter
        self.queue = []
        self.last = None

    def add(self, kind, **metadata):
        # A new logical block ends preceding text/thinking, never a preceding tool.
        if self.last is not None and self.last["type"] not in ("tool_use", "pending"):
            self.last["done"] = True
        block = {"type": kind, "fragments": [], "done": False,
                 "index": None, "stopped": False, **metadata}
        self.queue.append(block)
        if kind != "pending":
            self.last = block
        return block

    def content(self, kind, fragment):
        block = self.last
        if block is None or block["type"] != kind or block["done"]:
            block = self.add(kind)
        if fragment:
            block["fragments"].append(fragment)
        return block

    def bind_gate(self, gate, tool):
        # An identified pre-added event reserves its first logical output position.
        # No output can cross the gate before added supplies ID/name.
        position = next(i for i, block in enumerate(self.queue) if block is gate)
        if tool["index"] is None:
            tool_position = next(i for i, block in enumerate(self.queue) if block is tool)
            if tool_position > position:
                self.queue.pop(tool_position)
                self.queue.insert(position, tool)
        gate_position = next(i for i, block in enumerate(self.queue) if block is gate)
        self.queue.pop(gate_position)

    def drain(self, events):
        owner = self.adapter
        while self.queue:
            block = self.queue[0]
            kind = block["type"]
            if kind == "pending":
                break
            if block["index"] is None:
                owner.cur_index += 1
                block["index"] = owner.cur_index
                owner.cur_type = kind
                owner.block_open = True
                if kind == "tool_use":
                    start = owner._content_block_start_tool(
                        owner.cur_index, block["id"], block["name"])
                elif kind == "thinking":
                    start = owner._content_block_start_thinking(owner.cur_index)
                else:
                    start = owner._content_block_start_text(owner.cur_index)
                events.append(start)
            index = block["index"]
            for fragment in block["fragments"]:
                if kind == "tool_use":
                    event = owner._content_block_delta_input_json(index, fragment)
                elif kind == "thinking":
                    event = owner._content_block_delta_thinking(index, fragment)
                else:
                    event = owner._content_block_delta_text(index, fragment)
                events.append(event)
            block["fragments"].clear()
            if not block["done"]:
                break
            if kind == "thinking" and block.get("signature"):
                events.append(owner._content_block_signature_delta(
                    index, block["signature"]))
            events.append(owner._content_block_stop(index))
            block["stopped"] = True
            owner.block_open = False
            self.queue.pop(0)

    def finish(self, events):
        for block in self.queue:
            block["done"] = True
        self.drain(events)

    def clear(self):
        for block in self.queue:
            block["fragments"].clear()
        self.queue.clear()
        self.last = None
        self.adapter.block_open = False


class OpenAIToAnthropicStreamAdapter:
    """把 OpenAI SSE chunk 序列转换为 Anthropic 流式事件序列。

    用法：
        adapter = OpenAIToAnthropicStreamAdapter(ctx, model)
        for chunk in openai_chunks:      # 已 json.loads 的 dict
            for ev in adapter.feed(chunk):
                write(anthropic_sse_bytes(ev))
        for ev in adapter.finalize():     # [DONE] 或流结束时
            write(anthropic_sse_bytes(ev))

    块索引管理（§3.5）：cur_index 从 -1 起，首块 open 时 +1 → 0；单调递增；
    切块先对旧块 content_block_stop（用旧 index），再 +1，再 content_block_start（新 index）。
    工具分片重组（§4）：按 openai_index 登记调用，实际发布后派生 anthropic_index；
    首工具保持打开直到成功 finalize，后续块串行排空；参数原样透传不校验 JSON。
    """

    def __init__(self, ctx: dict = None, model: str = ""):
        self.ctx = ctx or {}
        self.tool_name_mapping = self.ctx.get("tool_name_mapping", {})
        self.model = model or self.ctx.get("request_model", "")

        self.sent_message_start = False
        self.block_open = False
        self.cur_index = -1
        self.cur_type = None  # "text" | "tool_use"
        self.final_stop_reason = None
        self.output_tokens = 0
        self.input_tokens = 0
        self.message_id = gen_msg_id()
        self.openai_index_to_anthropic_index = {}
        self._tools = {}
        self._blocks = _AnthropicStreamBlocks(self)
        self._finalized = False
        self._failed = False
        self.reasoning_buf = ""              # 累积 delta.reasoning_content
        self.produced_content_block = False  # 是否产出过 text/tool block（不含 reasoning 累积）
        self.thinking_emitted = False        # ①b-chat：reasoning_buf 是否已镜像为 thinking block
        self.reasoning_tokens = 0

    # ---- 事件构造 helper（§3.2） ----

    def _message_start_event(self) -> dict:
        return {
            "type": "message_start",
            "message": {
                "id": self.message_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": self.model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": self.input_tokens,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        }

    @staticmethod
    def _ping_event() -> dict:
        return {"type": "ping"}

    @staticmethod
    def _content_block_start_text(index: int) -> dict:
        return {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "text", "text": ""},
        }

    @staticmethod
    def _content_block_start_tool(index: int, tool_id: str, name: str) -> dict:
        return {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "tool_use", "id": tool_id, "name": name, "input": {}},
        }

    @staticmethod
    def _content_block_delta_text(index: int, text: str) -> dict:
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        }

    @staticmethod
    def _content_block_delta_input_json(index: int, partial_json: str) -> dict:
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": partial_json},
        }

    @staticmethod
    def _content_block_start_thinking(index: int) -> dict:
        # ①b-chat：reasoning_content→thinking 回传。signature 无来源（与 ①b 一致），
        # 不产出 signature 字段——已知限制。
        return {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "thinking", "thinking": ""},
        }

    @staticmethod
    def _content_block_delta_thinking(index: int, thinking: str) -> dict:
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "thinking_delta", "thinking": thinking},
        }

    @staticmethod
    def _content_block_stop(index: int) -> dict:
        return {"type": "content_block_stop", "index": index}

    def _message_delta_event(self) -> dict:
        usage = {"output_tokens": self.output_tokens}
        if self.input_tokens > 0:
            usage["input_tokens"] = self.input_tokens
        return {
            "type": "message_delta",
            "delta": {
                "stop_reason": self.final_stop_reason or "end_turn",
                "stop_sequence": None,
            },
            "usage": usage,
        }

    @staticmethod
    def _message_stop_event() -> dict:
        return {"type": "message_stop"}

    # ---- usage 吸收（统一入口） ----

    def _absorb_usage(self, usage: dict) -> None:
        if not usage:
            return
        if usage.get("prompt_tokens"):
            self.input_tokens = usage.get("prompt_tokens", 0)
        if usage.get("completion_tokens") is not None:
            self.output_tokens = usage.get("completion_tokens", self.output_tokens)
        _rt = _extract_reasoning_tokens(usage)
        if _rt:
            self.reasoning_tokens = _rt

    # ---- 核心：feed（§3.4） ----

    def feed(self, openai_chunk: dict) -> list:
        """喂一个 Chat chunk，返回 0..N 个 Anthropic 事件 dict。"""
        events = []
        if self._finalized or self._failed:
            return events
        if not isinstance(openai_chunk, dict):
            raise TranslationError("Chat SSE payload must be an object", source_type="chat",
                                   reason="malformed_stream")
        if isinstance(openai_chunk.get("error"), dict):
            self._failed = True
            self._blocks.clear()
            err = classify_upstream_error(openai_chunk["error"])
            return [{"type": "error", "error": {
                "type": "invalid_request_error" if err.http_status < 500 else "api_error",
                "message": str(err)}}]

        # (0) 首次：发 message_start（+ 紧跟一个 ping）
        if not self.sent_message_start:
            # 若首帧带 usage.prompt_tokens 可回填 input_tokens
            usage0 = openai_chunk.get("usage") or {}
            self._absorb_usage(usage0)
            events.append(self._message_start_event())
            self.sent_message_start = True
            events.append(self._ping_event())

        choices = openai_chunk.get("choices") or []
        choice = choices[0] if choices else None

        # (A) 末尾只含 usage 的 chunk（choices 为空）
        if choice is None:
            self._absorb_usage(openai_chunk.get("usage"))
            return events

        delta = choice.get("delta") or {}
        finish = choice.get("finish_reason")

        # (B) 文本增量
        if delta.get("content"):
            self.produced_content_block = True
            self._flush_thinking_block(events)   # ①b-chat：thinking 置前于 text
            self._blocks.content("text", delta["content"])

        # (C) 工具增量（§4）
        if delta.get("tool_calls"):
            self.produced_content_block = True
            self._flush_thinking_block(events)   # ①b-chat：thinking 置前于 tool_use
            try:
                events.extend(self._handle_tool_calls_delta(delta["tool_calls"]))
            except TranslationError as error:
                self._failed = True
                self._blocks.clear()
                events.append({"type": "error", "error": {
                    "type": "invalid_request_error" if error.http_status < 500 else "api_error",
                    "message": str(error)}})
                return events

        # (C.5) 思考增量：仅累积，不实时透传（finalize 时若从未产出内容才补块）
        if delta.get("reasoning_content"):
            self.reasoning_buf += delta["reasoning_content"]

        # (D) finish_reason 到达：仅记状态，不立即收尾
        if finish is not None:
            self.final_stop_reason = map_finish_reason(finish)

        # (E) 本 chunk 内带 usage
        self._absorb_usage(openai_chunk.get("usage"))
        self._drain_output(events)
        return events

    def _flush_thinking_block(self, events: list) -> None:
        """①b-chat 镜像：首个正文/工具块之前，把累积的 reasoning_buf 以 thinking block 产出
        （index 在 text/tool 之前，对齐 anthropic 原生"thinking 在前"约定）。

        只在有正文/工具块（content 非空场景）时被调用；content 空场景由 finalize 兜底把
        reasoning_buf 填成 text，两条路径互斥不双写。流内 reasoning_content 分片先于
        content 到达（kimi/glm 实测序列），故在首个 content/tool 增量处一次性镜像；
        已产出正文块后再到的 reasoning_content 分片不再镜像（非标准交错，留在 buf 不双写）。
        """
        if self.thinking_emitted or not self.reasoning_buf.strip():
            return
        block = self._blocks.add("thinking")
        block["fragments"].append(self.reasoning_buf)
        block["done"] = True
        self.thinking_emitted = True
        self.reasoning_buf = ""   # 已镜像为 thinking，清空避免 finalize 兜底重复

    # ---- 工具分片重组（§4.2） ----

    def _handle_tool_calls_delta(self, tool_calls) -> list:
        events = []
        for tc in tool_calls or []:
            oai_idx = tc.get("index")
            if type(oai_idx) is not int or oai_idx < 0:
                raise TranslationError("Chat tool delta requires a nonnegative index",
                                       source_type="chat", reason="tool_association_error")
            fn = tc.get("function") or {}
            block = self._tools.get(oai_idx)
            if block is None:
                original_name = self.tool_name_mapping.get(
                    fn.get("name", ""), fn.get("name", "")
                )
                block = self._blocks.add(
                    "tool_use", id=tc.get("id") or gen_toolu_id(), name=original_name,
                    source_id=tc.get("id"), source_name=fn.get("name"))
                self._tools[oai_idx] = block
            else:
                self._accept_late_tool_metadata(block, tc.get("id"), fn.get("name"))
            frag = fn.get("arguments")
            if frag:  # 空字符串不发
                block["fragments"].append(frag)
        return events

    def _accept_late_tool_metadata(self, block, provided_id, provided_name):
        """Accept metadata supplied late, but never rewrite an already-published block.

        A missing -> provided transition is not a conflict. Two different values
        actually supplied by upstream remain a conflict. Before start, supplied
        metadata may replace the fallback; after start, the fallback stays stable.
        """
        if provided_id:
            if not block["source_id"]:
                block["source_id"] = provided_id
                if block["index"] is None:
                    block["id"] = provided_id
            elif provided_id != block["source_id"]:
                raise TranslationError("Chat tool call has conflicting IDs",
                                       source_type="chat", reason="tool_association_error")
        if provided_name:
            if not block["source_name"]:
                block["source_name"] = provided_name
                if block["index"] is None:
                    block["name"] = self.tool_name_mapping.get(provided_name, provided_name)
            elif provided_name != block["source_name"]:
                raise TranslationError("Chat tool call has conflicting names",
                                      source_type="chat", reason="tool_association_error")

    def _drain_output(self, events):
        self._blocks.drain(events)
        for index, block in self._tools.items():
            if block["index"] is not None:
                self.openai_index_to_anthropic_index[index] = block["index"]

    # ---- 收尾：finalize（§3.4 F） ----

    def finalize(self) -> list:
        """[DONE]/流结束时调用，返回收尾事件。幂等（重复调用不重发）。"""
        if self._finalized:
            return []
        self._finalized = True
        if self._failed:
            return []
        if self.final_stop_reason is None:
            self._failed = True
            self._blocks.clear()
            return [{"type": "error", "error": {"type": "api_error",
                    "message": "Chat stream ended before finish_reason"}}]
        events = []
        # 若流内一个 chunk 都没喂过，也要保证 message_start 已发
        if not self.sent_message_start:
            events.append(self._message_start_event())
            self.sent_message_start = True
            events.append(self._ping_event())
        self._blocks.finish(events)
        self._drain_output(events)
        # 空回答兜底：从未产出任何 text/tool block，但累积了 reasoning_content
        if (not self.produced_content_block
                and _ENABLE_REASONING_FALLBACK
                and self.reasoning_buf.strip()):
            self.cur_index += 1
            events.append(self._content_block_start_text(self.cur_index))
            events.append(self._content_block_delta_text(
                self.cur_index, _REASONING_FALLBACK_PREFIX + self.reasoning_buf))
            events.append(self._content_block_stop(self.cur_index))
        events.append(self._message_delta_event())
        events.append(self._message_stop_event())
        return events

    def usage_tuple(self) -> tuple[int, int, int]:
        """统一 usage 读取接口：返回 (usage_in, usage_out, usage_reasoning)。

        供 server.py access 日志统一调用，避免按 adapter 类型分别取不同命名的属性。
        """
        return (self.input_tokens, self.output_tokens, self.reasoning_tokens)

    def terminal_state(self) -> TerminalState:
        """统一终态读取接口（server.py 流式成功路径调用）。

        Chat adapter 的失败态只置 _failed；final_stop_reason 已转换为
        Anthropic 域。未终态保持 OPEN，由调用方记录 unexpected_eof。
        """
        if self._failed:
            return TerminalState(TerminalStatus.FAILED, "upstream_error")
        if self.final_stop_reason is not None:
            try:
                return map_anthropic_terminal(self.final_stop_reason)
            except TranslationError:
                return TerminalState(TerminalStatus.FAILED, "upstream_error")
        return TerminalState(TerminalStatus.OPEN, "")


# ############################################################################
# §2 Responses ⇄ Anthropic（反向）
# ############################################################################

# ============================================================================
# 辅助：请求侧纯函数
# ============================================================================

def _safe_json_loads(s):
    """把 Responses 的 arguments 字符串解析为 dict；失败则返回 {}。"""
    if isinstance(s, dict):
        return s
    if not s:
        return {}
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


def responses_image_to_anthropic_source(part: dict):
    """Responses input_image -> Anthropic image source（反向规格 §1.3.1）。

    data URL -> {type:base64, media_type, data}；http(s) URL -> {type:url, url}。
    """
    url = part.get("image_url")
    if isinstance(url, dict):                    # 兼容 {image_url:{url:...}}
        url = url.get("url")
    if not isinstance(url, str) or not url:
        return None
    if url.startswith("data:"):
        # data:<media_type>;base64,<data>
        try:
            head, data = url.split(",", 1)
            media_type = head[len("data:"):].split(";", 1)[0]
            return {"type": "base64", "media_type": media_type, "data": data}
        except ValueError:
            return None
    if url.startswith("http://") or url.startswith("https://"):
        return {"type": "url", "url": url}
    return None


def responses_content_to_anthropic_blocks(content) -> list:
    """Responses message.content -> Anthropic content block 列表（反向规格 §1.3.1）。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    blocks = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        pt = part.get("type")
        if pt in ("input_text", "output_text", "text"):
            blocks.append({"type": "text", "text": part.get("text", "")})
        elif pt == "input_image":
            src = responses_image_to_anthropic_source(part)
            if src:
                blocks.append({"type": "image", "source": src})
        # 其他类型忽略
    return blocks


def map_tool_choice(tc, alias_by_pair=None):
    """Responses tool_choice -> Anthropic tool_choice（反向规格 §1.6）。

    带 `namespace` 的指定工具须换成摊平别名，否则指向的工具在 Anthropic 侧不存在。
    """
    if tc == "auto":
        return {"type": "auto"}
    if tc == "none":
        return {"type": "none"}
    if tc == "required":
        return {"type": "any"}
    if isinstance(tc, dict) and tc.get("type") == "function":
        name = tc.get("name", "")
        ns = tc.get("namespace")
        if ns:
            mapped = (alias_by_pair or {}).get((ns, name))
            name = mapped or namespace_tool_alias(ns, name)
        return {"type": "tool", "name": name}
    return None                                  # 缺失/未知 -> 不设


def translate_tools(responses_tools) -> list:
    """Responses tools -> Anthropic tools（反向规格 §1.5）。

    `type: namespace` 分组会摊平成扁平工具（名字见 `namespace_tool_alias`），
    因为 Anthropic 无命名空间概念；回程由 `build_namespace_maps` 的逆向映射还原。
    """
    alias_by_pair, _ = build_namespace_maps(responses_tools)
    return _flatten_namespaced_tools(responses_tools, alias_by_pair)


# ============================================================================
# 模块 A'：请求转换 Responses -> Anthropic（反向规格 §1）
# ============================================================================

def responses_to_anthropic_request(body: dict, max_tokens_default: int = 4096,
                                   reasoning_fields: "dict | None" = None) -> dict:
    """把 codex 的 Responses 请求体转换成 Anthropic /v1/messages 请求体。

    白名单策略：只转换反向规格 §1.1 表中字段，其余平台字段丢弃。
    reasoning_fields：调用方（server.py）用 core.reasoning 已经 decode→align→encode 好的
    reasoning 字段片段（AnthropicReasoningCodec.encode 产出，即 thinking/output_config），
    本函数只负责 merge，不再自己算强度/选语法。
    """
    ab: dict = {}

    # model 原样透传
    if "model" in body:
        ab["model"] = body.get("model")

    # instructions -> system（纯字符串，§1.2）
    sys = body.get("instructions")
    if sys:
        ab["system"] = sys

    # 命名空间工具的双向映射：请求摊平、历史回放、响应还原三处共用同一份结果
    alias_by_pair, _ = build_namespace_maps(body.get("tools"))

    # input -> messages（§1.3）
    ab["messages"] = _input_to_messages(body.get("input"), alias_by_pair)

    # max_completion_tokens / max_output_tokens -> max_tokens（§1.7，必填兜底）
    ab["max_tokens"] = (
        body.get("max_completion_tokens")
        or body.get("max_output_tokens")
        or max_tokens_default
    )

    # reasoning 字段（已由调用方算好，本函数只 merge）
    _merge_reasoning_fields(ab, reasoning_fields)

    # tools -> input_schema（§1.5）；namespace 分组在这里摊平
    if body.get("tools"):
        tools = _flatten_namespaced_tools(body.get("tools"), alias_by_pair)
        if tools:
            ab["tools"] = tools

    # tool_choice（§1.6）
    if "tool_choice" in body:
        tc = map_tool_choice(body.get("tool_choice"), alias_by_pair)
        if tc is not None:
            ab["tool_choice"] = tc

    # stream / temperature / top_p 透传
    if "stream" in body:
        ab["stream"] = body.get("stream")
    if "temperature" in body:
        ab["temperature"] = body.get("temperature")
    if "top_p" in body:
        ab["top_p"] = body.get("top_p")

    return ab


def _append_tool_use(messages: list, tool_use: dict) -> None:
    """连续 function_call 合并进同一 assistant 消息（反向规格 §1.3）。"""
    if messages and messages[-1]["role"] == "assistant" and isinstance(messages[-1]["content"], list):
        messages[-1]["content"].append(tool_use)
    else:
        messages.append({"role": "assistant", "content": [tool_use]})


def _input_to_messages(input_items, alias_by_pair=None) -> list:
    """Responses input（字符串 或 items 数组）-> Anthropic messages（反向规格 §1.3）。

    ``alias_by_pair`` 供命名空间工具历史回放：Codex 会把上一轮的工具调用作为
    ``{"type": "function_call", "name": "spawn_agent", "namespace": "multi_agent_v1"}``
    回传，必须映射回摊平后的工具名，否则与本次 tools 定义对不上。
    """
    # 形态1：字符串
    if isinstance(input_items, str):
        return [{"role": "user", "content": input_items}]
    if input_items is None:
        return []

    # 形态2：items 数组，重新分组
    messages: list = []
    pending_user_blocks: list = []

    def flush_user():
        if pending_user_blocks:
            messages.append({"role": "user", "content": pending_user_blocks[:]})
            pending_user_blocks.clear()

    for item in input_items:
        if not isinstance(item, dict):
            continue
        t = item.get("type")

        if t == "message":
            role = item.get("role")
            blocks = responses_content_to_anthropic_blocks(item.get("content"))
            if role == "user":
                pending_user_blocks.extend(blocks)
            elif role == "assistant":
                flush_user()
                messages.append({"role": "assistant", "content": blocks})
            elif role in ("system", "developer"):
                # 2026-11-06 实测：Anthropic 上游接受 messages[] 内 system role，
                # 且首条与中段均内容可达（E11/E12）；developer 映射为 system 语义。
                # 按位置原样插入，不并入顶层 system，保留 mid-conversation 语义。
                flush_user()
                messages.append({"role": "system", "content": blocks})
            # 其他 role 忽略

        elif t == "function_call":
            flush_user()
            name = item.get("name", "")
            ns = item.get("namespace")
            if ns and alias_by_pair:
                name = alias_by_pair.get((ns, name), name)
            tool_use = {
                "type": "tool_use",
                "id": item.get("call_id") or gen_toolu_id(),
                "name": name,
                "input": _safe_json_loads(item.get("arguments", "{}")),
            }
            _append_tool_use(messages, tool_use)

        elif t == "function_call_output":
            pending_user_blocks.append({
                "type": "tool_result",
                "tool_use_id": item.get("call_id"),
                "content": item.get("output", ""),
            })
        elif t == "reasoning":
            # codex 历史回放：带 encrypted_content 的 reasoning item 说明是
            # 代理上轮藏入的 Responses 加密推理，还原为 thinking block
            # （signature 带 resp: 前缀，与 a2r 出站侧同一约定）。
            enc = item.get("encrypted_content") or ""
            if enc:
                flush_user()
                summary = _extract_reasoning_thinking_text(item)
                messages.append({"role": "assistant", "content": [{
                    "type": "thinking",
                    "thinking": summary,
                    "signature": _RESPONSES_REASONING_SIG_PREFIX + enc,
                }]})
            # 无 encrypted_content 的 reasoning（纯 summary 展示项）丢弃：
            # Anthropic 上游不吃明文 reasoning 注入，无有效载体。

        # 其他 type 忽略

    flush_user()
    return messages


# ============================================================================
# 模块 B'：非流式响应转换 Anthropic -> Responses（反向规格 §2）
# ============================================================================

def _anthropic_input_total(usage: dict) -> int | None:
    """Anthropic 源的「输入总量」= 未缓存 + 写缓存 + 读缓存。

    Anthropic 的 ``input_tokens`` **不含缓存部分**：缓存命中与写入是两条独立计费项
    （``cache_read_input_tokens`` / ``cache_creation_input_tokens``）。只读
    ``input_tokens`` 会把真实输入量严重低估——长会话几乎全命中缓存时，
    ``input_tokens`` 可能只有个位数。

    本函数把它们合成一个总量，用于观测与账本。**不区分是否缓存**（用户口径：
    统一算作输入），因此无需额外的 cache 字段。

    ``input_tokens`` 缺失/非法时返回 None（不臆造）；两个 cache 字段缺失按 0 计。
    """
    u = usage or {}
    base = u.get("input_tokens")
    if base is None:
        return None
    if type(base) is not int or base < 0:
        return None
    total = base
    for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
        extra = u.get(key)
        if type(extra) is int and extra > 0:
            total += extra
    return total


def _extract_reasoning_tokens(usage: dict) -> int:
    """从任意上游协议 usage dict 防御性多路径读取 reasoning/thinking token 数。

    覆盖 chat / responses / anthropic 三协议已知路径（互不冲突，一个 usage 只命中一类）：
        usage.output_tokens_details.thinking_tokens        # anthropic
        usage.output_tokens_details.reasoning_tokens       # responses / anthropic
        usage.completion_tokens_details.reasoning_tokens   # chat（OpenAI 风格）
        usage.thinking_tokens                              # anthropic 顶层别名
    全部缺失/为 0 则返回 0（不臆造）。各 details 用 `or {}` 防 null（chat 上游实测
    output_tokens_details 为 null）。
    """
    u = usage or {}
    otd = u.get("output_tokens_details") or {}
    ctd = u.get("completion_tokens_details") or {}
    return (
        otd.get("thinking_tokens")
        or otd.get("reasoning_tokens")
        or ctd.get("reasoning_tokens")
        or u.get("thinking_tokens")
        or 0
    )


def _anthropic_usage_to_responses(usage: dict) -> dict:
    """Anthropic usage -> Responses usage（反向规格 §2.3）。"""
    if not usage:
        _rl.warning("missing_usage_responses", logger,
                    "anthropic response missing usage field, responses usage will be all-zero")
    u = usage or {}
    # Responses 语义：input_tokens 是总量，cached_tokens 只是它的子集。
    # Anthropic 的 input_tokens 不含缓存，故此处合并 cache_creation/cache_read。
    in_tok = _anthropic_input_total(u)
    if in_tok is None:
        in_tok = u.get("input_tokens", 0) or 0
    out_tok = u.get("output_tokens", 0) or 0
    return {
        "input_tokens": in_tok,
        "input_tokens_details": {"cached_tokens": u.get("cache_read_input_tokens", 0) or 0},
        "output_tokens": out_tok,
        "output_tokens_details": {"reasoning_tokens": _extract_reasoning_tokens(u)},
        "total_tokens": in_tok + out_tok,
    }


def anthropic_to_responses_response(resp: dict, model: str,
                                    reasoning_effort=None, tools_echo=None) -> dict:
    """把 Anthropic 非流式响应转换成 Responses 响应。"""
    if not isinstance(resp, dict):
        raise TranslationError("Anthropic response must be an object", source_type="anthropic",
                               reason="malformed_response")
    if resp.get("type") == "error" or isinstance(resp.get("error"), dict):
        err = classify_upstream_error(resp.get("error"))
        return _responses_terminal_response(model, TerminalStatus.FAILED, err,
                                            reasoning_effort, tools_echo)
    if not isinstance(resp.get("content"), list):
        raise TranslationError("Anthropic response.content must be an array", path="content",
                               source_type="anthropic", reason="malformed_response")
    state = map_anthropic_terminal(resp.get("stop_reason"))
    if state.status in (TerminalStatus.REFUSED, TerminalStatus.PAUSED, TerminalStatus.FAILED):
        err = TranslationError(f"Anthropic response ended: {state.reason}",
                               source_type="anthropic", reason=state.reason)
        return _responses_terminal_response(model, TerminalStatus.FAILED, err,
                                            reasoning_effort, tools_echo)
    # 命名空间工具：由摊平别名反查（namespace, name），回程必须带 namespace 字段
    _, pair_by_alias = build_namespace_maps(tools_echo)
    output = []
    for block in resp.get("content", []) or []:
        if not isinstance(block, dict):
            continue
        bt = block.get("type")

        if bt == "text":
            output.append({
                "type": "message",
                "id": gen_message_id(),
                "status": "completed",
                "role": "assistant",
                "content": [{
                    "type": "output_text",
                    "text": block.get("text", ""),
                    "annotations": [],
                    "logprobs": [],
                }],
            })
        elif bt == "tool_use":
            item = {
                "type": "function_call",
                "id": gen_item_id(),
                "status": "completed",
                "call_id": block.get("id") or gen_call_id(),
                "name": block.get("name", ""),
                # Anthropic tool_use.input 是 dict -> Responses arguments 要 JSON 字符串
                "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
            }
            pair = pair_by_alias.get(block.get("name", ""))
            if pair:
                item["name"], item["namespace"] = pair[1], pair[0]
            output.append(item)
        elif bt == "thinking":
            thinking_text = block.get("thinking", "") or ""
            output.append({
                "type": "reasoning",
                "id": gen_reasoning_id(),
                "summary": [{"type": "summary_text", "text": thinking_text}] if thinking_text else [],
                "status": "completed",
            })
        elif bt == "redacted_thinking":
            output.append({
                "type": "reasoning",
                "id": gen_reasoning_id(),
                "summary": [],
                "status": "completed",
            })
        # 其他 block 忽略

    now = int(time.time())
    response_status = "incomplete" if state.status == TerminalStatus.INCOMPLETE else "completed"
    result = {
        "id": gen_response_id(),
        "object": "response",
        "created_at": now,
        "status": response_status,
        "background": False,
        "completed_at": now,
        "model": model,
        "output": output,
        "parallel_tool_calls": True,
        "reasoning": {"effort": reasoning_effort, "summary": None},
        "service_tier": "default",
        "store": True,
        "text": {"format": {"type": "text"}, "verbosity": "medium"},
        "tool_choice": "auto",
        "tools": tools_echo or [],
        "truncation": "disabled",
        "usage": _anthropic_usage_to_responses(resp.get("usage")),
        "metadata": {},
    }
    if response_status == "incomplete":
        result["incomplete_details"] = {"reason": "max_output_tokens"}
        result["completed_at"] = None
    return result


def _responses_terminal_response(model: str, status: TerminalStatus, error: TranslationError,
                                 reasoning_effort=None, tools_echo=None) -> dict:
    now = int(time.time())
    return {
        "id": gen_response_id(), "object": "response", "created_at": now,
        "status": "failed", "background": False, "completed_at": None, "model": model,
        "output": [], "parallel_tool_calls": True,
        "reasoning": {"effort": reasoning_effort, "summary": None},
        "service_tier": "default", "store": True,
        "text": {"format": {"type": "text"}, "verbosity": "medium"},
        "tool_choice": "auto", "tools": tools_echo or [], "truncation": "disabled",
        "usage": _anthropic_usage_to_responses({}), "metadata": {},
        "error": {"type": error.error_type or "server_error", "code": error.error_code,
                  "message": str(error)},
    }


# ============================================================================
# 模块 C'+D'：流式状态机 Anthropic 事件 -> Responses 事件（反向规格 §3+§4）
# ============================================================================

class AnthropicToResponsesStreamAdapter:
    """喂 Anthropic 流式事件，产出 Responses 流式事件序列。

    用法：
        adapter = AnthropicToResponsesStreamAdapter(model="gpt-5.6-sol", ctx={"tools":[...], "reasoning_effort":"low"})
        for anthropic_event in ...:
            for responses_event in adapter.feed(event_type, data):
                write(responses_sse_bytes(responses_event))
        for ev in adapter.finalize():           # 流意外结束时补收尾
            write(responses_sse_bytes(ev))

    每个产出的事件已带全局单调递增的 sequence_number（从 0 开始）。
    """

    def __init__(self, model: str = "", ctx: dict = None):
        ctx = ctx or {}
        self.model = model
        self.tools_echo = ctx.get("tools") or []
        self.reasoning_effort = ctx.get("reasoning_effort")
        # 命名空间工具：摊平别名 → (namespace, name)，用于流式回程还原
        _, self._pair_by_alias = build_namespace_maps(self.tools_echo)

        self.seq = 0
        self.response_id = gen_response_id()
        self.conversation_id = gen_conversation_id()
        self.sent_created = False
        self.completed = False
        self.failed = False

        self.output_index = -1
        self.cur_item_kind = None                # "message" | "function_call" | "reasoning"
        self.cur_item_id = None
        self.cur_text_buf = ""

        self.cur_call_id = None
        self.cur_tool_name = None
        self.cur_args_buf = ""

        self.usage_in = 0
        self.usage_out = 0
        self.usage_reasoning = 0
        # A duplicate or late start must not roll back a delta's usage.
        self._usage_started = False
        self.final_stop_reason = None
        self.completed_items = []                # 已完成的 output item，供 response.completed
        self.cur_reasoning_summary_buf = ""       # reasoning item 正文累积（thinking_delta）

        self._body_text_parts: list[str] = []
        self._body_stored_len = 0
        self._body_text_len = 0
        self._body_saw_tool_or_thinking = False

    def _accumulate_body_text(self, text) -> None:
        if not isinstance(text, str):
            return
        self._body_text_len += len(text)
        remaining = _BODY_TEXT_ACCUM_CAP - self._body_stored_len
        if remaining > 0:
            part = text[:remaining]
            if part:
                self._body_text_parts.append(part)
                self._body_stored_len += len(part)

    def body_text_state(self) -> tuple[str, int, bool]:
        return ("".join(self._body_text_parts), self._body_text_len,
                self._body_saw_tool_or_thinking)

    # ---- 内部工具 ----

    def _emit(self, obj: dict) -> dict:
        obj["sequence_number"] = self.seq
        self.seq += 1
        return obj

    def _skeleton(self, status: str, service_tier: str,
                  with_completed_at: bool = False, with_usage: bool = False) -> dict:
        skel = {
            "id": self.response_id,
            "object": "response",
            "created_at": int(time.time()),
            "status": status,
            "background": False,
            "model": self.model,
            "output": list(self.completed_items) if with_usage else [],
            "parallel_tool_calls": True,
            "conversation": {"id": self.conversation_id},
            "reasoning": {"effort": self.reasoning_effort, "summary": None},
            "service_tier": service_tier,
            "store": True,
            "text": {"format": {"type": "text"}, "verbosity": "medium"},
            "tool_choice": "auto",
            "tools": self.tools_echo,
            "truncation": "disabled",
            "metadata": {},
        }
        if with_completed_at:
            skel["completed_at"] = int(time.time())
        if with_usage:
            skel["usage"] = {
                "input_tokens": self.usage_in,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": self.usage_out,
                "output_tokens_details": {"reasoning_tokens": self.usage_reasoning},
                "total_tokens": self.usage_in + self.usage_out,
            }
        return skel

    def _ensure_created(self, events: list) -> None:
        if self.sent_created:
            return
        events.append(self._emit({
            "type": "response.created",
            "response": self._skeleton("in_progress", "auto"),
        }))
        events.append(self._emit({
            "type": "response.in_progress",
            "response": self._skeleton("in_progress", "auto"),
        }))
        self.sent_created = True

    def _absorb_token_counts(self, usage: dict) -> None:
        # Anthropic counts are snapshots; malformed values never replace a
        # previously trusted count. bool is not a token count despite int inheritance.
        # 输入合并 cache_creation/cache_read（Anthropic 的 input_tokens 不含缓存部分）。
        total_in = _anthropic_input_total(usage)
        if total_in is not None:
            self.usage_in = total_in
        value = usage.get("output_tokens")
        if type(value) is int and value >= 0:
            self.usage_out = value

    # ---- 主入口 ----

    def feed(self, event_type: str, data: dict) -> list:
        events: list = []
        if self.completed or self.failed:
            return events
        if not isinstance(data, dict):
            raise TranslationError("Anthropic SSE payload must be an object", source_type="anthropic",
                                   reason="malformed_stream")
        data = data or {}
        # Capture raw upstream evidence before conversion can fail.
        if event_type == "content_block_start":
            body_block = data.get("content_block")
            if (isinstance(body_block, dict)
                    and body_block.get("type") in ("tool_use", "thinking", "redacted_thinking")):
                self._body_saw_tool_or_thinking = True
        elif event_type == "content_block_delta":
            body_delta = data.get("delta")
            if isinstance(body_delta, dict):
                delta_type = body_delta.get("type")
                if delta_type == "text_delta":
                    self._accumulate_body_text(body_delta.get("text"))
                elif delta_type in ("input_json_delta", "thinking_delta", "signature_delta"):
                    self._body_saw_tool_or_thinking = True
        self._ensure_created(events)

        if event_type == "message_start":
            # Anthropic may put input_tokens in start and only output_tokens
            # in the final delta. Start is a snapshot, not an increment.
            if not self._usage_started:
                self._usage_started = True
                message = data.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
                if isinstance(usage, dict):
                    self._absorb_token_counts(usage)

        elif event_type == "content_block_start":
            cb = data.get("content_block") or {}
            cbt = cb.get("type")
            if cbt == "text":
                self._start_message_item(events)
            elif cbt == "tool_use":
                self._start_tool_item(events, cb)
            elif cbt in ("thinking", "redacted_thinking"):
                self._start_reasoning_item(events)

        elif event_type == "content_block_delta":
            d = data.get("delta") or {}
            dt = d.get("type")
            if dt == "text_delta" and self.cur_item_kind == "message":
                txt = d.get("text", "")
                self.cur_text_buf += txt
                events.append(self._emit({
                    "type": "response.output_text.delta",
                    "item_id": self.cur_item_id,
                    "output_index": self.output_index,
                    "content_index": 0,
                    "delta": txt,
                    "logprobs": [],
                }))
            elif dt == "input_json_delta" and self.cur_item_kind == "function_call":
                partial = d.get("partial_json", "")
                if partial:
                    self.cur_args_buf += partial
                    events.append(self._emit({
                        "type": "response.function_call_arguments.delta",
                        "item_id": self.cur_item_id,
                        "output_index": self.output_index,
                        "delta": partial,
                    }))
            elif dt == "thinking_delta" and self.cur_item_kind == "reasoning":
                txt = d.get("thinking", "")
                if txt:
                    self.cur_reasoning_summary_buf += txt
                    events.append(self._emit({
                        "type": "response.reasoning_summary_text.delta",
                        "item_id": self.cur_item_id,
                        "output_index": self.output_index,
                        "summary_index": 0,
                        "delta": txt,
                    }))
            # signature_delta：跳过（Responses 协议无对应字段）

        elif event_type == "content_block_stop":
            if self.cur_item_kind == "message":
                self._stop_message_item(events)
            elif self.cur_item_kind == "function_call":
                self._stop_tool_item(events)
                self.cur_tool_namespace = None
            elif self.cur_item_kind == "reasoning":
                self._stop_reasoning_item(events)
            self.cur_item_kind = None

        elif event_type == "message_delta":
            self._usage_started = True
            # Delta fields are snapshots: valid values replace, never add;
            # missing, null and invalid values retain the last trusted counts.
            usage = data.get("usage")
            if not isinstance(usage, dict):
                usage = {}
            self._absorb_token_counts(usage)
            # 流式场景 message_delta.usage 目前观察到的结构不含 thinking 明细，
            # 防御性读取：真实有值时自然带出，无值维持 0（不臆造）。
            self.usage_reasoning = _extract_reasoning_tokens(usage) or self.usage_reasoning
            stop_reason = (data.get("delta") or {}).get("stop_reason")
            if stop_reason is not None:
                self.final_stop_reason = stop_reason

        elif event_type == "message_stop":
            try:
                state = map_anthropic_terminal(self.final_stop_reason)
            except TranslationError as exc:
                self._emit_failed(events, exc)
            else:
                if state.status == TerminalStatus.COMPLETED:
                    self._emit_completed(events)
                elif state.status == TerminalStatus.INCOMPLETE:
                    self._emit_incomplete(events)
                else:
                    self._emit_failed(events, TranslationError(
                        f"Anthropic stream ended: {state.reason}", source_type="anthropic",
                        reason=state.reason))

        elif event_type == "error":
            self._emit_failed(events, classify_upstream_error(data.get("error")))

        elif event_type == "ping":
            pass                                 # Responses 无 ping，显式 allowlist

        else:
            raise TranslationError(f"unknown Anthropic stream event: {event_type!r}",
                                   source_type="anthropic", reason=f"unknown:{event_type}")

        return events

    def finalize(self) -> list:
        """无 message_stop 的 EOF 必须 response.failed。"""
        events: list = []
        if self.completed or self.failed:
            return events
        self._ensure_created(events)
        self._emit_failed(events, TranslationError(
            "Anthropic stream ended before message_stop", source_type="anthropic",
            reason="unexpected_eof"))
        return events

    def usage_tuple(self) -> tuple[int, int, int]:
        """统一 usage 读取接口：返回 (usage_in, usage_out, usage_reasoning)。

        供 server.py access 日志统一调用，避免按 adapter 类型分别取不同命名的属性。
        """
        return (self.usage_in, self.usage_out, self.usage_reasoning)

    def terminal_state(self) -> TerminalState:
        """统一终态读取接口（server.py 流式成功路径调用）。

        failed 对应 response.failed；completed 覆盖 completed/incomplete，终态
        reason 依 final_stop_reason 映射，缺省 end_turn。未终态保持 OPEN。
        """
        if self.failed:
            return TerminalState(TerminalStatus.FAILED, "upstream_error")
        if self.completed:
            reason = self.final_stop_reason or "end_turn"
            try:
                return map_anthropic_terminal(reason)
            except TranslationError:
                return TerminalState(TerminalStatus.FAILED, "upstream_error")
        return TerminalState(TerminalStatus.OPEN, "")

    # ---- message item ----

    def _start_message_item(self, events: list) -> None:
        self.output_index += 1
        self.cur_item_kind = "message"
        self.cur_item_id = gen_message_id()
        self.cur_text_buf = ""
        events.append(self._emit({
            "type": "response.output_item.added",
            "output_index": self.output_index,
            "item": {
                "id": self.cur_item_id,
                "type": "message",
                "status": "in_progress",
                "role": "assistant",
                "content": [],
            },
        }))
        events.append(self._emit({
            "type": "response.content_part.added",
            "item_id": self.cur_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": [], "logprobs": []},
        }))

    def _stop_message_item(self, events: list) -> None:
        text = self.cur_text_buf
        events.append(self._emit({
            "type": "response.output_text.done",
            "item_id": self.cur_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "text": text,
            "logprobs": [],
        }))
        part = {"type": "output_text", "text": text, "annotations": [], "logprobs": []}
        events.append(self._emit({
            "type": "response.content_part.done",
            "item_id": self.cur_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "part": part,
        }))
        item = {
            "id": self.cur_item_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [part],
        }
        events.append(self._emit({
            "type": "response.output_item.done",
            "output_index": self.output_index,
            "item": item,
        }))
        self.completed_items.append(item)

    # ---- reasoning item ----

    def _start_reasoning_item(self, events: list) -> None:
        self.output_index += 1
        self.cur_item_kind = "reasoning"
        self.cur_item_id = gen_reasoning_id()
        self.cur_reasoning_summary_buf = ""
        events.append(self._emit({
            "type": "response.output_item.added",
            "output_index": self.output_index,
            "item": {
                "id": self.cur_item_id,
                "type": "reasoning",
                "status": "in_progress",
                "summary": [],
            },
        }))

    def _stop_reasoning_item(self, events: list) -> None:
        buf = self.cur_reasoning_summary_buf
        if buf:
            events.append(self._emit({
                "type": "response.reasoning_summary_part.done",
                "item_id": self.cur_item_id,
                "output_index": self.output_index,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": buf},
            }))
        summary = [{"type": "summary_text", "text": buf}] if buf else []
        item = {
            "id": self.cur_item_id,
            "type": "reasoning",
            "status": "completed",
            "summary": summary,
        }
        events.append(self._emit({
            "type": "response.output_item.done",
            "output_index": self.output_index,
            "item": item,
        }))
        self.completed_items.append(item)

    # ---- function_call item ----

    def _start_tool_item(self, events: list, cb: dict) -> None:
        self.output_index += 1
        self.cur_item_kind = "function_call"
        self.cur_item_id = gen_item_id()
        self.cur_call_id = cb.get("id") or gen_call_id()
        alias = cb.get("name", "")
        pair = self._pair_by_alias.get(alias)
        # 命名空间工具在 Responses 侧要拆成 name=<子工具> + namespace=<分组>；
        # 只写裸名或只写 "ns.name" 都会被 Codex 判成 unsupported call（2026-11-26 实测）。
        self.cur_tool_name = pair[1] if pair else alias
        self.cur_tool_namespace = pair[0] if pair else None
        self.cur_args_buf = ""
        item = {
            "id": self.cur_item_id,
            "type": "function_call",
            "status": "in_progress",
            "call_id": self.cur_call_id,
            "name": self.cur_tool_name,
            "arguments": "",
        }
        if self.cur_tool_namespace:
            item["namespace"] = self.cur_tool_namespace
        events.append(self._emit({
            "type": "response.output_item.added",
            "output_index": self.output_index,
            "item": item,
        }))

    def _stop_tool_item(self, events: list) -> None:
        args = self.cur_args_buf if self.cur_args_buf else "{}"
        events.append(self._emit({
            "type": "response.function_call_arguments.done",
            "item_id": self.cur_item_id,
            "name": self.cur_tool_name,
            "output_index": self.output_index,
            "arguments": args,
        }))
        item = {
            "id": self.cur_item_id,
            "type": "function_call",
            "status": "completed",
            "call_id": self.cur_call_id,
            "name": self.cur_tool_name,
            "arguments": args,
        }
        if getattr(self, "cur_tool_namespace", None):
            item["namespace"] = self.cur_tool_namespace
        events.append(self._emit({
            "type": "response.output_item.done",
            "output_index": self.output_index,
            "item": item,
        }))
        self.completed_items.append(item)

    # ---- 收尾 ----

    def _emit_completed(self, events: list) -> None:
        if self.completed or self.failed:
            return
        events.append(self._emit({
            "type": "response.completed",
            "response": self._skeleton("completed", "default",
                                       with_completed_at=True, with_usage=True),
        }))
        self.completed = True

    def _emit_incomplete(self, events: list) -> None:
        if self.completed or self.failed:
            return
        response = self._skeleton("incomplete", "default", with_usage=True)
        response["incomplete_details"] = {"reason": "max_output_tokens"}
        events.append(self._emit({"type": "response.incomplete", "response": response}))
        self.completed = True

    def _emit_failed(self, events: list, error: TranslationError) -> None:
        if self.completed or self.failed:
            return
        response = self._skeleton("failed", "default", with_usage=True)
        response["error"] = {"type": error.error_type or "server_error",
                             "code": error.error_code, "message": str(error)}
        events.append(self._emit({"type": "response.failed", "response": response}))
        self.failed = True


# ############################################################################
# §3 Anthropic → Responses（新组合，anthropic 请求 → responses 上游）
#
# 复用 §1 的辅助（truncate_tool_name /
# anthropic_image_to_data_url），产出 Responses 扁平结构。响应侧把 Responses
# 响应/事件还原为 Anthropic 格式，工具名经 ctx["tool_name_mapping"] 还原。
# ############################################################################

# thinking.signature 借用前缀：resp:<base64 encrypted_content>。
# 借用理由：客户端把 signature 视为不透明值回传，是唯一保证 encrypted_content
# 能随历史回到代理的载体；前缀用于与真 Anthropic 签名区分，防止跨协议泄漏。
_RESPONSES_REASONING_SIG_PREFIX = "resp:"

# ============================================================================
# 辅助：messages → Responses input items（§3，方向与 _input_to_messages 相反）
# ============================================================================

def _messages_to_input(messages, tool_name_mapping: dict) -> list:
    """Anthropic messages → Responses input items 数组。

    - user 文本/图片 → message(role=user, content=[input_text|input_image])
    - assistant 文本 → message(role=assistant, content=[output_text])
    - assistant tool_use → function_call item（name 经 tool_name_mapping 截断映射）
    - user tool_result → function_call_output item
    """
    items: list = []
    for msg_index, msg in enumerate(messages or [], start=1):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")

        if role == "system":
            # Phase 2 前提验证（2026-11-06 上游实测）：Responses input 接受
            # role=system 的 message item 且内容可达；按消息顺序原样透传，
            # 不并入 instructions（保留位置语义，E3b 实测 mid-conversation
            # system 生效）。
            if isinstance(content, str):
                if content:
                    items.append({
                        "type": "message", "role": "system",
                        "content": [{"type": "input_text", "text": content}],
                    })
                continue
            sys_parts = []
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text":
                    sys_parts.append({"type": "input_text", "text": block.get("text", "")})
                else:
                    _rl.warning("unsupported_system_block_a2r", logger,
                                "unsupported system content block dropped (a2r): %r", bt)
            if sys_parts:
                items.append({"type": "message", "role": "system", "content": sys_parts})
            continue

        if role == "user":
            if isinstance(content, str):
                if content:
                    items.append({
                        "type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": content}],
                    })
                continue
            normal_parts = []          # 文本/图片 → 一条 user message
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text":
                    normal_parts.append({"type": "input_text", "text": block.get("text", "")})
                elif bt == "image":
                    url = anthropic_image_to_data_url(block.get("source"))
                    if url is not None:
                        normal_parts.append({"type": "input_image", "image_url": url})
                    else:
                        _rl.warning("unsupported_image_source_a2r", logger,
                                    "unsupported image source dropped (a2r)")
                elif bt == "tool_result":
                    inner = block.get("content")
                    if isinstance(inner, str):
                        out = inner
                    elif isinstance(inner, list):
                        texts = [b.get("text", "") for b in inner
                                 if isinstance(b, dict) and b.get("type") == "text"]
                        out = "\n".join(texts) if texts else json.dumps(inner, ensure_ascii=False)
                    else:
                        out = "" if inner is None else json.dumps(inner, ensure_ascii=False)
                    items.append({
                        "type": "function_call_output",
                        "call_id": block.get("tool_use_id", ""),
                        "output": out,
                    })
                else:
                    _rl.warning("unsupported_user_block_a2r", logger,
                                "unsupported user content block dropped (a2r): %r", bt)
            if normal_parts:
                items.append({"type": "message", "role": "user", "content": normal_parts})

        elif role == "assistant":
            if isinstance(content, str):
                if content:
                    items.append({
                        "type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": content}],
                    })
                continue
            text_parts = []
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text":
                    text_parts.append({"type": "output_text", "text": block.get("text", "")})
                elif bt == "tool_use":
                    original = block.get("name", "")
                    truncated = truncate_tool_name(original)
                    if truncated != original:
                        tool_name_mapping[truncated] = original
                    items.append({
                        "type": "function_call",
                        "call_id": block.get("id", ""),
                        "name": truncated,
                        "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                    })
                elif bt == "thinking":
                    sig = block.get("signature") or ""
                    # resp: 前缀 = 代理上轮藏入的 encrypted_content，还原回传；
                    # 其他签名（真 Anthropic）在上游无对应验签语义，维持丢弃。
                    if sig.startswith(_RESPONSES_REASONING_SIG_PREFIX):
                        enc = sig[len(_RESPONSES_REASONING_SIG_PREFIX):]
                        if enc:
                            items.append({
                                "type": "reasoning",
                                "summary": [],
                                "encrypted_content": enc,
                            })
                        else:
                            logger.debug("empty resp: thinking signature dropped (a2r)")
                    else:
                        logger.debug("thinking block dropped in assistant message (a2r)")
                elif bt == "redacted_thinking":
                    logger.debug("redacted_thinking block dropped in assistant message (a2r)")
                else:
                    _rl.warning("unsupported_assistant_block_a2r", logger,
                                "unsupported assistant content block dropped (a2r): %r", bt)
            if text_parts:
                items.append({"type": "message", "role": "assistant", "content": text_parts})
        else:
            # 定位日志回收（2026-11-06）：system 已透传，此告警只服务真正未知
            # role。保留 role 与体量，不再 dump 内容前缀（避免日志噪音/隐私面）。
            if isinstance(content, str):
                chars = len(content)
            elif isinstance(content, list):
                chars = sum(len(b.get("text", "")) for b in content
                            if isinstance(b, dict))
            else:
                chars = 0
            _rl.warning("unknown_role_dropped_a2r", logger,
                        "unknown message role dropped (a2r): index=%d role=%r chars=%d",
                        msg_index, role, chars)
    return items


def _a2r_translate_tool_choice(tc):
    """Anthropic tool_choice → Responses tool_choice。未知形态保守 'auto'。"""
    if not isinstance(tc, dict):
        return "auto"
    t = tc.get("type")
    if t == "auto":
        return "auto"
    if t == "any":
        return "required"
    if t == "none":
        return "none"
    if t == "tool":
        return {"type": "function", "name": truncate_tool_name(tc.get("name", ""))}
    return "auto"


# ============================================================================
# 模块 A''：请求转换 Anthropic → Responses（§3.1）
# ============================================================================

def anthropic_to_responses_request(body: dict, reasoning_fields: "dict | None" = None,
                                    tool_strict: bool = False):
    """Anthropic /v1/messages body → (responses_body, ctx)。

    ctx = {"tool_name_mapping": dict[str,str], "request_model": str}
    白名单：只转换列出字段，其余丢弃。
    reasoning_fields：调用方（server.py）用 core.reasoning 已经 decode→align→encode 好的
    reasoning 字段片段（ResponsesReasoningCodec.encode 产出，即 reasoning.effort），
    本函数只负责 merge，不再自己算强度。非 reasoning 模型场景由调用方传 None/{} 实现。
    tool_strict：supply 级工具 strict 策略（server.py 的 ToolStrictStore 决定）。
    False（缺省）＝出站写 strict:false，阻止上游对 optional schema 的静默严格化
    （2026-11-06 sol 实测：省略 strict 时上游把 required 扩成全字段，模型填齐
    isolation 等 optional 参数）。True ＝显式严格模式（schema 须已 strict 兼容，
    上游不兼容会 400，属诚实拒绝）。源工具自身显式声明的 strict 始终优先。
    """
    responses_body: dict = {}
    ctx = {"tool_name_mapping": {}, "request_model": ""}

    # model 透传（会被主流程覆盖成 target_model）
    if "model" in body:
        responses_body["model"] = body["model"]
        ctx["request_model"] = body["model"]

    # system（字符串或 block 数组）→ instructions（纯字符串）
    system = body.get("system")
    if isinstance(system, str):
        if system:
            responses_body["instructions"] = system
    elif isinstance(system, list):
        text_parts = [b.get("text", "") for b in system
                      if isinstance(b, dict) and b.get("type") == "text"]
        if text_parts:
            responses_body["instructions"] = "\n".join(text_parts)

    # messages → input items（工具名映射在此收集）
    tool_name_mapping: dict = {}
    responses_body["input"] = _messages_to_input(body.get("messages"), tool_name_mapping)

    # max_tokens → max_output_tokens
    if "max_tokens" in body:
        responses_body["max_output_tokens"] = body["max_tokens"]

    # reasoning 字段（已由调用方算好，本函数只 merge）
    _merge_reasoning_fields(responses_body, reasoning_fields)

    # tools → Responses 扁平 function（复用 §1 _translate_tools 拿 mapping，再摊平）
    if body.get("tools"):
        openai_tools, tmap = _translate_tools(body["tools"])
        flat = []
        for t in openai_tools:
            fn = t.get("function") or {}
            flat_tool = {
                "type": "function",
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
            }
            # Responses 缺省 strict 行为实测（2026-11-06 sol）：省略时上游按严格
            # 模式规范化 schema，模型会自行填齐 optional 字段（如 Agent isolation）。
            # supply 级策略由调用方传入（tool_strict）；源工具显式声明优先。
            if "strict" in fn:
                flat_tool["strict"] = bool(fn["strict"])
            else:
                flat_tool["strict"] = bool(tool_strict)
            flat.append(flat_tool)
        responses_body["tools"] = flat
        # 合并 tools 侧的截断映射（tool_use item 侧的已在 _messages_to_input 收集）
        tool_name_mapping.update(tmap)

    # tool_choice 四态
    if "tool_choice" in body:
        responses_body["tool_choice"] = _a2r_translate_tool_choice(body["tool_choice"])

    # encrypted reasoning 回传：索取加密块，响应侧藏入 thinking.signature，
    # 客户端回显历史时代理再还原（2026-11-06 上游实测闭环）。
    responses_body["include"] = ["reasoning.encrypted_content"]

    # stop_sequences 丢弃（Responses 无对应字段）
    if "stop_sequences" in body:
        logger.debug("stop_sequences dropped (a2r): Responses 无对应字段")

    # temperature / top_p / stream 同名透传
    if "temperature" in body:
        responses_body["temperature"] = body["temperature"]
    if "top_p" in body:
        responses_body["top_p"] = body["top_p"]
    if "stream" in body:
        responses_body["stream"] = body["stream"]

    ctx["tool_name_mapping"] = tool_name_mapping
    return responses_body, ctx


# ============================================================================
# 模块 B''：非流式响应转换 Responses → Anthropic（§3.1）
# ============================================================================

def _extract_reasoning_thinking_text(item: dict) -> str:
    """从 Responses reasoning item 提取 thinking 文本（①b reasoning→thinking 回传）。

    双通道兼容（以 glm 真实样本为准 + openai 官方结构）：
    - glm 通道：item.content[] 中 type=="reasoning_text" 的 text
    - openai 官方通道：item.summary[] 中 type=="summary_text" 的 text
    多 part 用 "\\n\\n" 连接。
    已知限制：anthropic thinking block 的 signature 在转换侧无来源
    （正向丢 signature_delta），故不产出 signature 字段。
    """
    parts: list = []
    for part in item.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "reasoning_text":
            t = part.get("text") or ""
            if t:
                parts.append(t)
    for part in item.get("summary") or []:
        if isinstance(part, dict) and part.get("type") == "summary_text":
            t = part.get("text") or ""
            if t:
                parts.append(t)
    return "\n\n".join(parts)


def responses_to_anthropic_response(resp: dict, ctx: dict = None) -> dict:
    """Responses 非流式响应 → Anthropic 响应；失败终态绝不伪装成功。"""
    if not isinstance(resp, dict):
        raise TranslationError("Responses response must be an object", path="$",
                               source_type="responses", reason="malformed_response")
    # 部分兼容网关省略 status；具备合法 output 时视为 completed。
    status = resp.get("status", "completed")
    state = map_responses_terminal(
        status, (resp.get("incomplete_details") or {}).get("reason"))
    if state.status == TerminalStatus.FAILED:
        err = resp.get("error") or {}
        classified = classify_upstream_error(err)
        classified.reason = state.reason
        if status == "incomplete" and not err:
            raise TranslationError(
                f"Responses response incomplete: {state.reason}", source_type="responses",
                reason=state.reason, http_status=classified.http_status,
                retry_class=classified.retry_class)
        raise classified
    output_value = resp.get("output")
    if not isinstance(output_value, list):
        raise TranslationError("Responses response.output must be an array", path="output",
                               source_type="responses", reason="malformed_response")
    ctx = ctx or {}
    tool_name_mapping = ctx.get("tool_name_mapping", {})
    request_model = ctx.get("request_model", "")

    content_blocks = []
    has_tool_use = False
    for item in resp.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        it = item.get("type")
        if it == "message":
            for part in item.get("content", []) or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    content_blocks.append({"type": "text", "text": part.get("text", "")})
        elif it == "function_call":
            has_tool_use = True
            raw_args = item.get("arguments", "") or "{}"
            try:
                parsed = json.loads(raw_args)
            except (ValueError, TypeError):
                parsed = {}
                _rl.warning("function_call_bad_json_r2a", logger,
                            "function_call arguments not valid JSON, downgraded to {} (r2a)")
            name = tool_name_mapping.get(item.get("name", ""), item.get("name", ""))  # 还原
            content_blocks.append({
                "type": "tool_use",
                "id": item.get("call_id") or gen_toolu_id(),
                "name": name,
                "input": parsed if isinstance(parsed, dict) else {},
            })
        elif it == "reasoning":
            # ①b：reasoning→thinking 回传（glm content 通道 + openai summary 通道）
            thinking = _extract_reasoning_thinking_text(item)
            enc = item.get("encrypted_content") or ""
            if thinking or enc:
                blk = {"type": "thinking", "thinking": thinking}
                if enc:
                    blk["signature"] = _RESPONSES_REASONING_SIG_PREFIX + enc
                content_blocks.append(blk)
        else:
            raise TranslationError(f"unknown Responses output item type: {it!r}", path="output[].type",
                                   source_type="responses", reason=f"unknown:{it}")

    if state.status == TerminalStatus.INCOMPLETE:
        stop_reason = "max_tokens"
    else:
        stop_reason = "tool_use" if has_tool_use else "end_turn"

    u = resp.get("usage") or {}
    anthropic_usage = {
        "input_tokens": u.get("input_tokens", 0) or 0,
        "output_tokens": u.get("output_tokens", 0) or 0,
    }
    cached = (u.get("input_tokens_details") or {}).get("cached_tokens")
    if cached:
        anthropic_usage["cache_read_input_tokens"] = cached
    _rt = _extract_reasoning_tokens(u)      # 读 output_tokens_details.reasoning_tokens
    if _rt:
        anthropic_usage["output_tokens_details"] = {"reasoning_tokens": _rt}

    return {
        "id": resp.get("id") or gen_msg_id(),
        "type": "message",
        "role": "assistant",
        "model": request_model,
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": anthropic_usage,
    }


# ============================================================================
# 模块 C''+D''：流式状态机 Responses 事件 → Anthropic 事件（§3.1）
# ============================================================================

class ResponsesToAnthropicStreamAdapter:
    """喂 Responses SSE 事件，产出 Anthropic 流式事件序列。

    用法：
        adapter = ResponsesToAnthropicStreamAdapter(ctx, model)
        for ev in adapter.feed(event_type, data):   # data 已 json.loads
            write(anthropic_sse_bytes(ev))
        for ev in adapter.finalize():                # 流意外结束补收尾
            write(anthropic_sse_bytes(ev))

    块索引管理（对齐 OpenAIToAnthropicStreamAdapter）：cur_index 从 -1 起，
    每开一个 block +1，单调递增；content_block_start/stop 配对。
    """

    def __init__(self, ctx: dict = None, model: str = ""):
        self.ctx = ctx or {}
        self.tool_name_mapping = self.ctx.get("tool_name_mapping", {})
        self.model = model or self.ctx.get("request_model", "")

        self.sent_message_start = False
        self.block_open = False
        self.cur_index = -1
        self.cur_type = None                          # "text" | "tool_use" | "thinking"
        self.final_stop_reason = None
        self.input_tokens = 0
        self.output_tokens = 0
        self.message_id = gen_msg_id()
        self._finalized = False
        self._completed = False
        self._failed = False
        self.usage_reasoning = 0
        self._blocks = _AnthropicStreamBlocks(self)
        self._tools = []
        self._tool_items = {}
        self._tool_indexes = {}
        self._pending_arguments = []
        self._anonymous_tool = None

        self._body_text_parts: list[str] = []
        self._body_stored_len = 0
        self._body_text_len = 0
        self._body_saw_tool_or_thinking = False

    def _accumulate_body_text(self, text) -> None:
        if not isinstance(text, str):
            return
        self._body_text_len += len(text)
        remaining = _BODY_TEXT_ACCUM_CAP - self._body_stored_len
        if remaining > 0:
            part = text[:remaining]
            if part:
                self._body_text_parts.append(part)
                self._body_stored_len += len(part)

    def body_text_state(self) -> tuple[str, int, bool]:
        return ("".join(self._body_text_parts), self._body_text_len,
                self._body_saw_tool_or_thinking)

    # ---- 事件构造 helper（复用 Anthropic 事件形态） ----

    def _message_start_event(self) -> dict:
        return {
            "type": "message_start",
            "message": {
                "id": self.message_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": self.model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {},          # message_start.usage 为空占位，completed 时经 message_delta 更新
            },
        }

    @staticmethod
    def _ping_event() -> dict:
        return {"type": "ping"}

    @staticmethod
    def _content_block_start_text(index: int) -> dict:
        return {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "text", "text": ""},
        }

    @staticmethod
    def _content_block_start_tool(index: int, tool_id: str, name: str) -> dict:
        return {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "tool_use", "id": tool_id, "name": name, "input": {}},
        }

    @staticmethod
    def _content_block_delta_text(index: int, text: str) -> dict:
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        }

    @staticmethod
    def _content_block_delta_input_json(index: int, partial_json: str) -> dict:
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": partial_json},
        }

    @staticmethod
    def _content_block_start_thinking(index: int) -> dict:
        # ①b：reasoning→thinking 回传。signature 无来源（正向丢 signature_delta），
        # 不产出 signature 字段——已知限制。
        return {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "thinking", "thinking": ""},
        }

    @staticmethod
    def _content_block_delta_thinking(index: int, thinking: str) -> dict:
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "thinking_delta", "thinking": thinking},
        }

    @staticmethod
    def _content_block_signature_delta(index: int, signature: str) -> dict:
        """thinking 封口 signature_delta：载体为 resp:<encrypted_content>。"""
        return {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "signature_delta", "signature": signature},
        }

    @staticmethod
    def _content_block_stop(index: int) -> dict:
        return {"type": "content_block_stop", "index": index}

    def _message_delta_event(self) -> dict:
        usage = {"output_tokens": self.output_tokens}
        if self.input_tokens > 0:
            usage["input_tokens"] = self.input_tokens
        return {
            "type": "message_delta",
            "delta": {
                "stop_reason": self.final_stop_reason or "end_turn",
                "stop_sequence": None,
            },
            "usage": usage,
        }

    @staticmethod
    def _message_stop_event() -> dict:
        return {"type": "message_stop"}

    def _ensure_message_start(self, events: list) -> None:
        if not self.sent_message_start:
            events.append(self._message_start_event())
            self.sent_message_start = True
            events.append(self._ping_event())

    # ---- 核心：feed ----

    @staticmethod
    def _association_error(message):
        return TranslationError(message, source_type="responses", reason="tool_association_error")

    def _tool_keys(self, data):
        item = data.get("item") or {}
        item_id = data.get("item_id")
        nested_id = item.get("id")
        if item_id and nested_id and item_id != nested_id:
            raise self._association_error("Conflicting Responses item_id and item.id")
        item_id = item_id or nested_id
        index = data.get("output_index")
        if item_id is not None and (not isinstance(item_id, str) or not item_id):
            raise self._association_error("Invalid Responses tool item_id")
        if index is not None and (type(index) is not int or index < 0):
            raise self._association_error("Invalid Responses tool output_index")
        return item_id, index

    def _lookup_tool(self, item_id, index):
        by_item = self._tool_items.get(item_id) if item_id is not None else None
        by_index = self._tool_indexes.get(index) if index is not None else None
        if by_item is not None and by_index is not None and by_item is not by_index:
            raise self._association_error("Responses item_id/output_index identify different tools")
        if ((item_id is not None and by_item is None)
                or (index is not None and by_index is None)):
            return None
        return by_item if by_item is not None else by_index

    def _add_tool(self, data):
        item = data.get("item") or {}
        item_id, index = self._tool_keys(data)
        by_item = self._tool_items.get(item_id) if item_id is not None else None
        by_index = self._tool_indexes.get(index) if index is not None else None
        if by_item is not None and by_index is not None and by_item is not by_index:
            raise self._association_error("Conflicting Responses added tool binding")
        tool = by_item if by_item is not None else by_index
        if tool is not None:
            if ((item_id is not None and tool["item_id"] not in (None, item_id))
                    or (index is not None and tool["output_index"] not in (None, index))):
                raise self._association_error("Responses tool binding has conflicting item/index")
            self._accept_late_tool_metadata(
                tool, item.get("call_id"), item.get("name"))
        else:
            if self._anonymous_tool is not None or (
                    item_id is None and index is None and self._tools):
                raise self._association_error("Unidentified Responses events cannot bind multiple tools")
            name = item.get("name", "")
            tool = self._blocks.add(
                "tool_use", id=item.get("call_id") or gen_toolu_id(),
                name=self.tool_name_mapping.get(name, name),
                source_id=item.get("call_id"), source_name=item.get("name"),
                item_id=None, output_index=None, arguments_done=False)
            self._tools.append(tool)
        if item_id is not None:
            tool["item_id"] = item_id
            self._tool_items[item_id] = tool
        if index is not None:
            tool["output_index"] = index
            self._tool_indexes[index] = tool
        self._resolve_arguments()

    def _accept_late_tool_metadata(self, tool, provided_id, provided_name):
        """Accept late call_id/name without rewriting an already-published block."""
        if provided_id:
            if not tool["source_id"]:
                tool["source_id"] = provided_id
                if tool["index"] is None:
                    tool["id"] = provided_id
            elif provided_id != tool["source_id"]:
                raise self._association_error("Responses tool has conflicting call IDs")
        if provided_name:
            if not tool["source_name"]:
                tool["source_name"] = provided_name
                if tool["index"] is None:
                    tool["name"] = self.tool_name_mapping.get(provided_name, provided_name)
            elif provided_name != tool["source_name"]:
                raise self._association_error("Responses tool has conflicting names")

    def _queue_arguments(self, data, kind):
        item_id, index = self._tool_keys(data)
        anonymous = item_id is None and index is None
        candidate = None
        if anonymous:
            if len(self._tools) != 1:
                raise self._association_error("Unidentified Responses arguments require one registered tool")
            candidate = self._tools[0]
            self._anonymous_tool = candidate
        else:
            candidate = self._lookup_tool(item_id, index)
        fragment = data.get("delta", "") if kind == "delta" else ""
        # Seal violations must fail even if an earlier unidentified event is waiting.
        if fragment and candidate is not None:
            sealed = candidate["arguments_done"] or candidate["done"]
            sealed = sealed or any(
                entry["kind"] != "delta"
                and (entry["candidate"] is candidate or
                     (entry["item_id"] is not None and entry["item_id"] == candidate["item_id"]) or
                     (entry["output_index"] is not None
                      and entry["output_index"] == candidate["output_index"]))
                for entry in self._pending_arguments)
            if sealed:
                raise self._association_error("Responses arguments delta arrived after tool/arguments done")
        gate = self._blocks.add("pending") if not anonymous and candidate is None else None
        item = (data.get("item") or {}) if kind == "item_done" else {}
        self._pending_arguments.append({
            "item_id": item_id, "output_index": index, "anonymous": anonymous,
            "candidate": candidate, "kind": kind, "fragment": fragment, "gate": gate,
            "call_id": item.get("call_id"), "name": item.get("name")})
        self._resolve_arguments()

    def _resolve_arguments(self, terminal=False):
        # An uncertain fragment is a barrier only for calls it could identify.
        # A fully identified first tool must still stream while another tool
        # waits for added. The output gates separately preserve block order.
        waiting = []
        for entry in self._pending_arguments:
            if entry["anonymous"]:
                if not terminal:
                    waiting.append(entry)
                    continue
                if len(self._tools) != 1:
                    raise self._association_error("Unidentified Responses arguments became ambiguous")
                tool = entry["candidate"]
            else:
                tool = self._lookup_tool(entry["item_id"], entry["output_index"])
                if tool is None:
                    if terminal:
                        raise self._association_error("Unbound Responses tool event at terminal")
                    waiting.append(entry)
                    continue
            if any(self._pending_could_identify(earlier, tool) for earlier in waiting):
                waiting.append(entry)
                continue
            kind, fragment = entry["kind"], entry["fragment"]
            if kind == "delta":
                if fragment:
                    if tool["arguments_done"] or tool["done"]:
                        raise self._association_error("Responses arguments delta arrived after tool/arguments done")
                    tool["fragments"].append(fragment)
            elif kind == "arguments_done":
                tool["arguments_done"] = True
            else:
                self._accept_late_tool_metadata(tool, entry["call_id"], entry["name"])
                tool["arguments_done"] = True
                tool["done"] = True
            if entry["gate"] is not None:
                self._blocks.bind_gate(entry["gate"], tool)
        self._pending_arguments = waiting

    @staticmethod
    def _pending_could_identify(entry, tool):
        if entry["anonymous"]:
            return entry["candidate"] is tool
        if (entry["item_id"] is not None and tool["item_id"] is not None
                and entry["item_id"] != tool["item_id"]):
            return False
        if (entry["output_index"] is not None and tool["output_index"] is not None
                and entry["output_index"] != tool["output_index"]):
            return False
        return True

    def feed(self, event_type: str, data: dict) -> list:
        try:
            return self._feed(event_type, data)
        except TranslationError as error:
            if error.reason != "tool_association_error":
                raise
            return self._emit_error(error)

    def _feed(self, event_type: str, data: dict) -> list:
        events: list = []
        if self._completed or self._failed:
            return events
        if not isinstance(data, dict):
            raise TranslationError("Responses SSE payload must be an object", source_type="responses",
                                   reason="malformed_stream")
        data = data or {}

        if event_type in ("response.created", "response.in_progress"):
            self._ensure_message_start(events)

        elif event_type == "keepalive":
            # 实测网关心跳帧：不带业务状态，不触发 message_start；
            # 只容忍该词表，其他未知事件仍 fail-fast。
            pass

        elif event_type == "response.output_item.added":
            item = data.get("item") or {}
            if isinstance(item, dict) and item.get("type") in ("function_call", "reasoning"):
                self._body_saw_tool_or_thinking = True
            self._ensure_message_start(events)
            it = item.get("type")
            if it == "message":
                # 开一个 text block（时机对齐正向：text 首个 delta 前开亦可，这里 added 时开）
                self._blocks.add("text")
            elif it == "function_call":
                self._add_tool(data)
            elif it == "reasoning":
                # ①b：开 thinking block（reasoning item 在 output 中位于 message 之前，
                # 对齐 anthropic 原生"thinking 在前"约定）
                self._blocks.add("thinking")

        elif event_type in ("response.reasoning_text.delta",           # glm 通道（实测词表）
                            "response.reasoning_summary_text.delta"):  # openai 官方通道
            self._body_saw_tool_or_thinking = True
            self._ensure_message_start(events)
            txt = data.get("delta", "")
            self._blocks.content("thinking", txt)

        elif event_type in ("response.reasoning_text.done",
                            "response.reasoning_summary_text.done"):
            block = self._blocks.last
            if block is not None and block["type"] == "thinking":
                block["done"] = True

        elif event_type == "response.output_text.delta":
            self._accumulate_body_text(data.get("delta"))
            self._ensure_message_start(events)
            txt = data.get("delta", "")
            self._blocks.content("text", txt)

        elif event_type == "response.function_call_arguments.delta":
            self._body_saw_tool_or_thinking = True
            self._queue_arguments(data, "delta")

        elif event_type == "response.function_call_arguments.done":
            self._body_saw_tool_or_thinking = True
            self._queue_arguments(data, "arguments_done")

        elif event_type == "response.output_item.done":
            done_item = data.get("item") or {}
            if done_item.get("type") in ("function_call", "reasoning"):
                self._body_saw_tool_or_thinking = True
            if done_item.get("type") == "function_call":
                self._queue_arguments(data, "item_done")
            elif done_item.get("type") == "reasoning":
                # 上游可能只在 done 帧携带 encrypted_content（added 帧缺失，
                # 2026-11-06 实测）：补记到当前 thinking 块，封口时发 signature_delta。
                enc = done_item.get("encrypted_content") or ""
                if enc:
                    blk = self._blocks.last
                    if blk is not None and blk["type"] == "thinking" and not blk.get("signature"):
                        blk["signature"] = _RESPONSES_REASONING_SIG_PREFIX + enc
                    # 无匹配 thinking 块时保守丢弃（非流态边界，无主可挂）。

        elif event_type in ("response.output_text.done",
                             "response.content_part.done",
                             "response.content_part.added"):
            pass                                      # delta 已累积内容，忽略

        elif event_type in ("response.completed", "response.incomplete"):
            resp = data.get("response") or {}
            status = resp.get("status") or event_type.removeprefix("response.")
            state = map_responses_terminal(
                status, (resp.get("incomplete_details") or {}).get("reason"))
            if state.status == TerminalStatus.FAILED:
                events.extend(self._emit_error(classify_upstream_error(resp.get("error") or {
                    "type": "server_error", "message": f"Responses ended: {state.reason}"})))
                return events
            u = resp.get("usage") or {}
            if u.get("input_tokens") is not None:
                self.input_tokens = u.get("input_tokens") or 0
            if u.get("output_tokens") is not None:
                self.output_tokens = u.get("output_tokens") or 0
            self.usage_reasoning = _extract_reasoning_tokens(u) or self.usage_reasoning
            if state.status == TerminalStatus.INCOMPLETE:
                self.final_stop_reason = "max_tokens"
            elif self.final_stop_reason is None:
                self.final_stop_reason = "tool_use" if self._tools else "end_turn"
            events.extend(self._emit_finish())

        elif event_type in ("response.failed", "error"):
            container = data.get("response") or data
            events.extend(self._emit_error(classify_upstream_error(container.get("error") or container)))

        elif event_type not in {
                "response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
                "response.function_call_arguments.done", "response.content_part.added",
                "response.content_part.done", "response.output_item.done",
                "response.output_text.done", "response.reasoning_text.done",
                "response.reasoning_summary_text.done"}:
            raise TranslationError(f"unknown Responses stream event: {event_type!r}",
                                   source_type="responses", reason=f"unknown:{event_type}")

        self._blocks.drain(events)
        return events

    def _emit_error(self, error: TranslationError) -> list:
        if self._completed or self._failed:
            return []
        self._failed = True
        # P1 观测：a2r 流内上游 failed/error 过去只透传 error 事件，真实
        # error.type/message 未落日志，导致 terminal_reason=upstream_error 无详情。
        # 仅打 warning，不改变客户端事件与终态语义。
        logger.warning(
            "upstream stream failed (a2r): type=%r code=%r reason=%r message=%r",
            error.error_type, error.error_code, error.reason, str(error)[:1000])
        self._blocks.clear()
        self._pending_arguments.clear()
        return [{
            "type": "error",
            "error": {
                "type": "invalid_request_error" if error.http_status < 500 else "api_error",
                "message": str(error),
            },
        }]

    def _emit_finish(self) -> list:
        events: list = []
        if self._completed or self._failed:
            return events
        self._resolve_arguments(terminal=True)
        self._ensure_message_start(events)
        self._blocks.finish(events)
        events.append(self._message_delta_event())
        events.append(self._message_stop_event())
        self._completed = True
        return events

    def finalize(self) -> list:
        """流意外结束补收尾。幂等。"""
        if self._finalized:
            return []
        self._finalized = True
        if self._completed or self._failed:
            return []
        return self._emit_error(TranslationError(
            "Responses stream ended before a terminal event", source_type="responses",
            reason="unexpected_eof"))

    def usage_tuple(self) -> tuple[int, int, int]:
        """统一 usage 读取接口：返回 (usage_in, usage_out, usage_reasoning)。

        供 server.py access 日志统一调用，避免按 adapter 类型分别取不同命名的属性。
        """
        return (self.input_tokens, self.output_tokens, self.usage_reasoning)

    def terminal_state(self) -> TerminalState:
        """统一终态读取接口（server.py 流式成功路径调用）。

        _failed 表示已发出 error；_completed 表示已发出 message_stop，终态
        reason 依 final_stop_reason 映射，缺省 end_turn。未终态保持 OPEN。
        """
        if self._failed:
            return TerminalState(TerminalStatus.FAILED, "upstream_error")
        if self._completed:
            reason = self.final_stop_reason or "end_turn"
            try:
                return map_anthropic_terminal(reason)
            except TranslationError:
                return TerminalState(TerminalStatus.FAILED, "upstream_error")
        return TerminalState(TerminalStatus.OPEN, "")
