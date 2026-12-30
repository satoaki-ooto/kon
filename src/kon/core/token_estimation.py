"""Provider-independent estimates for compaction input budgets.

Estimate one token per four Unicode code points. Round up once per message,
system prompt or tool definition so splitting text into blocks costs nothing.
Each image adds 1,600 tokens. Omit framing, IDs, signatures, UI metadata and usage.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ..session import CompactionEntry, MessageEntry, SessionEntry
from .types import (
    AssistantMessage,
    ImageContent,
    Message,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolDefinition,
    Usage,
)

# A rough allowance for a full-size screenshot, independent of base64 size or compression.
_IMAGE_TOKENS = 1_600


def _tokens_for_chars(count: int) -> int:
    return (count + 3) // 4


def estimate_text_tokens(text: str | None) -> int:
    return _tokens_for_chars(len(text or ""))


def estimate_message_tokens(message: Message) -> int:
    if isinstance(message.content, str):
        return estimate_text_tokens(message.content)

    chars = 0
    images = 0
    for block in message.content:
        if isinstance(block, TextContent):
            chars += len(block.text)
        elif isinstance(block, ThinkingContent):
            chars += len(block.thinking)
        elif isinstance(block, ToolCall):
            arguments = json.dumps(block.arguments, ensure_ascii=False, separators=(",", ":"))
            chars += len(block.name) + len(arguments)
        elif isinstance(block, ImageContent):
            images += 1
    return _tokens_for_chars(chars) + images * _IMAGE_TOKENS


def estimate_history_tokens(messages: Iterable[Message]) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def estimate_tool_tokens(tools: Iterable[ToolDefinition] | None) -> int:
    return sum(estimate_text_tokens(tool.model_dump_json()) for tool in tools or ())


def _latest_compaction_index(entries: Sequence[SessionEntry]) -> int:
    for i in range(len(entries) - 1, -1, -1):
        if isinstance(entries[i], CompactionEntry):
            return i
    return -1


def _interval_observation(interval_entries: Sequence[SessionEntry]) -> tuple[int, Usage] | None:
    """Index and usage of the latest usable assistant message in the interval.

    Entries before the interval's CompactionEntry are never inspected, so
    pre-compaction and sibling-branch usage cannot leak into a fresh interval.
    """
    for i in range(len(interval_entries) - 1, -1, -1):
        entry = interval_entries[i]
        if not isinstance(entry, MessageEntry) or not isinstance(entry.message, AssistantMessage):
            continue
        usage = entry.message.usage
        if usage is not None and usage.total_tokens > 0:
            return i, usage
    return None


def latest_interval_usage(active_entries: Sequence[SessionEntry]) -> Usage | None:
    """Latest usable assistant usage on the active branch since the last compaction.

    Stops at the most recent CompactionEntry so a fresh interval never inherits
    pre-compaction token counts, and skips assistant entries whose usage is
    missing or non-positive (interrupted turns, unpopulated Usage()).
    """
    interval = active_entries[_latest_compaction_index(active_entries) + 1 :]
    observation = _interval_observation(interval)
    return observation[1] if observation is not None else None


@dataclass(frozen=True)
class ContextCalibration:
    """Conservative token estimates for the current compaction interval.

    `observed_tokens` is the provider-reported total of the latest usable
    assistant request in the interval; `denominator_tokens` is the heuristic
    estimate of exactly what that request contained (system_prompt + tools +
    the view prefix measured at observation time). Provider usage already
    counts prompt overhead, so keeping overhead inside the denominator keeps
    the scale honest instead of inflating it, and estimates never add it a
    second time. Messages appended after the latest observation (tool results,
    usage-less turns) sit outside the denominator and are charged exactly once
    through `view_tokens`.
    """

    observed_tokens: int
    denominator_tokens: int
    view_tokens: int
    overhead_tokens: int

    def scale_tokens(self, tokens: int) -> int:
        # Exact integer ceiling avoids float overshoot (e.g. 7 * (29 / 7)).
        if tokens <= 0:
            return 0
        if self.observed_tokens > self.denominator_tokens > 0:
            return (
                tokens * self.observed_tokens + self.denominator_tokens - 1
            ) // self.denominator_tokens
        return tokens

    def estimate_view(self, messages: Iterable[Message] | None = None) -> int:
        """Estimate a full request view; defaults to the view given at calibration."""
        if messages is None:
            return self.scale_tokens(self.view_tokens)
        return self.scale_tokens(self.overhead_tokens + estimate_history_tokens(messages))

    def estimate_messages(self, messages: Iterable[Message]) -> int:
        """Estimate a candidate message suffix; prompt overhead stays excluded."""
        return self.scale_tokens(estimate_history_tokens(messages))

    def estimate_overhead(self) -> int:
        """Estimate the calibrated system_prompt + tools budget on its own."""
        return self.scale_tokens(self.overhead_tokens)


def _measured_denominator(
    view_messages: Sequence[Message],
    interval_entries: Sequence[SessionEntry],
    observation: tuple[int, Usage] | None,
    overhead_tokens: int,
) -> int:
    """Heuristic tokens of exactly what the observed request contained, else 0.

    The view tail of length unmeasured_count holds the post-observation
    messages; everything before it was measured by observed_tokens. A
    non-positive result disables calibration (scale falls back to 1.0).
    """
    if observation is None:
        return 0
    obs_idx = observation[0]
    unmeasured_count = sum(
        1 for e in interval_entries[obs_idx + 1 :] if isinstance(e, MessageEntry)
    )
    measured_count = len(view_messages) - unmeasured_count
    if measured_count <= 0:
        return 0
    denominator = overhead_tokens + estimate_history_tokens(view_messages[:measured_count])
    return denominator if denominator > 0 else 0


def calibrate_context(
    active_entries: Sequence[SessionEntry],
    view_messages: Sequence[Message],
    *,
    system_prompt: str | None = None,
    tools: Iterable[ToolDefinition] | None = None,
) -> ContextCalibration:
    interval_entries = active_entries[_latest_compaction_index(active_entries) + 1 :]
    observation = _interval_observation(interval_entries)
    overhead_tokens = estimate_text_tokens(system_prompt) + estimate_tool_tokens(tools)
    return ContextCalibration(
        observed_tokens=observation[1].total_tokens if observation is not None else 0,
        denominator_tokens=_measured_denominator(
            view_messages, interval_entries, observation, overhead_tokens
        ),
        view_tokens=overhead_tokens + estimate_history_tokens(view_messages),
        overhead_tokens=overhead_tokens,
    )
