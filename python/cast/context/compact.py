"""Keep one session's model context inside a character budget.

The visible chat is not this list. The list is what the model sees on the
next turn: one summary of the older tail, then the latest messages verbatim.
A long tail is summarized in a few passes and stored as that one summary.
A failed summary drops the oldest messages instead. Tool results are trimmed
separately, inside the turn, and are not stored here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from ..memory.filter import scrub_notes_text
from ..tools.context_size import (
    CONTEXT_FILE_MAX_BYTES,
    KEEP_RECENT,
    SUMMARIZER_TOKEN_BUDGET,
    SUMMARY_KIND,
    SUMMARY_KWARG,
    SUMMARY_PASSES,
    SUMMARY_TIMEOUT_SECONDS,
    TOKEN_BUDGET,
    char_budget,
    current_model_id,
    half_budget,
    is_summary,
    list_characters,
    message_role,
    message_text,
    over_budget,
    usage_metadata,
)
from ..tools.context_windows import budget_for_model

DROP_MARKER = "Earlier turns were removed and a summary could not be made."
OMITTED_NOTE = "The oldest part was not included in this summary."

SUMMARY_INSTRUCTIONS = """Summarize the earlier conversation for the assistant that will continue it.
The reader has not seen these turns. Be concise.
Cover:
- the current task
- decisions
- constraints
- file names and other identifiers
- open work

Write plain text. Do not quote secrets, tokens, or passwords.
"""


def summary_message(text: str) -> HumanMessage:
    return HumanMessage(
        content=text,
        additional_kwargs={SUMMARY_KWARG: SUMMARY_KIND},
    )


def _marker() -> HumanMessage:
    return summary_message(DROP_MARKER)


def _fits(messages: list, system_prompt: str, token_budget: int) -> bool:
    return not over_budget(messages, system_prompt, token_budget)


def split_tail(
    messages: list,
    system_prompt: str,
    *,
    token_budget: Optional[int] = None,
    keep_recent: Optional[int] = None,
) -> tuple[list, list]:
    """Return (old, recent). recent is kept verbatim and always includes the last message."""
    if token_budget is None:
        token_budget = TOKEN_BUDGET
    if keep_recent is None:
        keep_recent = KEEP_RECENT
    if not messages:
        return [], []
    keep = max(1, keep_recent)
    start = max(0, len(messages) - keep)
    recent = list(messages[start:])
    old = list(messages[:start])
    limit = half_budget(token_budget)
    while len(recent) > 1 and (len(system_prompt or "") + list_characters(recent)) > limit:
        old.append(recent.pop(0))
    return old, recent


def _summary_chunks(old: list, passes: int) -> tuple[list[str], bool]:
    """Newest covered slices of the old tail, oldest slice first.

    Each slice fits in one summarizer budget. An oversized message keeps its
    newest characters only, and anything older than that is left out. When
    the pass limit is reached, the rest of the tail is left out too.
    """
    room = SUMMARIZER_TOKEN_BUDGET * 4
    if isinstance(room, bool) or not isinstance(room, int) or room < 1:
        room = 1
    if passes < 1:
        passes = 1
    # Newest chunk first. Blocks inside a chunk are newest first.
    chunks: list[list[str]] = [[]]
    used = 0
    omitted = False
    for message in reversed(old):
        block = f"{message_role(message)}: {message_text(message)}"
        current = chunks[-1]
        fits_here = not current or used + len(block) <= room
        if not fits_here:
            if len(chunks) >= passes:
                omitted = True
                break
            chunks.append([])
            used = 0
            current = chunks[-1]
        if len(block) > room:
            current.append(block[-room:])
            omitted = True
            break
        current.append(block)
        used += len(block)
    chunks = [chunk for chunk in chunks if chunk]
    sources = ["\n\n".join(reversed(chunk)) for chunk in reversed(chunks)]
    return sources, omitted


def session_token_budget(model_id: Optional[str] = None) -> int:
    """Half of a known window. An unknown model uses TOKEN_BUDGET.

    TOKEN_BUDGET is read here so a test can stand in a smaller limit.
    """
    if model_id is None:
        model_id = current_model_id()
    return budget_for_model(model_id, TOKEN_BUDGET)


def _truncate_message(message: Any, room: int) -> Any:
    """Cut one message so its text fits in room characters."""
    if room < 0:
        room = 0
    text = message_text(message)
    if len(text) <= room:
        return message
    note = "\n[older text in this message was cut]\n"
    if room <= len(note):
        shortened = text[-room:] if room else ""
    else:
        body = room - len(note)
        shortened = text[: body // 2] + note + text[-(body - body // 2) :]
    if is_summary(message) or message_role(message) == "user":
        kwargs = dict(getattr(message, "additional_kwargs", None) or {})
        if is_summary(message):
            kwargs[SUMMARY_KWARG] = SUMMARY_KIND
        return HumanMessage(content=shortened, additional_kwargs=kwargs)
    usage = usage_metadata(message)
    ai = AIMessage(content=shortened, usage_metadata=usage) if usage else AIMessage(content=shortened)
    return ai


def drop_until_fit(
    messages: list,
    system_prompt: str = "",
    *,
    token_budget: Optional[int] = None,
) -> list:
    """Drop the oldest messages until the list fits. The last message stays.

    A single message that is larger than the budget is cut. That is the only
    case where the latest user message is not kept verbatim.
    """
    if token_budget is None:
        token_budget = TOKEN_BUDGET
    if _fits(messages, system_prompt, token_budget):
        return list(messages)
    if not messages:
        return []
    body = list(messages)
    dropped = False
    while len(body) > 1 and not _fits(body, system_prompt, token_budget):
        body.pop(0)
        dropped = True
    if dropped:
        body = [_marker(), *body]
        while len(body) > 2 and not _fits(body, system_prompt, token_budget):
            del body[1]
    if _fits(body, system_prompt, token_budget):
        return body
    room = char_budget(token_budget) - len(system_prompt or "")
    # The marker stays when it still leaves room for some of the last message.
    if dropped and len(body) >= 2 and room > len(message_text(body[0])) + 1:
        last_room = room - len(message_text(body[0]))
        body[-1] = _truncate_message(body[-1], last_room)
        return body
    return [_truncate_message(body[-1], room)]


def _shrink_summary(summary: HumanMessage, recent: list, system_prompt: str, token_budget: int) -> list:
    """Fit the summary into the room left under the half-budget target.

    Recent messages stay verbatim. When they already fill that target, the
    summary is kept only if the full budget still has room.
    """
    used = len(system_prompt or "") + list_characters(recent)
    room = half_budget(token_budget) - used
    if room < 1:
        room = char_budget(token_budget) - used
        if room < 1:
            return drop_until_fit([summary, *recent], system_prompt, token_budget=token_budget)
    text = message_text(summary)
    if len(text) > room:
        summary = summary_message(text[:room])
    result = [summary, *recent]
    if _fits(result, system_prompt, token_budget):
        return result
    return drop_until_fit(result, system_prompt, token_budget=token_budget)


async def _call_summarizer(llm: Any, source: str, omitted: bool) -> Optional[str]:
    note = ""
    if omitted:
        note = "The oldest part of the conversation was left out of this input.\n\n"
    try:
        response = await asyncio.wait_for(
            llm.ainvoke([
                SystemMessage(content=SUMMARY_INSTRUCTIONS),
                HumanMessage(content=note + source),
            ]),
            timeout=SUMMARY_TIMEOUT_SECONDS,
        )
    except Exception:
        return None
    text = scrub_notes_text(message_text(response))
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    if omitted and OMITTED_NOTE not in text:
        text = OMITTED_NOTE + "\n\n" + text
    return text


def _pass_limit() -> int:
    """How many summarizer calls this compaction may make. Read at call time."""
    passes = SUMMARY_PASSES
    if isinstance(passes, bool) or not isinstance(passes, int) or passes < 1:
        return 1
    return passes


async def _summarize_tail(llm: Any, old: list) -> Optional[str]:
    """Summarize the newest covered part of the old tail into one text.

    Each pass covers one summarizer budget. The oldest covered pass carries
    the omitted note when anything was left out. A failed pass returns None
    so the caller can drop the original tail instead of storing a fragment.
    """
    sources, omitted = _summary_chunks(old, _pass_limit())
    if not sources:
        return None
    parts: list[str] = []
    for index, source in enumerate(sources):
        text = await _call_summarizer(llm, source, omitted and index == 0)
        if not text:
            return None
        parts.append(text)
    return "\n\n".join(parts)


async def compact_session(
    messages: list,
    *,
    system_prompt: str = "",
    llm: Any = None,
    token_budget: Optional[int] = None,
    keep_recent: Optional[int] = None,
) -> list:
    """Return the list to store. Under the budget, the same messages come back.

    llm is the agent's model. None uses the drop path and does not call a model.
    Budgets are read at call time so tests can stand in smaller limits.
    When token_budget is omitted, a listed model uses half of its window.
    """
    if token_budget is None:
        token_budget = session_token_budget()
    if keep_recent is None:
        keep_recent = KEEP_RECENT
    messages = list(messages or [])
    if _fits(messages, system_prompt, token_budget):
        return messages
    old, recent = split_tail(
        messages,
        system_prompt,
        token_budget=token_budget,
        keep_recent=keep_recent,
    )
    if not old or llm is None:
        return drop_until_fit(messages, system_prompt, token_budget=token_budget)
    text = await _summarize_tail(llm, old)
    if not text:
        return drop_until_fit(messages, system_prompt, token_budget=token_budget)
    return _shrink_summary(summary_message(text), recent, system_prompt, token_budget)


def with_memory_prefix(messages: list, prefix: str) -> list:
    """Copy the list and attach the memory prefix to the latest user message only."""
    if not prefix or not messages:
        return list(messages)
    last = messages[-1]
    if message_role(last) != "user" or is_summary(last):
        return list(messages)
    if not isinstance(getattr(last, "content", None), str):
        return list(messages)
    kwargs = dict(getattr(last, "additional_kwargs", None) or {})
    extra = {}
    message_id = getattr(last, "id", None)
    if isinstance(message_id, str) and message_id:
        extra["id"] = message_id
    updated = HumanMessage(
        content=f"{prefix}\n\nUser: {last.content}",
        additional_kwargs=kwargs,
        **extra,
    )
    return [*messages[:-1], updated]


def _context_path(agent_path: str, session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return Path(agent_path) / "memory" / "context" / f"{digest}.json"


def _serialize_message(message: Any) -> Optional[dict]:
    role = message_role(message)
    if role == "tool" or role == "message":
        return None
    if role == "summary":
        stored_role = "summary"
    elif role == "user":
        stored_role = "user"
    elif role == "assistant":
        stored_role = "assistant"
    else:
        return None
    item = {"role": stored_role, "text": message_text(message)}
    usage = usage_metadata(message)
    if usage is not None:
        item["usage"] = usage
    return item


def _message_from_item(item: Any) -> Optional[Any]:
    if not isinstance(item, dict):
        return None
    role = item.get("role")
    text = item.get("text")
    if not isinstance(text, str) or role not in ("user", "assistant", "summary"):
        return None
    if role == "summary":
        return summary_message(text)
    if role == "user":
        return HumanMessage(content=text)
    usage = item.get("usage")
    if isinstance(usage, dict) and isinstance(usage.get("input_tokens"), int):
        cleaned = {
            key: value
            for key, value in usage.items()
            if isinstance(value, int) and not isinstance(value, bool)
        }
        return AIMessage(content=text, usage_metadata=cleaned)
    return AIMessage(content=text)


def load_context(agent_path: str, session_id: str) -> Optional[list]:
    """Load a persisted session, or None when the file is missing or unreadable."""
    if not agent_path or not session_id:
        return None
    path = _context_path(agent_path, session_id)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    rows = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    messages = []
    for item in rows:
        message = _message_from_item(item)
        if message is None:
            return None
        messages.append(message)
    return messages


def save_context(agent_path: str, session_id: str, messages: list) -> None:
    """Write the stored session. Skip a file that would be over the cap."""
    if not agent_path or not session_id:
        return
    rows = []
    for message in messages:
        item = _serialize_message(message)
        if item is None:
            continue
        rows.append(item)
    raw = json.dumps({"messages": rows}, ensure_ascii=False).encode("utf-8")
    if len(raw) > CONTEXT_FILE_MAX_BYTES:
        return
    path = _context_path(agent_path, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        return
