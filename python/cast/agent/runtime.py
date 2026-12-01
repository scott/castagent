import asyncio
import os
import sys
from typing import Any, AsyncGenerator, Dict, List, Optional

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langgraph.prebuilt import create_react_agent

from .base import AgentConfig
from ..harness.permissions import (
    MCP_ORIGIN,
    ApprovalBroker,
    PermissionGate,
    PermissionPrompt,
    guard_tool,
)
from ..mcp.loader import load_mcp_tools
from ..memory import MemoryMiddleware
from ..memory.prompt import append_persistent_memory_instructions
from ..providers.registry import InferenceProviderError, get_provider
from ..tools.bash import bash_tool
from ..tools.read import read_tool
from ..tools.glob import glob_tool
from ..tools.files import edit_file, write_file
from ..tools.web_fetch import web_fetch
from ..tools.git import git_status, git_commit, git_push, git_log, git_diff, git_add
from ..context.compact import (
    compact_session,
    load_context,
    save_context,
    session_token_budget,
    with_memory_prefix,
)
from ..tools.context_size import (
    context_size,
    current_token_budget,
    current_window,
    message_text,
    render_report,
    set_model_id,
    set_system_prompt,
    trim_tool_hook,
    usage_metadata,
)

def _chunk_text(msg: Any) -> str:
    """Text from one streamed model chunk. Tool messages contribute nothing."""
    if not isinstance(msg, AIMessageChunk) or not msg.content:
        return ""
    if isinstance(msg.content, str):
        return msg.content
    if isinstance(msg.content, list):
        parts = []
        for block in msg.content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "".join(parts)
    return ""


def _reply_and_usage(messages: Optional[list]) -> tuple:
    """Final assistant text and provider usage from a graph result.

    Tool messages in the graph result are ignored. The stored session keeps
    this text only.
    """
    if not messages:
        return "", None
    chosen = None
    for message in reversed(list(messages)):
        if getattr(message, "type", None) == "ai" or type(message).__name__ in (
            "AIMessage",
            "AIMessageChunk",
        ):
            chosen = message
            break
    if chosen is None:
        chosen = messages[-1]
    content = getattr(chosen, "content", "")
    if not isinstance(content, str):
        content = message_text(chosen)
    return content, usage_metadata(chosen)


# Map of built-in tool names to their implementations
BUILTIN_TOOLS = {
    "bash": bash_tool,
    "read": read_tool,
    "glob": glob_tool,
    "write_file": write_file,
    "edit_file": edit_file,
    "web_fetch": web_fetch,
    "git_status": git_status,
    "git_commit": git_commit,
    "git_push": git_push,
    "git_log": git_log,
    "git_diff": git_diff,
    "git_add": git_add,
    "context_size": context_size,
}


class RuntimeAgent:
    """Runtime agent with optional LLM integration via the selected provider."""
    
    def __init__(self, config: AgentConfig, agent_path: str = None):
        self.config = config
        self.agent_path = agent_path or os.environ.get("AGENT_PATH", ".")
        self.approval_broker = ApprovalBroker()
        self.permission_gate = PermissionGate(self.config.permissions, self.approval_broker)
        # Callers that omit a session id keep appending to this one list.
        # A missing id is not a new session.
        self.chat_history = []
        self.session_histories: Dict[str, list] = {}
        self.graph = None
        self.llm = None
        self.tools: list = []
        self.mcp_sessions: list = []
        self.mcp_tools: list = []
        try:
            self._provider = get_provider(self.config.model)
        except InferenceProviderError as exc:
            # A reserved prefix or a bare id is not a crash. Echo mode is
            # the same fallback a missing key uses.
            print(f"Warning: {exc} Using echo mode.", file=sys.stderr, flush=True)
            self._provider = None
        self._warn_if_tools_unreadable()
        # MCP servers start with the agent and stay up until close().
        self._load_configured_tools()

        # Pass the raw model so reflection uses the same provider.
        # Memory is ready before the graph so the prompt can describe it.
        model_name = self.config.model
        env_name = self._llm_env_var()
        api_key = os.environ.get(env_name) if isinstance(env_name, str) else None
        self.memory = MemoryMiddleware(self.agent_path, model_name=model_name, api_key=api_key)
        # Live harness.permissions win over a boundary saved under an older level.
        self.memory.bind_permissions(self.config.permissions)

        # A missing key stays in echo mode and does not fall back.
        if self._provider is not None and self._provider.is_available():
            self._setup_llm()

    def close(self) -> None:
        """Stop MCP server processes started for this agent."""
        sessions = list(self.mcp_sessions)
        self.mcp_sessions = []
        for session in sessions:
            session.close()

    def _configured_builtin_names(self) -> list:
        """agent.yaml tools.builtin entries that name a real built-in."""
        raw = self.config.tools.get("builtin", [])
        if not isinstance(raw, list):
            return []
        return [
            name
            for name in raw
            if isinstance(name, str) and name in BUILTIN_TOOLS
        ]

    def _tools_config_is_mapping(self) -> bool:
        """A list under tools is ignored. It does not gain built-ins."""
        raw = self.config.config.get("tools", {})
        return isinstance(raw, dict)

    def _builtin_names(self) -> list:
        """Built-ins for the graph. context_size is always included."""
        names = self._configured_builtin_names()
        if "context_size" not in names:
            names.append("context_size")
        return names

    def _rendered_system_prompt(self) -> str:
        """Instructions, plus how persistent memory is stored when enabled."""
        prompt = self.config.rendered_prompt() or ""
        if self.memory is not None and self.memory.enabled:
            prompt = append_persistent_memory_instructions(
                prompt,
                permissions=self.config.permissions,
            )
        return prompt or ""

    def _remember_system_prompt(self) -> None:
        """The context_size tool reads these on the current task."""
        set_system_prompt(self._rendered_system_prompt())
        set_model_id(self.config.model)

    def _load_configured_tools(self) -> None:
        """Built-in tools plus one tool per tool advertised by an MCP server.

        context_size is loaded even when agent.yaml omits it. A tools value
        that is not a mapping still loads nothing.
        """
        if self._tools_config_is_mapping():
            builtin_tool_names = self._builtin_names()
        else:
            builtin_tool_names = []
        builtin = [BUILTIN_TOOLS[name] for name in builtin_tool_names]
        used_names = {tool.name for tool in builtin}
        try:
            sessions, mcp_tools = load_mcp_tools(
                self.agent_path,
                self.config.tools.get("mcp", []),
                used_names=used_names,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"Warning: Failed to load MCP tools: {exc}", file=sys.stderr, flush=True)
            sessions = []
            mcp_tools = []
        self.mcp_sessions = sessions
        self.mcp_tools = mcp_tools
        self.tools = [*builtin, *mcp_tools]
        for line in self.permission_gate.mcp_startup_messages(
            [tool.name for tool in mcp_tools]
        ):
            print(line, file=sys.stderr, flush=True)

    def _warn_if_tools_unreadable(self) -> None:
        """A tools list is not tools.builtin. Say that, and do not blame the provider."""
        raw = self.config.config.get("tools", {})
        if isinstance(raw, dict) or raw is None:
            return
        print(
            "Warning: agent.yaml tools must be a mapping with builtin, mcp, and custom. "
            "No tools were loaded.",
            flush=True,
        )

    def _llm_env_var(self) -> str:
        env_name = getattr(self._provider, "env_var", None)
        if isinstance(env_name, str) and env_name:
            return env_name
        return "OPENROUTER_API_KEY"

    def _llm_key_hint(self) -> str:
        return f"(Set {self._llm_env_var()} for full LLM capabilities)"

    def _llm_failure_suffix(self) -> str:
        """Ask for a key only when this process never had one.

        A configured key that still gets a 400 or 404 is a model or
        provider failure. Telling the user to set the key is wrong then.
        """
        if self._provider is not None and self._provider.is_available():
            return ""
        return f"\n\n{self._llm_key_hint()}"

    def _setup_llm(self):
        """Initialize the LLM and ReAct agent graph."""
        try:
            provider = self._provider
            model = self.config.model
            self.llm = provider.create_llm(model=model)
            
            # The graph receives guarded copies so harness.permissions is
            # checked before each call. self.tools stays the raw implementations.
            # Built-in permissions use the agent.yaml name (`bash`), not the
            # model-facing name (`bash_tool`). A missing built-in entry stays
            # always-allow, except git_push, write_file, edit_file, and
            # web_fetch, which default to ask.
            # MCP tools use the registered name and are deny until that name,
            # `mcp`, or `*` is set.
            guarded = [
                guard_tool(BUILTIN_TOOLS[name], name, self.permission_gate)
                for name in self._builtin_names()
            ]
            guarded.extend(
                guard_tool(tool, tool.name, self.permission_gate, origin=MCP_ORIGIN)
                for tool in self.mcp_tools
            )

            prompt = self._rendered_system_prompt()
            self.graph = create_react_agent(
                model=self.llm,
                tools=guarded,
                prompt=prompt,
                # Trim oversized tool results for this model call only.
                # The stored session list is not replaced.
                pre_model_hook=trim_tool_hook,
            )
        except Exception as e:
            # Log error but don't crash - fall back to echo mode.
            # The warning names the provider the model selected.
            print(f"Warning: Failed to initialize {self._provider.name} LLM: {e}", flush=True)
            self.graph = None

    def _normalize_session_id(self, session_id: Optional[str]) -> Optional[str]:
        if session_id is None:
            return None
        if not isinstance(session_id, str):
            session_id = str(session_id)
        session_id = session_id.strip()
        return session_id or None

    def _messages_from_transcript(self, transcript: Optional[List[Dict[str, Any]]]) -> list:
        """Turn a client transcript into model messages. Unknown roles are skipped."""
        messages = []
        if not transcript:
            return messages
        for turn in transcript:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role")
            text = turn.get("text")
            if text is None:
                text = turn.get("content", "")
            if not isinstance(text, str):
                continue
            if role == "user":
                messages.append(HumanMessage(content=text))
            elif role in ("agent", "assistant"):
                messages.append(AIMessage(content=text))
        return messages

    def _history_for(
        self,
        session_id: Optional[str],
        transcript: Optional[List[Dict[str, Any]]],
    ) -> list:
        """Mutable model context for this turn.

        No session id uses the legacy shared list. An unknown id loads the
        persisted context file when there is one. Client history is applied
        only when that file is missing or unreadable, so a summary is not
        undone by the full visible transcript.
        """
        session_id = self._normalize_session_id(session_id)
        if session_id is None:
            return self.chat_history
        existing = self.session_histories.get(session_id)
        if existing is None:
            loaded = load_context(self.agent_path, session_id)
            if loaded is not None:
                existing = loaded
            else:
                existing = self._messages_from_transcript(transcript)
            self.session_histories[session_id] = existing
        return existing

    def _store_history(self, session_id: Optional[str], messages: list) -> None:
        session_id = self._normalize_session_id(session_id)
        if session_id is None:
            self.chat_history = messages
        else:
            self.session_histories[session_id] = messages

    async def _prepare_turn(
        self,
        message: str,
        session_id: Optional[str],
        history: Optional[List[Dict[str, Any]]],
    ) -> tuple:
        """Store the user text, compact when over the budget, and build model input.

        The stored list keeps the user text by itself. The memory prefix is
        attached to a copy for this call only, so it is not repeated on later turns.
        Echo mode passes no model and drops oldest messages instead of summarizing.
        """
        messages = list(self._history_for(session_id, history))
        messages.append(HumanMessage(content=message))
        llm = self.llm if self.graph is not None else None
        prepared = await compact_session(
            messages,
            system_prompt=self._rendered_system_prompt(),
            llm=llm,
            token_budget=session_token_budget(self.config.model),
        )
        self._store_history(session_id, prepared)
        save_context(self.agent_path, self._normalize_session_id(session_id), prepared)
        prefix = ""
        if self.memory is not None:
            prefix = self.memory.format_memories(message) or ""
        return with_memory_prefix(prepared, prefix), prepared

    def _finish_turn(
        self,
        session_id: Optional[str],
        stored: list,
        reply: str,
        usage: Optional[dict],
    ) -> None:
        """Append the assistant text to the prepared list. Tool transcripts stay out."""
        self._store_reply(session_id, stored, reply, usage)

    def _keep_partial(
        self,
        session_id: Optional[str],
        stored: list,
        reply: str,
    ) -> None:
        """Keep partial assistant text so the next prompt still has it.

        The exchange is not a finished turn and is not written to memory.
        """
        if not reply or not reply.strip():
            return
        self._store_reply(session_id, stored, reply, None)

    def _store_reply(
        self,
        session_id: Optional[str],
        stored: list,
        reply: str,
        usage: Optional[dict],
    ) -> None:
        if usage is not None:
            stored.append(AIMessage(content=reply, usage_metadata=usage))
        else:
            stored.append(AIMessage(content=reply))
        self._store_history(session_id, stored)
        save_context(self.agent_path, self._normalize_session_id(session_id), stored)

    async def process_message(
        self,
        message: str,
        session_id: Optional[str] = None,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        """Process a user message and return the response."""
        
        # Save an explicit remember request before the model can refuse.
        self.memory.remember_explicit(message)
        self._remember_system_prompt()
        _model_messages, stored = await self._prepare_turn(message, session_id, history)

        # If no LLM available, use echo mode
        if self.graph is None:
            reply = self._echo_response(message)
            self._finish_turn(session_id, stored, reply, None)
            return reply

        try:
            response = await self.graph.ainvoke({"messages": _model_messages})
            reply_messages = response.get("messages") if isinstance(response, dict) else None
            agent_response, usage = _reply_and_usage(reply_messages)
            self._finish_turn(session_id, stored, agent_response, usage)

            # Record this exchange for future memory
            asyncio.create_task(
                self.memory.record(message, agent_response, f"exchange_{len(stored)//2}")
            )

            return agent_response
        except Exception as e:
            # Log the error but return a friendly message
            error_msg = str(e)
            print(f"[LLM Error] {error_msg}", flush=True)
            
            # Check if it's a 404 (model not found)
            if "404" in error_msg:
                return (
                    f"I'm having trouble connecting to the AI model.\n\n"
                    f"This might be because:\n"
                    f"- The model name is incorrect\n"
                    f"- Your API key doesn't have access to this model\n"
                    f"- The model is temporarily unavailable\n\n"
                    f"Error: {error_msg}"
                    f"{self._llm_failure_suffix()}"
                )

            return f"I encountered an error: {error_msg}{self._llm_failure_suffix()}"
    
    async def process_message_stream(
        self,
        message: str,
        session_id: Optional[str] = None,
        history: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncGenerator[Any, None]:
        """Process a user message and yield response tokens as they're generated.

        An `ask` tool yields a PermissionPrompt and waits until
        permission/respond resolves it. Text chunks stay strings.
        """
        
        # Save an explicit remember request before the model can refuse.
        self.memory.remember_explicit(message)
        self._remember_system_prompt()
        model_messages, stored = await self._prepare_turn(message, session_id, history)

        # If no LLM available, use echo mode with streaming simulation
        if self.graph is None:
            reply = self._echo_response(message)
            parts: List[str] = []
            try:
                async for chunk in self._echo_response_stream(message):
                    parts.append(chunk)
                    yield chunk
            except asyncio.CancelledError:
                self._keep_partial(session_id, stored, "".join(parts))
                raise
            self._finish_turn(session_id, stored, reply, None)
            return

        events: asyncio.Queue = asyncio.Queue()
        task: Optional[asyncio.Task] = None
        try:
            self.approval_broker.attach(events)
            task = asyncio.create_task(
                self._pump_graph_stream(message, model_messages, stored, session_id, events)
            )
            while True:
                kind, payload = await events.get()
                if kind == "permission":
                    yield PermissionPrompt(payload)
                elif kind == "text":
                    yield payload
                elif kind == "error":
                    yield f"Error processing message: {payload}"
                    return
                elif kind == "done":
                    return
        finally:
            # Wake a permission wait before detach can resolve it as a denial.
            # The graph task then stops, and the exchange is not finished.
            self.approval_broker.cancel_waits()
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.approval_broker.detach()

    async def _pump_graph_stream(
        self,
        message: str,
        model_messages: list,
        stored: list,
        session_id: Optional[str],
        events: asyncio.Queue,
    ) -> None:
        """Run the graph and push text or errors onto `events`.

        Tool calls that need approval push onto this same queue from the
        broker, so the HTTP handler can emit them while the tool waits.
        The stored list is the prepared session, not the graph transcript.
        """
        full_content = ""
        usage = None
        try:
            async for msg, _metadata in self.graph.astream(
                {"messages": model_messages},
                stream_mode="messages",
            ):
                text = _chunk_text(msg)
                if text:
                    full_content += text
                    await events.put(("text", text))
                # The last chunk that carries usage wins. Earlier chunks
                # often omit it. The next turn's context_size report reads this.
                chunk_usage = usage_metadata(msg)
                if chunk_usage is not None:
                    usage = chunk_usage
            self._finish_turn(session_id, stored, full_content, usage)
            asyncio.create_task(
                self.memory.record(message, full_content, f"stream_exchange_{len(stored)//2}")
            )
            await events.put(("done", None))
        except asyncio.CancelledError:
            self._keep_partial(session_id, stored, full_content)
            raise
        except Exception as exc:
            await events.put(("error", str(exc)))
    
    async def _echo_response_stream(self, message: str) -> AsyncGenerator[str, None]:
        """Generate an echo response with word-by-word streaming simulation."""
        response = self._echo_response(message)
        words = response.split(" ")
        for i, word in enumerate(words):
            if i > 0:
                yield " "
            yield word
            await asyncio.sleep(0.03)  # Small delay for streaming effect
    
    def _echo_response(self, message: str) -> str:
        """Generate an echo response when LLM is not available."""
        if message.lower() in ['hi', 'hello', 'hey']:
            return f"Hello! I'm {self.config.name}. How can I help you today?"
        
        if 'tool' in message.lower():
            builtin_tools = self.config.tools.get("builtin", [])
            if not isinstance(builtin_tools, list):
                builtin_tools = []
            names = [str(name) for name in builtin_tools]
            names.extend(tool.name for tool in self.mcp_tools)
            return f"I have these tools available: {', '.join(names)}"
        
        if 'help' in message.lower():
            return (
                f"I'm {self.config.name}. I can:\n"
                f"- Run bash commands\n"
                f"- Read files\n"
                f"- Search for files\n"
                f"\nWhat would you like me to do?"
            )
        
        env_name = self._llm_env_var()
        return f"You said: {message}\n\n(I'm a demo agent - set {env_name} for full LLM capabilities)"
    
    def context_report(self, session_id: Optional[str] = None) -> str:
        """Size of the in-process session. Echo mode has no graph to call the tool."""
        self._remember_system_prompt()
        session_id = self._normalize_session_id(session_id)
        if session_id is None:
            messages = self.chat_history
        else:
            messages = self.session_histories.get(session_id) or []
        return render_report(
            list(messages),
            self._rendered_system_prompt(),
            token_budget=current_token_budget(),
            window=current_window(),
        )

    def get_agent_card(self) -> Dict[str, Any]:
        """Return AgentCard for A2A discoverability."""
        return {
            "protocolVersion": "0.2.9",
            "name": self.config.name,
            "description": self.config.description,
            "url": f"http://localhost/",
            "version": self.config.version,
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
                "stateTransitionHistory": True,
                "chatAgent": True,
            },
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": self.config.agent_card_skills(),
        }
