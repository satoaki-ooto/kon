"""
Context compaction for long sessions.

When token usage exceeds the usable context window, send the pre-cut portion of the compacted
conversation view to the LLM with a summarization prompt, then store the summary
as a CompactionEntry. Session.messages returns the latest summary pair followed by
retained and subsequent messages, so repeated compactions summarize
that compacted view iteratively instead of resending discarded raw history.

Overflow formula:
    total_tokens >= context_window - min(buffer_tokens, max_output_tokens, context_window // 4)
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from ..core.types import (
    AssistantMessage,
    Message,
    ToolCall,
    ToolDefinition,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from ..llm.base import BaseProvider
from ..session import (
    CompactedView,
    CompactionEntry,
    MessageEntry,
    RetentionBoundary,
    SessionEntry,
    build_compacted_view,
)
from .completion import collect_completed_text
from .token_estimation import ContextCalibration, calibrate_context, estimate_text_tokens

_SUMMARY_TEMPLATE = """---
## Goal

[What goal(s) is the user trying to accomplish?]

## Instructions

- [What important instructions did the user give you that are relevant]
- [If there is a plan or spec, include information about it
  so next agent can continue using it]

## Discoveries

[What notable things were learned during this conversation that would
be useful for the next agent to know when continuing the work]

## Accomplished

[What work has been completed, what work is still in progress,
and what work is left?]

## Relevant files / directories

[Construct a structured list of relevant files that have been read,
edited, or created that pertain to the task at hand. If all the files
in a directory are relevant, include the path to the directory.]
---"""

SUMMARIZATION_PROMPT = f"""Provide a detailed prompt for continuing our \
conversation above. Focus on information that would be helpful for \
continuing the conversation, including what we did, what we're doing, \
which files we're working on, and what we're going to do next. \
The summary that you construct will be used so that another agent \
can read it and continue the work.

When constructing the summary, try to stick to this template:
{_SUMMARY_TEMPLATE}"""


UPDATE_SUMMARIZATION_PROMPT = f"""The conversation above begins with an earlier summary \
pair — a synthetic user question and the assistant's previous summary — followed \
by subsequent messages. Update and integrate the previous summary with the new \
progress, discoveries, accomplished work, remaining steps, and relevant \
files/directories, preserving still-relevant earlier context while removing \
obsolete details.

When constructing the updated summary, try to stick to this template:
{_SUMMARY_TEMPLATE}"""


@dataclass(frozen=True)
class CompactionInput:
    messages: list[Message]
    prompt: str
    is_update: bool


class _CompactionSession(Protocol):
    @property
    def messages(self) -> list[Message]: ...

    @property
    def has_compaction(self) -> bool: ...


def prepare_compaction_input(session: _CompactionSession) -> CompactionInput:
    is_update = session.has_compaction
    prompt = UPDATE_SUMMARIZATION_PROMPT if is_update else SUMMARIZATION_PROMPT
    return CompactionInput(messages=session.messages, prompt=prompt, is_update=is_update)


# Margin reserved on top of the estimated summary input strictly for
# tokenization rounding; the summarization instruction is already charged in
# the input estimate. Keeps the summary request from spilling a token over
# the context window (e.g. a 1-token 400 against vLLM).
_SUMMARY_MARGIN = 256


@dataclass(frozen=True)
class RequestBudget:
    input_estimate: int
    output_cap: int
    max_tokens: int | None


def summary_output_cap(
    context_window: int | None, provider_max_tokens: int | None, buffer_tokens: int
) -> int:
    """Resolve output cap R: fitted provider cap when set, else buffer_tokens."""
    if provider_max_tokens is not None and provider_max_tokens > 0:
        if context_window is not None:
            return fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)
        return provider_max_tokens
    return buffer_tokens


def summary_max_tokens(
    context_window: int | None, input_estimate: int, provider_max_tokens: int | None
) -> int | None:
    """Clamp the summary request's output budget so input + output fits the window.

    ``input_estimate`` approximates the calibrated size of the summarization
    request input (selected messages, system/tool overhead, and the exact
    instruction). Returns ``None`` (use the provider default) when the window
    is unknown or already exhausted, since nothing sensible can be done there
    without chunked compaction.
    """
    if context_window is None:
        return None
    budget = context_window - input_estimate - _SUMMARY_MARGIN
    if budget <= 0:
        return None
    return (
        min(provider_max_tokens, budget)
        if provider_max_tokens and provider_max_tokens > 0
        else budget
    )


def calculate_request_budget(
    *,
    active_entries: Sequence[SessionEntry],
    view_messages: Sequence[Message],
    instruction: str,
    context_window: int | None,
    provider_max_tokens: int | None,
    buffer_tokens: int,
    selected_messages: Sequence[Message] | None = None,
    system_prompt: str | None = None,
    tools: Iterable[ToolDefinition] | None = None,
) -> RequestBudget:
    calibration = calibrate_context(
        active_entries, view_messages, system_prompt=system_prompt, tools=tools
    )
    request_messages = view_messages if selected_messages is None else selected_messages
    return _calibrated_budget(
        calibration,
        request_messages,
        instruction,
        context_window,
        provider_max_tokens,
        buffer_tokens,
    )


def _calibrated_budget(
    calibration: ContextCalibration,
    request_messages: Sequence[Message],
    instruction: str,
    context_window: int | None,
    provider_max_tokens: int | None,
    buffer_tokens: int,
) -> RequestBudget:
    input_estimate = calibration.estimate_view(request_messages) + estimate_text_tokens(
        instruction
    )
    output_cap = summary_output_cap(context_window, provider_max_tokens, buffer_tokens)
    max_tokens = summary_max_tokens(context_window, input_estimate, output_cap)
    return RequestBudget(
        input_estimate=input_estimate, output_cap=output_cap, max_tokens=max_tokens
    )


def fit_output_tokens(context_window: int, max_output_tokens: int, buffer_tokens: int) -> int:
    """Cap the output budget on windows too small for the usual compaction reserve.

    Without this, a small window (e.g. a 16k local model) is entirely reserved
    for output, leaving no room for input. Larger windows are unaffected.
    """
    small_window_reserve = max(1, context_window // 4)
    if small_window_reserve < min(buffer_tokens, max_output_tokens) or (
        max_output_tokens > context_window - max(buffer_tokens, 1)
    ):
        return min(max_output_tokens, small_window_reserve)
    return max_output_tokens


def is_overflow(
    usage: Usage, context_window: int, max_output_tokens: int, buffer_tokens: int
) -> bool:
    count = (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
    )
    reserved = min(buffer_tokens, max_output_tokens, context_window // 4)
    usable = context_window - reserved
    return count >= usable


# Fixed post-compaction text charged against the retained-turn budget: the
# synthetic summary-pair user prompt (session.py) and the continue-mode
# continuation message (loop.py). The assistant summary text itself is bounded
# by the output reserve R.
_SUMMARY_PAIR_USER_TEXT = "What did we do so far?"
CONTINUATION_MESSAGE_TEXT = (
    "Continue if you have next steps, or stop and ask for clarification if you"
    " are unsure how to proceed. If there is nothing to do don't add a large"
    " preamble, just summarise everything so far in 2-3 lines and be done."
)
FIXED_COMPACTION_OVERHEAD_TOKENS = estimate_text_tokens(
    _SUMMARY_PAIR_USER_TEXT
) + estimate_text_tokens(CONTINUATION_MESSAGE_TEXT)


def retained_turn_budget(
    *,
    context_window: int,
    max_output_tokens: int,
    provider_max_tokens: int | None,
    buffer_tokens: int,
    keep_recent_tokens: int,
    overhead_tokens: int = 0,
) -> int:
    """Calculate the maximum token budget for recent turns retained across compaction.

    ``max_output_tokens`` is the overflow limit shared with ``is_overflow()``;
    ``provider_max_tokens`` is the provider output cap feeding the reserve ``R``.
    """
    if keep_recent_tokens <= 0 or context_window <= 0:
        return 0

    safe_buffer = max(0, buffer_tokens)
    safe_max_output = max(0, max_output_tokens)
    output_reserve = summary_output_cap(context_window, provider_max_tokens, safe_buffer)
    reserved = min(safe_buffer, safe_max_output, context_window // 4)
    usable = context_window - reserved
    if usable <= 0:
        return 0

    remaining = (
        usable - max(0, overhead_tokens) - output_reserve - FIXED_COMPACTION_OVERHEAD_TOKENS
    )
    if remaining <= 0:
        return 0

    window_cap = (usable * 30) // 100
    return min(keep_recent_tokens, window_cap, remaining)


@dataclass(frozen=True)
class RetentionPlan:
    """Atomic partition of a CompactedView into summary input and retained turns."""

    summary_messages: tuple[Message, ...]
    retained_entries: tuple[MessageEntry, ...]
    kept_from_entry_id: str | None

    @property
    def retained_messages(self) -> tuple[Message, ...]:
        return tuple(entry.message for entry in self.retained_entries)


def select_recent_context(
    view: CompactedView, calibration: ContextCalibration, keep_budget: int
) -> RetentionPlan:
    """Partition ``view`` into pre-cut summary input and retained recent turns.

    Walks ``view.message_entries`` backward and keeps the oldest whole
    ``UserMessage`` turn whose complete calibrated suffix fits ``keep_budget``.
    Returns a no-retention plan (the full view as ``summary_messages``) when no
    consistent partition exists. Raises ``ValueError`` on structurally invalid
    input or an ambiguous selected boundary ID; never guesses an ID, splits a
    turn, or repairs history. Reference validation of historical
    ``kept_from_entry_id`` values stays with ``resolve_retention_boundary``.
    """
    if not isinstance(view, CompactedView):
        raise ValueError("view must be a CompactedView")
    if not isinstance(view.boundary, RetentionBoundary):
        raise ValueError("view.boundary must be a RetentionBoundary")

    summary_messages = view.summary_messages
    if not isinstance(summary_messages, tuple) or not all(
        isinstance(message, Message) for message in summary_messages
    ):
        raise ValueError("view.summary_messages must be a tuple of Message")
    latest_compaction = view.latest_compaction
    if latest_compaction is not None and not isinstance(latest_compaction, CompactionEntry):
        raise ValueError("view.latest_compaction must be a CompactionEntry or None")
    if latest_compaction is None:
        if summary_messages:
            raise ValueError("view.summary_messages must be empty without a compaction")
    elif not (
        len(summary_messages) == 2
        and isinstance(summary_messages[0], UserMessage)
        and isinstance(summary_messages[1], AssistantMessage)
    ):
        raise ValueError(
            "view.summary_messages must be the synthetic (UserMessage, AssistantMessage) pair"
        )

    entries = view.message_entries
    if not isinstance(entries, tuple) or not all(
        isinstance(entry, MessageEntry)
        and isinstance(entry.id, str)
        and isinstance(entry.message, Message)
        for entry in entries
    ):
        raise ValueError(
            "view.message_entries must be a tuple of MessageEntry with str id and Message"
        )

    if not isinstance(calibration, ContextCalibration):
        raise ValueError("calibration must be a ContextCalibration")
    for value in (
        calibration.observed_tokens,
        calibration.denominator_tokens,
        calibration.view_tokens,
        calibration.overhead_tokens,
    ):
        if type(value) is not int or value < 0:
            raise ValueError("ContextCalibration fields must be non-negative ints")

    if type(keep_budget) is not int:
        raise ValueError("keep_budget must be an int")

    all_messages = (*summary_messages, *(entry.message for entry in entries))
    if keep_budget <= 0 or not entries:
        return RetentionPlan(
            summary_messages=all_messages, retained_entries=(), kept_from_entry_id=None
        )

    cut_index: int | None = None
    for index in range(len(entries) - 1, -1, -1):
        if not isinstance(entries[index].message, UserMessage):
            continue
        suffix_messages = tuple(entry.message for entry in entries[index:])
        # deliberate: each candidate re-estimates its whole suffix, an O(turns^2)
        # cost bounded by small compaction views; if views ever grow large,
        # accumulate raw history tokens once and scale the total to preserve
        # ContextCalibration's single-ceiling rounding.
        suffix_tokens = calibration.estimate_messages(suffix_messages)
        if type(suffix_tokens) is not int or suffix_tokens < 0:
            raise ValueError("calibration.estimate_messages must return a non-negative int")
        if suffix_tokens > keep_budget:
            break
        cut_index = index

    if cut_index is None or cut_index == 0:
        return RetentionPlan(
            summary_messages=all_messages, retained_entries=(), kept_from_entry_id=None
        )

    candidate_id = entries[cut_index].id
    if candidate_id == "" or (
        sum(1 for entry in view.message_entries if entry.id == candidate_id) != 1
    ):
        raise ValueError("selected boundary entry ID must be non-empty and unique")

    seen_tool_call_ids: set[str] = set()
    for entry in entries[cut_index:]:
        message = entry.message
        if isinstance(message, AssistantMessage):
            seen_tool_call_ids.update(
                block.id for block in message.content if isinstance(block, ToolCall)
            )
        elif isinstance(message, ToolResultMessage) and (
            message.tool_call_id not in seen_tool_call_ids
        ):
            raise ValueError("Retained suffix contains a tool result without a matching tool call")

    return RetentionPlan(
        summary_messages=(*summary_messages, *(entry.message for entry in entries[:cut_index])),
        retained_entries=entries[cut_index:],
        kept_from_entry_id=candidate_id,
    )


@dataclass(frozen=True)
class CompactionPlan:
    retention: RetentionPlan
    prompt: str
    budget: RequestBudget


def prepare_compaction(
    active_entries: Sequence[SessionEntry],
    *,
    context_window: int | None,
    max_output_tokens: int,
    provider_max_tokens: int | None,
    buffer_tokens: int,
    keep_recent_tokens: int,
    system_prompt: str | None,
    tools: Iterable[ToolDefinition] | None,
) -> CompactionPlan:
    """Derive one retention-aware summary request from an active-branch snapshot.

    Builds the compacted view once, calibrates on the full view, sizes the
    retained-turn budget from the overflow limits, selects the whole-turn cut
    and prices only the pre-cut prefix (plus overhead and the exact
    instruction) against the context window.
    """
    view = build_compacted_view(active_entries)
    calibration = calibrate_context(
        active_entries, view.messages, system_prompt=system_prompt, tools=tools
    )
    keep_budget = retained_turn_budget(
        context_window=context_window or 0,
        max_output_tokens=max_output_tokens,
        provider_max_tokens=provider_max_tokens,
        buffer_tokens=buffer_tokens,
        keep_recent_tokens=keep_recent_tokens,
        overhead_tokens=calibration.estimate_overhead(),
    )
    retention = select_recent_context(view, calibration, keep_budget)
    prompt = UPDATE_SUMMARIZATION_PROMPT if view.latest_compaction else SUMMARIZATION_PROMPT
    budget = _calibrated_budget(
        calibration,
        retention.summary_messages,
        prompt,
        context_window,
        provider_max_tokens,
        buffer_tokens,
    )
    return CompactionPlan(retention, prompt, budget)


def _calculate_context_tokens(usage: Usage) -> int:
    return (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
    )


async def generate_summary(
    messages: Sequence[Message],
    provider: BaseProvider,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    *,
    prompt: str | None = None,
) -> str:
    """Send the given conversation view + summarization prompt to the LLM.

    ``prompt`` selects the summarization instruction appended after ``messages``;
    it defaults to ``SUMMARIZATION_PROMPT`` when not provided.
    """
    summary_prompt = prompt if prompt is not None else SUMMARIZATION_PROMPT
    summary_messages: list[Message] = [*messages, UserMessage(content=summary_prompt)]

    stream = await provider.stream(
        summary_messages, system_prompt=system_prompt, tools=None, max_tokens=max_tokens
    )

    return await collect_completed_text(stream, "Summary")
