"""
Run the agent loop and stream events for the UI.

Each turn runs `run_single_turn()`, forwards turn/tool events immediately, persists assistant/tool
messages to the session, and decides whether to continue. After every turn, overflow compaction
may run and emit its own start/end events so the UI can reflect that state in real time.

The loop ends on stop/error/interruption, compaction pause mode, or max turns.
"""

import asyncio
import os
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime

from . import config as kon_config
from .async_utils import sleep_or_cancel
from .context import Context, formatted_agent_mds, formatted_git_context, formatted_skills
from .core.compaction import (
    CONTINUATION_MESSAGE_TEXT,
    generate_summary,
    is_overflow,
    prepare_compaction,
)
from .core.errors import format_error
from .core.system_prompt import ENV_HEADING, join_system_prompt
from .core.token_estimation import latest_interval_usage
from .core.types import (
    ImageContent,
    Message,
    StopReason,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from .events import (
    AgentEndEvent,
    AgentStartEvent,
    CompactionEndEvent,
    CompactionStartEvent,
    ErrorEvent,
    Event,
    InterruptedEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from .llm import BaseProvider
from .session import Session
from .tools import BaseTool, get_tool_definitions
from .turn import run_single_turn


def build_system_prompt(
    cwd: str, context: Context | None = None, tools: Sequence[BaseTool] | None = None
) -> str:
    now = datetime.now()
    date = now.strftime("%A, %Y-%m-%d")

    if context is None:
        context = Context.load(cwd)

    static = kon_config.llm.system_prompt.content

    if tools:
        guidelines: list[str] = []
        seen_guidelines: set[str] = set()
        for tool in tools:
            for guideline in tool.prompt_guidelines:
                if guideline in seen_guidelines:
                    continue
                guidelines.append(guideline)
                seen_guidelines.add(guideline)
        if guidelines:
            static += "\n\n# Tool usage\n\n- " + "\n- ".join(guidelines)

    if context.agents_files:
        static += "\n\n" + formatted_agent_mds(context.agents_files)

    if context.skills:
        static += "\n\n" + formatted_skills(context.skills)

    dynamic = f"{ENV_HEADING}\n\nCurrent date: {date}\nCurrent working directory: {cwd}"

    if kon_config.llm.system_prompt.git_context:
        git_context = formatted_git_context(cwd)
        if git_context:
            dynamic += "\n\n" + git_context

    return join_system_prompt(static, dynamic)


@dataclass
class AgentConfig:
    context_window: int | None = None
    max_output_tokens: int | None = None


class Agent:
    def __init__(
        self,
        provider: BaseProvider,
        tools: list[BaseTool],
        session: Session,
        cwd: str | None = None,
        context: Context | None = None,
        system_prompt: str | None = None,
        config: AgentConfig | None = None,
    ):
        self.provider = provider
        self.tools = tools
        self.session = session
        self.config = config or AgentConfig()
        self._cwd = cwd or os.getcwd()
        self._context = context or Context.load(self._cwd)
        self._system_prompt = (
            system_prompt
            if system_prompt is not None
            else build_system_prompt(self._cwd, self._context, tools=tools)
        )
        self._run_usage = Usage()

    @property
    def context(self) -> Context:
        return self._context

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    def apply_context(self, context: Context, system_prompt: str) -> None:
        self._context = context
        self._system_prompt = system_prompt

    @property
    def messages(self) -> list[Message]:
        return self.session.messages

    def _add_usage(self, usage: Usage | None) -> None:
        if usage:
            self._run_usage.input_tokens += usage.input_tokens
            self._run_usage.output_tokens += usage.output_tokens
            self._run_usage.cache_read_tokens += usage.cache_read_tokens
            self._run_usage.cache_write_tokens += usage.cache_write_tokens

    async def run(
        self,
        query: str,
        images: list[ImageContent] | None = None,
        cancel_event: asyncio.Event | None = None,
        steer_event: asyncio.Event | None = None,
    ) -> AsyncIterator[Event]:
        self._run_usage = Usage()

        if images:
            if any(image.display_name for image in images):
                user_content = []
                image_index = 0
                cursor = 0
                for match in re.finditer(r"\[Image #\d+ [^\]\n]+\]", query):
                    if match.start() > cursor:
                        user_content.append(TextContent(text=query[cursor : match.start()]))
                    if image_index < len(images):
                        user_content.append(images[image_index])
                        image_index += 1
                    cursor = match.end()
                if cursor < len(query):
                    user_content.append(TextContent(text=query[cursor:]))
                user_content.extend(images[image_index:])
            else:
                user_content = [TextContent(text=query), *images]
            user_message = UserMessage(content=user_content)
        else:
            user_message = UserMessage(content=query)

        self.session.append_message(user_message)

        yield AgentStartEvent()

        turn = 0
        stop_reason = StopReason.STOP
        was_interrupted = False
        did_compact = False

        system_prompt = self._system_prompt

        try:
            max_turns = kon_config.agent.max_turns
            while turn < max_turns:
                if cancel_event and cancel_event.is_set():
                    was_interrupted = True
                    stop_reason = StopReason.INTERRUPTED
                    yield InterruptedEvent(message="Interrupted by user")
                    break

                if steer_event and steer_event.is_set():
                    stop_reason = StopReason.STEER
                    break

                turn += 1
                yield TurnStartEvent(turn=turn)

                messages = self.session.messages
                tool_results: list[ToolResultMessage] = []
                async for event in run_single_turn(
                    provider=self.provider,
                    messages=messages,
                    tools=self.tools,
                    system_prompt=system_prompt,
                    turn=turn,
                    cancel_event=cancel_event,
                ):
                    yield event

                    if isinstance(event, TurnEndEvent):
                        if event.assistant_message:
                            self._add_usage(event.assistant_message.usage)
                            self.session.append_message(event.assistant_message)
                        tool_results = event.tool_results
                        stop_reason = event.stop_reason
                        for result in tool_results:
                            self.session.append_message(result)
                    elif isinstance(event, InterruptedEvent):
                        was_interrupted = True

                if was_interrupted or stop_reason == StopReason.INTERRUPTED:
                    stop_reason = StopReason.INTERRUPTED
                    break

                if steer_event and steer_event.is_set():
                    stop_reason = StopReason.STEER
                    break

                cooldown = kon_config.agent.turn_cooldown_seconds
                if cooldown > 0 and await sleep_or_cancel(cooldown, cancel_event):
                    stop_reason = StopReason.INTERRUPTED
                    yield InterruptedEvent(message="Interrupted by user")
                    break

                # The model finished right after a compaction. If it still overflows,
                # compacting again can't free space and would loop until max_turns.
                if did_compact and stop_reason != StopReason.TOOL_USE:
                    break

                # If we already compacted and the very next turn still overflows,
                # compaction didn't free enough space (e.g. prompt+tools exceed a tiny
                # window). Skip re-compacting until usage drops below the threshold.
                if did_compact:
                    if not self._is_context_overflow():
                        did_compact = False
                else:
                    # Check for context overflow after each turn.
                    # We iterate events instead of awaiting a single compaction result so
                    # CompactionStartEvent can be forwarded immediately and the UI can
                    # render a "compacting" state while summary generation is running.
                    async for compaction_event in self._check_compaction(
                        stop_reason, system_prompt, cancel_event
                    ):
                        yield compaction_event
                        if (
                            isinstance(compaction_event, CompactionEndEvent)
                            and not compaction_event.aborted
                        ):
                            did_compact = True
                    # The turn already ended STOP, so without this check an Esc
                    # during the compaction retry would end the run STOP and the
                    # UI would take the next queued prompt.
                    if cancel_event and cancel_event.is_set():
                        was_interrupted = True
                        stop_reason = StopReason.INTERRUPTED
                        yield InterruptedEvent(message="Interrupted by user")
                        break
                    if did_compact:
                        if kon_config.compaction.on_overflow == "pause":
                            break
                        # Continue mode: synthetic user message was injected, continue loop
                        continue

                if stop_reason != StopReason.TOOL_USE:
                    break

            if turn >= max_turns and not was_interrupted and stop_reason == StopReason.TOOL_USE:
                stop_reason = StopReason.LENGTH

        except Exception as e:  # intentionally broad — top-level boundary; crash = broken TUI
            yield ErrorEvent(error=format_error(e))
            stop_reason = StopReason.ERROR

        yield AgentEndEvent(stop_reason=stop_reason, total_turns=turn, total_usage=self._run_usage)

    def _latest_assistant_usage(self) -> Usage | None:
        return latest_interval_usage(self.session.active_entries)

    def _is_context_overflow(self) -> bool:
        last_usage = self._latest_assistant_usage()
        if last_usage is None:
            return False
        context_window = self.config.context_window or kon_config.agent.default_context_window
        max_output = self.config.max_output_tokens or self.provider.config.max_tokens or 0
        buffer_tokens = kon_config.compaction.buffer_tokens
        return is_overflow(last_usage, context_window, max_output, buffer_tokens)

    async def _check_compaction(
        self, stop_reason: StopReason, system_prompt: str, cancel_event: asyncio.Event | None
    ) -> AsyncIterator[CompactionStartEvent | CompactionEndEvent]:
        if stop_reason == StopReason.ERROR:
            return

        active_entries = self.session.active_entries
        last_usage = latest_interval_usage(active_entries)
        if last_usage is None:
            return

        context_window = self.config.context_window or kon_config.agent.default_context_window
        max_output = self.config.max_output_tokens or self.provider.config.max_tokens or 0
        buffer_tokens = kon_config.compaction.buffer_tokens

        if not is_overflow(last_usage, context_window, max_output, buffer_tokens):
            return

        if cancel_event and cancel_event.is_set():
            return

        tokens_before = (
            last_usage.input_tokens
            + last_usage.output_tokens
            + last_usage.cache_read_tokens
            + last_usage.cache_write_tokens
        )

        # Yield start event immediately so UI can show status
        yield CompactionStartEvent()

        try:
            # Summarize only the pre-cut prefix of the compacted view so repeated
            # compactions stay bounded; retained recent turns keep their real IDs.
            # Clamp the output budget so input + output can't exceed the context
            # window (a default-budget summary request can otherwise 400 by a token).
            tool_defs = get_tool_definitions(self.tools) if self.tools else None
            plan = prepare_compaction(
                active_entries,
                context_window=context_window,
                max_output_tokens=max_output,
                provider_max_tokens=self.provider.config.max_tokens,
                buffer_tokens=buffer_tokens,
                keep_recent_tokens=kon_config.compaction.keep_recent_tokens,
                system_prompt=system_prompt,
                tools=tool_defs,
            )
            summary = await generate_summary(
                plan.retention.summary_messages,
                self.provider,
                system_prompt,
                max_tokens=plan.budget.max_tokens,
                prompt=plan.prompt,
                tools=tool_defs,
                cancel_event=cancel_event,
            )
        except Exception as e:
            yield CompactionEndEvent(
                tokens_before=tokens_before, aborted=True, reason=format_error(e)
            )
            return

        try:
            self.session.append_compaction_persisted(
                summary=summary,
                kept_from_entry_id=plan.retention.kept_from_entry_id,
                tokens_before=tokens_before,
            )
        except Exception as e:
            yield CompactionEndEvent(
                tokens_before=tokens_before, aborted=True, reason=format_error(e)
            )
            raise

        yield CompactionEndEvent(tokens_before=tokens_before)

        # In continue mode, inject synthetic continue message. The compaction is
        # already confirmed, so a failure here must surface as a fatal error.
        if kon_config.compaction.on_overflow == "continue":
            try:
                self.session.append_message_persisted(
                    UserMessage(content=CONTINUATION_MESSAGE_TEXT)
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Compaction saved but continuation failed: {format_error(exc)}"
                ) from exc
