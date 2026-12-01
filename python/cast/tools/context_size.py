"""Report the size of the model context for the current turn.

The report is counts only. It does not quote messages, tool output, or secrets.
Compaction uses the same character count. The budget is half of a listed
model window, or TOKEN_BUDGET when the model is not listed.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
from typing_extensions import Annotated

from .context_windows import budget_for_model, window_for_model

# One estimated token is four characters. This is not a provider count.
CHARS_PER_TOKEN = 4
# Estimated tokens when the selected model has no listed window.
TOKEN_BUDGET = 80_000
# Keep this many of the latest user and assistant messages verbatim.
KEEP_RECENT = 8
# A tool result the model is about to see is cut at this many characters.
TOOL_RESULT_CAP = 32_000
TOOL_RESULT_HEAD = 8_000
TOOL_RESULT_TAIL = 8_000
# The summarizer reads at most this many estimated tokens of the old tail.
SUMMARIZER_TOKEN_BUDGET = 40_000
# One compaction may call the summarizer this many times. The passes are
# stored as one summary. Read at call time so tests can stand in a smaller cap.
SUMMARY_PASSES = 3
SUMMARY_TIMEOUT_SECONDS = 60
# Persisted context files larger than this are not written.
# 4 MB holds half of a 1,000,000 token window, counted as characters divided
# by 4, plus the JSON wrapper. It stays under the replace-machine copy cap.
CONTEXT_FILE_MAX_BYTES = 4 << 20
REPORT_MAX_CHARS = 2048

SUMMARY_KIND = "summary"
TOOL_CUT_NOTE = "\n[middle of this tool result was cut]\n"
# additional_kwargs key that marks the single summary message.
SUMMARY_KWARG = "cast_context"

_system_prompt: ContextVar[str] = ContextVar("cast_system_prompt", default="")
_model_id: ContextVar[str] = ContextVar("cast_model_id", default="")


def set_system_prompt(text: str) -> None:
    """Remember the prompt for a context_size call on this task."""
    _system_prompt.set(text or "")


def current_system_prompt() -> str:
    return _system_prompt.get()


def set_model_id(model_id: Optional[str]) -> None:
    """Remember the selected model for a context_size call on this task."""
    _model_id.set(model_id if isinstance(model_id, str) else "")


def current_model_id() -> str:
    return _model_id.get()


def current_window() -> Optional[int]:
    """Listed window for the model remembered on this task."""
    return window_for_model(current_model_id())


def current_token_budget() -> int:
    """Half of the listed window, or TOKEN_BUDGET. Read at call time."""
    return budget_for_model(current_model_id(), TOKEN_BUDGET)


def char_budget(token_budget: int = TOKEN_BUDGET) -> int:
    return token_budget * CHARS_PER_TOKEN


def half_budget(token_budget: int = TOKEN_BUDGET) -> int:
    return char_budget(token_budget) // 2


def message_text(message: Any) -> str:
    """Visible text of one message. Non-text blocks are not counted."""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def message_role(message: Any) -> str:
    if is_summary(message):
        return "summary"
    kind = getattr(message, "type", None)
    if kind == "human":
        return "user"
    if kind == "ai":
        return "assistant"
    if kind == "tool":
        return "tool"
    return "message"


def is_tool_message(message: Any) -> bool:
    return isinstance(message, ToolMessage) or getattr(message, "type", None) == "tool"


def is_summary(message: Any) -> bool:
    kwargs = getattr(message, "additional_kwargs", None) or {}
    return isinstance(kwargs, dict) and kwargs.get(SUMMARY_KWARG) == SUMMARY_KIND


def usage_metadata(message: Any) -> Optional[dict]:
    """Provider usage on one message, or None when input tokens are absent."""
    raw = getattr(message, "usage_metadata", None)
    if raw is None:
        return None
    if isinstance(raw, dict):
        data = raw
    else:
        data = {}
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = getattr(raw, key, None)
            if isinstance(value, int) and not isinstance(value, bool):
                data[key] = value
    cleaned = {}
    for key, value in data.items():
        if isinstance(value, int) and not isinstance(value, bool):
            cleaned[key] = value
    if "input_tokens" not in cleaned:
        return None
    return cleaned


def last_input_tokens(messages: list) -> Optional[int]:
    """Input tokens from the latest assistant message that recorded them."""
    for message in reversed(messages):
        if message_role(message) != "assistant":
            continue
        usage = usage_metadata(message)
        if usage is not None:
            return usage["input_tokens"]
    return None


def list_characters(messages: list) -> int:
    return sum(len(message_text(message)) for message in messages)


def estimate_tokens(messages: list, system_prompt: str = "") -> int:
    return (len(system_prompt or "") + list_characters(messages)) // CHARS_PER_TOKEN


def over_budget(messages: list, system_prompt: str = "", token_budget: int = TOKEN_BUDGET) -> bool:
    return (len(system_prompt or "") + list_characters(messages)) > char_budget(token_budget)


def trim_tool_message(message: Any) -> tuple[Any, bool]:
    """Cut one oversized tool result. Other messages are returned unchanged."""
    if not is_tool_message(message):
        return message, False
    body = message_text(message)
    if len(body) <= TOOL_RESULT_CAP:
        return message, False
    shortened = body[:TOOL_RESULT_HEAD] + TOOL_CUT_NOTE + body[-TOOL_RESULT_TAIL:]
    name = getattr(message, "name", None)
    tool_call_id = getattr(message, "tool_call_id", "") or ""
    replacement = ToolMessage(
        content=shortened,
        tool_call_id=tool_call_id,
        name=name,
        id=getattr(message, "id", None),
    )
    return replacement, True


def trim_tool_messages(messages: list) -> tuple[list, int]:
    """Return a copy with oversized tool results cut, and how many were cut."""
    trimmed = []
    cut = 0
    for message in messages:
        replacement, did_cut = trim_tool_message(message)
        trimmed.append(replacement)
        if did_cut:
            cut += 1
    return trimmed, cut


def trim_tool_hook(state: Any) -> dict:
    """Model input for this call. The stored message list is not replaced.

    create_react_agent requires llm_input_messages or messages from this hook.
    Returning llm_input_messages leaves the graph state intact, so tool-call
    ids stay paired. This does not summarize.
    """
    messages = []
    if isinstance(state, dict):
        messages = state.get("messages") or []
    trimmed, _cut = trim_tool_messages(list(messages))
    return {"llm_input_messages": trimmed}


def render_report(
    messages: list,
    system_prompt: str = "",
    *,
    token_budget: int = TOKEN_BUDGET,
    window: Optional[int] = None,
) -> str:
    """Plain-text size report. Message bodies are not included."""
    visible, cut = trim_tool_messages(list(messages or []))
    characters = list_characters(visible)
    estimate = characters // CHARS_PER_TOKEN
    lines = [
        "Context for this turn",
        f"messages: {len(visible)}",
        f"characters: {characters}",
        f"estimate: about {estimate} tokens (characters divided by 4)",
        f"budget: {token_budget} tokens",
    ]
    if isinstance(window, int) and not isinstance(window, bool) and window >= 2:
        lines.append(f"window: {window} tokens")
    summary = next((message for message in visible if is_summary(message)), None)
    if summary is not None:
        lines.append(f"summary: {len(message_text(summary))} characters")
        lines.append(f"verbatim_messages: {len(visible) - 1}")
    input_tokens = last_input_tokens(visible)
    if input_tokens is not None:
        lines.append(f"last_model_input_tokens: {input_tokens}")
    if visible:
        largest = max(visible, key=lambda message: len(message_text(message)))
        lines.append(
            f"largest: {message_role(largest)}, {len(message_text(largest))} characters"
        )
    lines.append(f"system_prompt: {len(system_prompt or '')} characters")
    if cut:
        lines.append(f"tool_results_cut: {cut}")
    lines.append("This report does not include its own result.")
    text = "\n".join(lines)
    if len(text) > REPORT_MAX_CHARS:
        text = text[:REPORT_MAX_CHARS]
    return text


@tool("context_size")
def context_size(state: Annotated[dict, InjectedState]) -> str:
    """Report the size of the model context for this turn.

    Takes no arguments. Returns counts for the messages already in this turn:
    how many there are, how many characters they hold, an estimate in tokens
    (characters divided by 4), the budget for the selected model, a summary
    size when an earlier part of the conversation was compacted, the previous
    model call's input token count when the provider sent one, the largest
    message's role and size, and the system prompt size. The budget is half
    of the model's context window when that window is listed, and 80,000
    estimated tokens otherwise. Oversized tool results are counted in their
    cut form. The report does not quote the conversation and does not include
    its own result.
    """
    messages = []
    if isinstance(state, dict):
        messages = state.get("messages") or []
    return render_report(
        list(messages),
        current_system_prompt(),
        token_budget=current_token_budget(),
        window=current_window(),
    )
