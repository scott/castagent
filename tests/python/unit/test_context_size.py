"""context_size counts the turn. It does not quote it."""

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from cast.agent.base import AgentConfig
from cast.agent.runtime import RuntimeAgent
from cast.harness.permissions import DENY, PermissionGate, guard_tool, permission_denied_message
import cast.tools.context_size as context_size_module
from cast.tools.context_size import (
    context_size,
    current_token_budget,
    list_characters,
    render_report,
    set_model_id,
    set_system_prompt,
    trim_tool_message,
    usage_metadata,
)
from cast.tools.context_windows import budget_for_model, window_for_model


SECRET = "UNIQUE-SECRET-PHRASE"
HUGE = SECRET + ("x" * 5000)


def _block(text):
    return HumanMessage(content=[{"type": "text", "text": text}, {"type": "image_url", "image_url": "hidden"}])


def _tool(body, tool_call_id="call-1"):
    return ToolMessage(content=body, tool_call_id=tool_call_id, name="read")


class TestCounts:
    def test_string_content_is_counted_and_not_quoted(self):
        messages = [HumanMessage(content="hello"), AIMessage(content="world")]
        report = render_report(messages, "sys")

        assert "messages: 2" in report
        assert "characters: 10" in report
        assert "estimate: about 2 tokens (characters divided by 4)" in report
        assert "budget: 80000 tokens" in report
        assert "hello" not in report
        assert "world" not in report

    def test_block_content_counts_text_only(self):
        messages = [_block("hello")]
        assert list_characters(messages) == 5
        report = render_report(messages)
        assert "characters: 5" in report
        assert "hello" not in report
        assert "hidden" not in report

    def test_large_tool_result_is_counted_after_the_cut(self):
        head = "H" * 8000
        tail = "T" * 8000
        middle = SECRET + ("m" * 20000)
        tool = _tool(head + middle + tail)
        trimmed, cut = trim_tool_message(tool)

        assert cut is True
        assert trimmed.content.startswith(head)
        assert trimmed.content.endswith(tail)
        assert SECRET not in trimmed.content
        assert "middle of this tool result was cut" in trimmed.content

        report = render_report([tool])
        assert SECRET not in report
        assert "tool_results_cut: 1" in report
        assert f"characters: {len(trimmed.content)}" in report

    def test_tool_result_under_the_cap_is_not_marked_cut(self):
        report = render_report([_tool("short")])
        assert "tool_results_cut" not in report
        assert "short" not in report

    def test_usage_is_reported_when_present_and_omitted_when_absent(self):
        with_usage = AIMessage(
            content="hi",
            usage_metadata={"input_tokens": 19, "output_tokens": 2, "total_tokens": 21},
        )
        present = render_report([with_usage])
        absent = render_report([AIMessage(content="hi")])

        assert "last_model_input_tokens: 19" in present
        assert "last_model_input_tokens" not in absent

    def test_system_prompt_is_its_own_line(self):
        report = render_report([], "abcd")
        assert "system_prompt: 4 characters" in report
        assert "abcd" not in report
        assert "summary:" not in report

    def test_summary_size_is_a_count(self):
        summary = HumanMessage(content="abc", additional_kwargs={"cast_context": "summary"})
        report = render_report([summary, HumanMessage(content="hi")])
        assert "summary: 3 characters" in report
        assert "verbatim_messages: 1" in report
        assert "abc" not in report

    def test_huge_message_is_counted_not_quoted(self):
        report = render_report([HumanMessage(content=HUGE)])
        assert SECRET not in report
        assert f"characters: {len(HUGE)}" in report
        assert f"largest: user, {len(HUGE)} characters" in report
        assert len(report) < 2048

    def test_report_says_it_does_not_include_itself(self):
        assert render_report([]).endswith("This report does not include its own result.")


class TestPermission:
    @pytest.mark.asyncio
    async def test_deny_does_not_run_the_tool(self):
        tool = guard_tool(context_size, "context_size", PermissionGate({"context_size": "deny"}))
        result = await tool.ainvoke({"state": {"messages": [HumanMessage(content=SECRET)]}})

        assert SECRET not in result
        assert result == permission_denied_message("context_size", DENY)

    @pytest.mark.asyncio
    async def test_missing_permission_stays_allow(self):
        set_system_prompt("abcd")
        tool = guard_tool(context_size, "context_size", PermissionGate({}))
        result = await tool.ainvoke({"state": {"messages": [HumanMessage(content="hello")]}})

        assert result.startswith("Context for this turn")
        assert "hello" not in result
        assert "system_prompt: 4 characters" in result

    def test_model_schema_has_no_arguments(self):
        schema = context_size.tool_call_schema.model_json_schema()
        assert schema.get("required", []) == []
        properties = schema.get("properties") or {}
        assert "state" not in properties

        guarded = guard_tool(context_size, "context_size", PermissionGate({}))
        guarded_schema = guarded.tool_call_schema.model_json_schema()
        assert "state" not in (guarded_schema.get("properties") or {})


@pytest.fixture
def temp_agent_dir(tmp_path):
    agent_dir = tmp_path / "demo-agent"
    agent_dir.mkdir()
    (agent_dir / "agent.yaml").write_text("""
name: test-agent
version: "1.0"
description: "A test agent"

brain:
  model: openrouter/anthropic/claude-3-7-sonnet
  instructions_file: instructions.md

tools:
  builtin:
    - bash
    - read
  mcp: []
  custom: []
""")
    (agent_dir / "instructions.md").write_text("You are a helpful test agent.")
    return str(agent_dir)


class TestRuntimeWiring:
    @patch("cast.agent.runtime.get_provider")
    @patch("cast.agent.runtime.create_react_agent")
    def test_yaml_that_omits_the_tool_still_registers_it(
        self, mock_create_react_agent, mock_provider_class, temp_agent_dir
    ):
        mock_provider = MagicMock()
        mock_provider.create_llm.return_value = MagicMock()
        mock_provider.is_available.return_value = True
        mock_provider_class.return_value = mock_provider
        mock_create_react_agent.return_value = MagicMock()

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            agent = RuntimeAgent(AgentConfig.from_path(temp_agent_dir), agent_path=temp_agent_dir)

        loaded = mock_create_react_agent.call_args.kwargs["tools"]
        assert [tool.name for tool in loaded] == ["bash_tool", "read_tool", "context_size"]
        assert context_size in agent.tools

    @patch("cast.agent.runtime.get_provider")
    @patch("cast.agent.runtime.create_react_agent")
    @pytest.mark.asyncio
    async def test_stream_stores_usage_from_the_last_chunk(
        self, mock_create_react_agent, mock_provider_class, temp_agent_dir
    ):
        async def astream(payload, stream_mode=None):
            yield AIMessageChunk(content="hel"), {}
            yield AIMessageChunk(
                content="lo",
                usage_metadata={"input_tokens": 42, "output_tokens": 1, "total_tokens": 43},
            ), {}

        graph = MagicMock()
        graph.astream = astream
        mock_create_react_agent.return_value = graph
        provider = MagicMock()
        provider.create_llm.return_value = MagicMock()
        provider.is_available.return_value = True
        provider.env_var = "OPENROUTER_API_KEY"
        provider.name = "OpenRouter"
        mock_provider_class.return_value = provider

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            agent = RuntimeAgent(AgentConfig.from_path(temp_agent_dir), agent_path=temp_agent_dir)
            agent.memory.record = AsyncMock(return_value=None)
            chunks = []
            async for chunk in agent.process_message_stream("hello", session_id="s1"):
                chunks.append(chunk)

        assert chunks == ["hel", "lo"]
        stored = agent.session_histories["s1"]
        assert usage_metadata(stored[-1])["input_tokens"] == 42
        assert stored[-1].content == "hello"

    @patch("cast.agent.runtime.get_provider")
    @patch("cast.agent.runtime.create_react_agent")
    @pytest.mark.asyncio
    async def test_non_streaming_keeps_usage_on_the_assistant_message(
        self, mock_create_react_agent, mock_provider_class, temp_agent_dir
    ):
        async def ainvoke(payload):
            return {
                "messages": [
                    *payload["messages"],
                    AIMessage(
                        content="ok",
                        usage_metadata={"input_tokens": 11, "output_tokens": 1, "total_tokens": 12},
                    ),
                ]
            }

        graph = MagicMock()
        graph.ainvoke = ainvoke
        mock_create_react_agent.return_value = graph
        provider = MagicMock()
        provider.create_llm.return_value = MagicMock()
        provider.is_available.return_value = True
        provider.env_var = "OPENROUTER_API_KEY"
        provider.name = "OpenRouter"
        mock_provider_class.return_value = provider

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            agent = RuntimeAgent(AgentConfig.from_path(temp_agent_dir), agent_path=temp_agent_dir)
            agent.memory.record = AsyncMock(return_value=None)
            agent.memory.format_memories = MagicMock(return_value="")
            reply = await agent.process_message("hello")

        assert reply == "ok"
        assert usage_metadata(agent.chat_history[-1])["input_tokens"] == 11

    def test_echo_report_reads_the_in_process_list(self, temp_agent_dir):
        with patch.dict(os.environ, {}, clear=True):
            agent = RuntimeAgent(AgentConfig.from_path(temp_agent_dir), agent_path=temp_agent_dir)
            agent.chat_history.append(HumanMessage(content=SECRET + "yyyy"))
            report = agent.context_report()

        assert agent.graph is None
        assert SECRET not in report
        assert "characters: " in report
        assert "system_prompt: " in report
        assert "budget: 80000 tokens" in report
        assert "window:" not in report


def _agent_dir(tmp_path, model):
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
    return str(agent_dir)


class TestModelWindow:
    def test_known_windows_use_half_and_unknown_models_stay_at_the_default(self):
        assert window_for_model("xai/grok-4.7") == 500_000
        assert budget_for_model("xai/grok-4.7", 80_000) == 250_000
        assert window_for_model("openrouter/anthropic/claude-sonnet-4.6") == 1_000_000
        assert budget_for_model("anthropic-api/claude-sonnet-5-5", 80_000) == 500_000
        assert window_for_model("gemini/gemini-3.8-flash") == 1_048_576
        assert budget_for_model("gemini/gemini-3.8-flash", 80_000) == 524_288
        assert window_for_model("digitalocean/deepseek-v4.1-flash") == 1_048_576
        assert window_for_model("openai-api/gpt-4o") == 128_000
        assert budget_for_model("openai-api/gpt-4o", 80_000) == 64_000
        assert window_for_model("openai-api/gpt-4") == 8191
        assert budget_for_model("openai-api/gpt-4", 80_000) == 4095
        assert budget_for_model("openrouter/x-ai/grok-4.20", 80_000) == 1_000_000

        assert window_for_model("ollama/qwen3") is None
        assert budget_for_model("ollama/qwen3", 80_000) == 80_000
        assert window_for_model("xai/grok-4.20-0309-reasoning") is None
        assert budget_for_model("xai/grok-4.20-0309-reasoning", 80_000) == 80_000
        assert window_for_model("openrouter/minimax/minimax-m2") is None
        assert window_for_model("digitalocean/deepseek-3.2") is None
        assert window_for_model("digitalocean/llama3.3-70b-instruct") is None
        assert window_for_model(None) is None
        assert budget_for_model("", 80_000) == 80_000

    def test_a_patched_default_applies_only_to_an_unknown_model(self, monkeypatch):
        monkeypatch.setattr(context_size_module, "TOKEN_BUDGET", 123)

        set_model_id("ollama/llama3.1")
        try:
            assert current_token_budget() == 123
            set_model_id("xai/grok-4.7")
            assert current_token_budget() == 250_000
        finally:
            set_model_id("")

    def test_the_tool_prints_the_model_budget_and_omits_an_unknown_window(self):
        set_model_id("openai-api/gpt-4")
        try:
            known = context_size.invoke({"state": {"messages": []}})
        finally:
            set_model_id("")
        assert "budget: 4095 tokens" in known
        assert "window: 8191 tokens" in known

        set_model_id("ollama/qwen3")
        try:
            unknown = context_size.invoke({"state": {"messages": []}})
        finally:
            set_model_id("")
        assert "budget: 80000 tokens" in unknown
        assert "window:" not in unknown

    def test_echo_report_uses_the_selected_model_budget(self, tmp_path):
        agent_dir = _agent_dir(tmp_path, "xai/grok-4.7")
        with patch.dict(os.environ, {}, clear=True):
            agent = RuntimeAgent(AgentConfig.from_path(agent_dir), agent_path=agent_dir)
            report = agent.context_report()

        assert agent.graph is None
        assert "budget: 250000 tokens" in report
        assert "window: 500000 tokens" in report
