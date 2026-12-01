"""Report the size of the model context for the current turn.

The report is counts only. It does not quote messages, tool output, or secrets.
Compaction uses the same character count.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
from typing_extensions import Annotated

# One estimated token is four characters. This is not a provider count.
CHARS_PER_TOKEN = 4
# Compact when the system prompt plus the stored session is over this estimate.
TOKEN_BUDGET = 80_000
# Keep this many of the latest user and assistant messages verbatim.
KEEP_RECENT = 8
# A tool result the model is about to see is cut at this many characters.
TOOL_RESULT_CAP = 32_000
TOOL_RESULT_HEAD = 8_000
TOOL_RESULT_TAIL = 8_000
# The summarizer reads at most this many estimated tokens of the old tail.
SUMMARIZER_TOKEN_BUDGET = 40_000
SUMMARY_TIMEOUT_SECONDS = 60
# Persisted context files larger than this are not written.
CONTEXT_FILE_MAX_BYTES = 1 << 20
REPORT_MAX_CHARS = 2048

SUMMARY_KIND = "summary"
TOOL_CUT_NOTE = "\n[middle of this tool result was cut]\n"
# additional_kwargs key that marks the single summary message.
SUMMARY_KWARG = "cast_context"

_system_prompt: ContextVar[str] = ContextVar("cast_system_prompt", default="")


def set_system_prompt(text: str) -> None:
    """Remember the prompt for a context_size call on this task."""
    _system_prompt.set(text or "")


def current_system_prompt() -> str:
    return _system_prompt.get()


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
    (characters divided by 4), the budget, a summary size when an earlier
    part of the conversation was compacted, the previous model call's input
    token count when the provider sent one, the largest message's role and
    size, and the system prompt size. Oversized tool results are counted
    in their cut form. The report does not quote the conversation and does
    not include its own result.
    """
    messages = []
    if isinstance(state, dict):
        messages = state.get("messages") or []
    return render_report(list(messages), current_system_prompt())
