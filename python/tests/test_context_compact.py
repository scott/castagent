"""The live session stays inside a budget. The visible chat is not this list."""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import cast.context.compact as compact
from cast.agent.base import AgentConfig
from cast.agent.runtime import RuntimeAgent
from cast.context.compact import (
    DROP_MARKER,
    OMITTED_NOTE,
    _context_path,
    compact_session,
    load_context,
    save_context,
    with_memory_prefix,
)
from cast.tools.context_size import (
    CONTEXT_FILE_MAX_BYTES,
    is_summary,
    set_model_id,
    trim_tool_hook,
)


def _human(text):
    return HumanMessage(content=text)


def _llm(text):
    model = MagicMock()

    async def ainvoke(_messages):
        return AIMessage(content=text)

    model.ainvoke = ainvoke
    return model


class TestCompactSession:
    @pytest.mark.asyncio
    async def test_under_budget_makes_no_summary_call(self):
        model = _llm("should not run")
        messages = [_human("hello")]
        result = await compact_session(
            messages,
            system_prompt="",
            llm=model,
            token_budget=1000,
            keep_recent=8,
        )

        assert result == messages
        assert result[0].content == "hello"

    @pytest.mark.asyncio
    async def test_over_budget_summarizes_the_old_tail_once(self):
        model = _llm("current task is shipping")
        calls = {"n": 0}
        original = model.ainvoke

        async def ainvoke(messages):
            calls["n"] += 1
            return await original(messages)

        model.ainvoke = ainvoke
        old = _human("OLD1" + ("a" * 300))
        older = _human("OLD2" + ("b" * 300))
        recent = _human("RECENT1" + ("c" * 20))
        latest = _human("LATEST")
        result = await compact_session(
            [old, older, recent, latest],
            system_prompt="",
            llm=model,
            token_budget=100,
            keep_recent=2,
        )

        assert calls["n"] == 1
        assert is_summary(result[0])
        assert "current task is shipping" in result[0].content
        assert [message.content for message in result[1:]] == [recent.content, latest.content]
        assert sum(1 for message in result if is_summary(message)) == 1

    @pytest.mark.asyncio
    async def test_second_call_under_budget_does_not_summarize_again(self):
        model = _llm("folded")
        calls = {"n": 0}

        async def ainvoke(_messages):
            calls["n"] += 1
            return AIMessage(content="folded")

        model.ainvoke = ainvoke
        first = await compact_session(
            [
                _human("OLD1" + ("a" * 300)),
                _human("OLD2" + ("b" * 300)),
                _human("RECENT"),
                _human("LATEST"),
            ],
            system_prompt="",
            llm=model,
            token_budget=100,
            keep_recent=2,
        )
        again = await compact_session(
            [*first, _human("next")],
            system_prompt="",
            llm=model,
            token_budget=100,
            keep_recent=2,
        )

        assert calls["n"] == 1
        assert [message.content for message in again] == [message.content for message in first] + ["next"]

    @pytest.mark.asyncio
    async def test_failed_summary_drops_oldest_and_keeps_the_latest_user_message(self):
        model = MagicMock()

        async def ainvoke(_messages):
            raise RuntimeError("summary failed")

        model.ainvoke = ainvoke
        result = await compact_session(
            [
                _human("OLD1" + ("a" * 300)),
                _human("OLD2" + ("b" * 300)),
                _human("RECENT"),
                _human("LATEST"),
            ],
            system_prompt="",
            llm=model,
            token_budget=100,
            keep_recent=2,
        )

        texts = [message.content for message in result]
        assert "LATEST" in texts
        assert all("OLD1" not in text for text in texts)
        assert any(DROP_MARKER in text for text in texts)
        assert is_summary(result[0])

    @pytest.mark.asyncio
    async def test_timeout_uses_the_drop_path(self, monkeypatch):
        monkeypatch.setattr(compact, "SUMMARY_TIMEOUT_SECONDS", 0.01)
        model = MagicMock()

        async def ainvoke(_messages):
            await asyncio.sleep(1)
            return AIMessage(content="TOO-LATE")

        model.ainvoke = ainvoke
        result = await compact_session(
            [_human("OLD" + ("a" * 500)), _human("LATEST")],
            system_prompt="",
            llm=model,
            token_budget=50,
            keep_recent=1,
        )

        texts = " ".join(message.content for message in result)
        assert "TOO-LATE" not in texts
        assert "LATEST" in texts
        assert DROP_MARKER in texts

    @pytest.mark.asyncio
    async def test_summary_is_scrubbed_before_it_is_stored(self):
        model = _llm("the key is sk-or-v1-abcdef and the task continues")
        result = await compact_session(
            [_human("OLD" + ("a" * 500)), _human("LATEST")],
            system_prompt="",
            llm=model,
            token_budget=50,
            keep_recent=1,
        )

        assert "sk-or-v1-abcdef" not in result[0].content
        assert "[REDACTED]" in result[0].content

    @pytest.mark.asyncio
    async def test_a_huge_tail_says_the_oldest_part_was_left_out(self):
        seen = {}
        model = MagicMock()

        async def ainvoke(messages):
            seen["source"] = messages[-1].content
            return AIMessage(content="the task")

        model.ainvoke = ainvoke
        oldest = _human("OLDEST-MARKER" + ("x" * 200000))
        newer = _human("NEWER-OLD")
        result = await compact_session(
            [oldest, newer, _human("LATEST")],
            system_prompt="",
            llm=model,
            token_budget=50,
            keep_recent=1,
        )

        assert "NEWER-OLD" in seen["source"]
        assert "OLDEST-MARKER" not in seen["source"]
        assert result[0].content.startswith(OMITTED_NOTE)
        assert sum(1 for message in result if is_summary(message)) == 1

    @pytest.mark.asyncio
    async def test_a_later_compaction_folds_the_previous_summary(self):
        model = _llm("second summary")
        first = compact.summary_message("FIRST SUMMARY " + ("s" * 400))
        result = await compact_session(
            [first, _human("aged"), _human("RECENT"), _human("LATEST")],
            system_prompt="",
            llm=model,
            token_budget=80,
            keep_recent=2,
        )

        summaries = [message for message in result if is_summary(message)]
        assert len(summaries) == 1
        assert summaries[0].content == "second summary"
        assert [message.content for message in result[1:]] == ["RECENT", "LATEST"]

    def test_memory_prefix_is_only_on_the_copy(self):
        stored = [_human("hello")]
        model_input = with_memory_prefix(stored, "Remembered fact")

        assert stored[0].content == "hello"
        assert model_input[-1].content.startswith("Remembered fact")
        assert model_input[-1].content.endswith("hello")

    def test_tool_hook_keeps_a_head_and_a_tail_without_replacing_state(self):
        head = "H" * 8000
        tail = "T" * 8000
        original = ToolMessage(content=head + ("m" * 20000) + tail, tool_call_id="call-1")
        state = {"messages": [original]}
        result = trim_tool_hook(state)

        trimmed = result["llm_input_messages"][0]
        assert trimmed.content.startswith(head)
        assert trimmed.content.endswith(tail)
        assert "middle of this tool result was cut" in trimmed.content
        assert state["messages"][0] is original
        assert "messages" not in result


class TestContextFile:
    def test_round_trip_is_private(self, tmp_path):
        save_context(
            str(tmp_path),
            "session-1",
            [AIMessage(content="ok", usage_metadata={"input_tokens": 4, "output_tokens": 1, "total_tokens": 5})],
        )
        path = _context_path(str(tmp_path), "session-1")
        assert path.stat().st_mode & 0o777 == 0o600
        loaded = load_context(str(tmp_path), "session-1")
        assert loaded[0].content == "ok"
        assert loaded[0].usage_metadata["input_tokens"] == 4

    def test_corrupt_file_is_unreadable(self, tmp_path):
        path = _context_path(str(tmp_path), "session-1")
        path.parent.mkdir(parents=True)
        path.write_text("{", encoding="utf-8")
        assert load_context(str(tmp_path), "session-1") is None

    def test_oversized_file_is_not_written(self, tmp_path):
        save_context(str(tmp_path), "session-1", [_human("x" * CONTEXT_FILE_MAX_BYTES)])
        assert not _context_path(str(tmp_path), "session-1").exists()

    def test_a_half_megawindow_session_is_written(self, tmp_path):
        save_context(str(tmp_path), "session-1", [_human("y" * 2_000_000)])
        path = _context_path(str(tmp_path), "session-1")
        assert path.exists()
        assert path.stat().st_size <= CONTEXT_FILE_MAX_BYTES


def _agent_dir(tmp_path, model="openrouter/anthropic/claude-3-7-sonnet"):
    agent_dir = tmp_path / "demo-agent"
    agent_dir.mkdir()
    (agent_dir / "agent.yaml").write_text(f"""
name: test-agent
version: "1.0"
description: "A test agent"
brain:
  model: {model}
  instructions_file: instructions.md
tools:
  builtin:
    - bash
  mcp: []
  custom: []
""")
    (agent_dir / "instructions.md").write_text("Be brief.")
    return agent_dir


def _provider():
    provider = MagicMock()
    provider.is_available.return_value = True
    provider.create_llm.return_value = MagicMock()
    provider.env_var = "OPENROUTER_API_KEY"
    provider.name = "OpenRouter"
    return provider


class TestRuntimeSession:
    @patch("cast.agent.runtime.get_provider")
    @patch("cast.agent.runtime.create_react_agent")
    @pytest.mark.asyncio
    async def test_stored_turn_omits_the_memory_prefix_and_tool_messages(
        self, mock_create_react_agent, mock_provider_class, tmp_path
    ):
        seen = {}

        async def ainvoke(payload):
            seen["messages"] = list(payload["messages"])
            return {
                "messages": [
                    *payload["messages"],
                    ToolMessage(content="tool secret output", tool_call_id="call-1"),
                    AIMessage(content="done", usage_metadata={"input_tokens": 9, "output_tokens": 1, "total_tokens": 10}),
                ]
            }

        graph = MagicMock()
        graph.ainvoke = ainvoke
        mock_create_react_agent.return_value = graph
        mock_provider_class.return_value = _provider()
        agent_dir = _agent_dir(tmp_path)

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            agent = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            agent.memory.format_memories = MagicMock(return_value="Remembered fact")
            agent.memory.record = AsyncMock(return_value=None)
            reply = await agent.process_message("hello", session_id="s1")

        assert reply == "done"
        assert mock_create_react_agent.call_args.kwargs["pre_model_hook"] is trim_tool_hook
        stored = agent.session_histories["s1"]
        assert [message.content for message in stored] == ["hello", "done"]
        assert stored[-1].usage_metadata["input_tokens"] == 9
        assert seen["messages"][-1].content.startswith("Remembered fact")
        assert "tool secret output" not in " ".join(message.content for message in stored)

    @patch("cast.agent.runtime.get_provider")
    @patch("cast.agent.runtime.create_react_agent")
    @pytest.mark.asyncio
    async def test_restart_loads_the_file_and_ignores_client_history(
        self, mock_create_react_agent, mock_provider_class, tmp_path
    ):
        calls = []

        async def ainvoke(payload):
            calls.append([message.content for message in payload["messages"]])
            return {"messages": [AIMessage(content="ok")]}

        graph = MagicMock()
        graph.ainvoke = ainvoke
        mock_create_react_agent.return_value = graph
        mock_provider_class.return_value = _provider()
        agent_dir = _agent_dir(tmp_path)

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            agent = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            agent.memory.format_memories = MagicMock(return_value="")
            agent.memory.record = AsyncMock(return_value=None)
            await agent.process_message("the code is 42", session_id="s1")

            restarted = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            restarted.memory.format_memories = MagicMock(return_value="")
            restarted.memory.record = AsyncMock(return_value=None)
            await restarted.process_message(
                "what now",
                session_id="s1",
                history=[{"role": "user", "text": "CLIENT-ONLY"}],
            )

        follow = calls[1]
        assert any("the code is 42" in text for text in follow)
        assert any(text == "what now" for text in follow)
        assert all("CLIENT-ONLY" not in text for text in follow)

    @patch("cast.agent.runtime.get_provider")
    @patch("cast.agent.runtime.create_react_agent")
    @pytest.mark.asyncio
    async def test_corrupt_file_falls_back_to_client_history(
        self, mock_create_react_agent, mock_provider_class, tmp_path
    ):
        calls = []

        async def ainvoke(payload):
            calls.append([message.content for message in payload["messages"]])
            return {"messages": [AIMessage(content="ok")]}

        graph = MagicMock()
        graph.ainvoke = ainvoke
        mock_create_react_agent.return_value = graph
        mock_provider_class.return_value = _provider()
        agent_dir = _agent_dir(tmp_path)
        path = _context_path(str(agent_dir), "s1")
        path.parent.mkdir(parents=True)
        path.write_text("not-json", encoding="utf-8")

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            agent = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            agent.memory.format_memories = MagicMock(return_value="")
            agent.memory.record = AsyncMock(return_value=None)
            await agent.process_message(
                "what now",
                session_id="s1",
                history=[{"role": "user", "text": "from-client"}],
            )

        assert calls[0][0] == "from-client"

    @pytest.mark.asyncio
    async def test_echo_mode_drops_without_a_model_call(self, tmp_path, monkeypatch):
        monkeypatch.setattr(compact, "TOKEN_BUDGET", 40)
        monkeypatch.setattr(compact, "KEEP_RECENT", 2)
        called = {"n": 0}
        original = compact._call_summarizer

        async def _boom(*_args, **_kwargs):
            called["n"] += 1
            return await original(*_args, **_kwargs)

        monkeypatch.setattr(compact, "_call_summarizer", _boom)
        agent_dir = _agent_dir(tmp_path)

        with patch.dict(os.environ, {}, clear=True):
            agent = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            agent._rendered_system_prompt = lambda: ""
            reply = await agent.process_message(
                "LATEST-USER",
                session_id="echo-1",
                history=[
                    {"role": "user", "text": "OLD-TURN" + ("a" * 400)},
                    {"role": "agent", "text": "OLD-REPLY" + ("b" * 400)},
                ],
            )

        assert agent.graph is None
        assert called["n"] == 0
        assert "LATEST-USER" in reply
        texts = [message.content for message in agent.session_histories["echo-1"]]
        assert any("LATEST-USER" in text for text in texts)
        assert all("OLD-TURN" not in text for text in texts)
        assert any(DROP_MARKER in text for text in texts)


class TestModelBudget:
    @pytest.mark.asyncio
    async def test_a_large_window_keeps_a_session_over_the_default_budget(self):
        set_model_id("xai/grok-4.7")
        try:
            text = "KEEP-MARK" + ("x" * 400_000)
            result = await compact_session(
                [_human(text), _human("LATEST")],
                system_prompt="",
                llm=_llm("should not run"),
                keep_recent=8,
            )
        finally:
            set_model_id("")

        assert result[0].content == text
        assert all(not is_summary(message) for message in result)

    @pytest.mark.asyncio
    async def test_a_short_window_compacts_below_the_default_budget(self):
        set_model_id("openai-api/gpt-4")
        try:
            result = await compact_session(
                [_human("OLD-MARK" + ("a" * 20_000)), _human("LATEST")],
                system_prompt="",
                llm=_llm("short-window summary"),
                keep_recent=1,
            )
        finally:
            set_model_id("")

        assert is_summary(result[0])
        assert "short-window summary" in result[0].content
        assert all("OLD-MARK" not in message.content for message in result)
        assert result[-1].content == "LATEST"

    @pytest.mark.asyncio
    async def test_an_unknown_model_stays_on_the_default_budget(self):
        set_model_id("ollama/qwen3")
        try:
            text = "KEEP-MARK" + ("x" * 20_000)
            result = await compact_session(
                [_human(text), _human("LATEST")],
                system_prompt="",
                llm=_llm("should not run"),
                keep_recent=1,
            )
        finally:
            set_model_id("")

        assert result[0].content == text
        assert all(not is_summary(message) for message in result)


class TestSummaryPasses:
    @pytest.mark.asyncio
    async def test_two_passes_become_one_summary_without_an_omitted_note(self, monkeypatch):
        monkeypatch.setattr(compact, "SUMMARIZER_TOKEN_BUDGET", 30)
        sources = []

        async def ainvoke(messages):
            sources.append(messages[-1].content)
            return AIMessage(content=f"part-{len(sources)}")

        model = MagicMock()
        model.ainvoke = ainvoke
        older = _human("A-MARK" + ("a" * 70))
        newer = _human("B-MARK" + ("b" * 70))
        result = await compact_session(
            [older, newer, _human("LATEST")],
            system_prompt="",
            llm=model,
            token_budget=20,
            keep_recent=1,
        )

        assert len(sources) == 2
        assert "A-MARK" in sources[0]
        assert "B-MARK" in sources[1]
        summaries = [message for message in result if is_summary(message)]
        assert len(summaries) == 1
        assert OMITTED_NOTE not in summaries[0].content
        assert "part-1" in summaries[0].content
        assert "part-2" in summaries[0].content

    @pytest.mark.asyncio
    async def test_passes_stop_at_the_limit_and_note_the_omission(self, monkeypatch):
        monkeypatch.setattr(compact, "SUMMARY_PASSES", 2)
        monkeypatch.setattr(compact, "SUMMARIZER_TOKEN_BUDGET", 30)
        sources = []

        async def ainvoke(messages):
            sources.append(messages[-1].content)
            return AIMessage(content=f"part-{len(sources)}")

        model = MagicMock()
        model.ainvoke = ainvoke
        oldest = _human("OLDEST-MARK" + ("a" * 70))
        mid = _human("MID-MARK" + ("b" * 70))
        newer = _human("NEW-MARK" + ("c" * 70))
        result = await compact_session(
            [oldest, mid, newer, _human("LATEST")],
            system_prompt="",
            llm=model,
            token_budget=50,
            keep_recent=1,
        )

        assert len(sources) == 2
        assert all("OLDEST-MARK" not in source for source in sources)
        assert "MID-MARK" in sources[0]
        assert "NEW-MARK" in sources[1]
        summaries = [message for message in result if is_summary(message)]
        assert len(summaries) == 1
        assert summaries[0].content.startswith(OMITTED_NOTE)

    @pytest.mark.asyncio
    async def test_a_failed_later_pass_drops_the_original_tail(self, monkeypatch):
        monkeypatch.setattr(compact, "SUMMARIZER_TOKEN_BUDGET", 30)
        calls = {"n": 0}

        async def ainvoke(_messages):
            calls["n"] += 1
            if calls["n"] == 2:
                return AIMessage(content="   ")
            return AIMessage(content="partial-summary")

        model = MagicMock()
        model.ainvoke = ainvoke
        result = await compact_session(
            [
                _human("A-MARK" + ("a" * 70)),
                _human("B-MARK" + ("b" * 70)),
                _human("LATEST"),
            ],
            system_prompt="",
            llm=model,
            token_budget=20,
            keep_recent=1,
        )

        assert calls["n"] == 2
        texts = [message.content for message in result]
        assert any(DROP_MARKER in text for text in texts)
        assert all("partial-summary" not in text for text in texts)
        assert all("A-MARK" not in text for text in texts)
        assert any("LATEST" in text for text in texts)


class TestEchoModelBudget:
    @pytest.mark.asyncio
    async def test_echo_compacts_a_short_window_below_the_default_budget(self, tmp_path):
        agent_dir = _agent_dir(tmp_path, "openai-api/gpt-4")
        with patch.dict(os.environ, {}, clear=True):
            agent = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            agent._rendered_system_prompt = lambda: ""
            await agent.process_message(
                "LATEST-USER",
                session_id="short-1",
                history=[{"role": "user", "text": "OLD-MARK" + ("a" * 20_000)}],
            )

        assert agent.graph is None
        texts = [message.content for message in agent.session_histories["short-1"]]
        assert any("LATEST-USER" in text for text in texts)
        assert all("OLD-MARK" not in text for text in texts)
        assert any(DROP_MARKER in text for text in texts)

    @pytest.mark.asyncio
    async def test_echo_keeps_a_session_inside_a_large_window(self, tmp_path):
        agent_dir = _agent_dir(tmp_path, "xai/grok-4.7")
        kept = "KEEP-MARK" + ("k" * 400_000)
        with patch.dict(os.environ, {}, clear=True):
            agent = RuntimeAgent(AgentConfig.from_path(str(agent_dir)), agent_path=str(agent_dir))
            agent._rendered_system_prompt = lambda: ""
            await agent.process_message(
                "LATEST-USER",
                session_id="wide-1",
                history=[{"role": "user", "text": kept}],
            )

        assert agent.graph is None
        texts = [message.content for message in agent.session_histories["wide-1"]]
        assert any(text == kept for text in texts)
        assert all(DROP_MARKER not in text for text in texts)
        assert any("LATEST-USER" in text for text in texts)
