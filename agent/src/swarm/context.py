"""Budget worker context without discarding a fresh batch of observations."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from src.agent.context_budget import CompactionBudget, ContextMeter, estimate_tokens, resolve_window
from src.agent.result_artifacts import save_result_parts
from src.config.accessor import get_env_config
from src.config.limits import TOOL_RESULT_LIMIT
from src.tools.redaction import redact_tool_result

logger = logging.getLogger(__name__)
_OFFLOADED = "[Worker context result saved: "
_OFFLOADED_FILE = "[Worker context file saved: "

#: Fraction of the compaction trigger that a compaction pass must reach.
#:
#: Compacting exactly onto the trigger threshold makes the very next iteration
#: cross it again: every crossing rewrites the message prefix, which
#: invalidates the provider's prompt cache and forces a full re-prefill on the
#: next model call. Measured on a live TCB review run, the worker offloaded
#: on 7 of 8 consecutive iterations and the re-prefills cost about 30% of the
#: role's wall clock. Leaving headroom amortizes one rewrite over many
#: iterations instead of paying for one every iteration.
COMPACT_HEADROOM = 0.6

#: Target for an emergency compaction, as a fraction of the hard prompt limit.
#:
#: A worker whose prompt outgrew the window between two normal compaction
#: passes used to fail outright with `token_limit`. Measured on a live TCB
#: review, the critical reviewer died this way at 104,887 prompt tokens
#: against a 102,400 limit: its whole task was lost to a size check.
EMERGENCY_HEADROOM = 0.5

#: Smallest result an emergency compaction may offload.
#:
#: The normal pass skips results under a tenth of the delivery limit, but a
#: transcript made of dozens of small results still overflows: on the live
#: TCB review that killed the domain analyst, all 78 tool results were under
#: 1,000 characters, so the emergency pass had nothing it was allowed to
#: remove.
EMERGENCY_MIN_CHARS = 200


def _result_marker(paths: list[str]) -> str:
    """Marker for an offloaded tool result the model may still need."""
    return (
        f'{_OFFLOADED}{json.dumps(paths)}] This result was returned earlier, not missing. '
        'Use read_file on these parts in order to recover it; do not refetch external '
        'data just because its earlier result was moved out of context.'
    )


def _short_marker(paths: list[str]) -> str:
    """Compact marker for an emergency offload.

    The ordinary marker explains how to recover the result, which costs more
    characters than a small result holds: offloading a 600-character result
    with it would free almost nothing. An emergency pass needs the bytes, not
    the explanation.
    """
    return f'[Worker context result moved: {json.dumps(paths)}]'


def _file_marker(paths: list[str]) -> str:
    """Marker for an offloaded file read.

    A file read is the recovery path for an earlier offload. Telling the model
    to read the recovered file again would restart the cycle
    offload -> read -> offload, so this marker states that the content was
    already read and asks for a re-read only when the analysis still needs it.
    """
    return (
        f'{_OFFLOADED_FILE}{json.dumps(paths)}] This file was read earlier; its text is no '
        'longer in context. Re-read the file only if your analysis still needs it — do not '
        'read it back just to restore context.'
    )


class WorkerContext:
    """Track real prompt size and save old observations before removing them.

    A result stays visible for at least one successful model request. Under
    pressure, older results may move to readable files inside this worker's
    workspace. Neither a tool count nor a batch position implies obsolescence.
    """

    def __init__(self, *, model: str, artifact_dir: Path, can_read_files: bool) -> None:
        cfg = get_env_config()
        self.window, self.window_source = resolve_window(
            cfg.llm.langchain_provider, model or cfg.llm.langchain_model_name,
            env_window=cfg.agent_tuning.vibe_trading_context_window,
        )
        self.max_tokens = cfg.agent_tuning.vibe_trading_context_max_tokens
        # The swarm worker owns one compaction layer, so it needs the
        # provider's real tokenization to compact before the request is
        # rejected: a local chars/4 estimate was 2x optimistic on the
        # Vietnamese research prompts that killed two roles.
        self.meter = ContextMeter(learn_ratio=True)
        self.artifact_dir = artifact_dir.resolve()
        self.can_read_files = can_read_files
        self.pending: set[str] = set()

    def budget(self, messages: list[dict], tools: list[dict] | None) -> CompactionBudget:
        """Return the same window/cost ceiling used by the main agent."""
        return CompactionBudget(
            window=self.window, source=self.window_source, max_tokens=self.max_tokens,
            static_tokens=self.meter.static(messages, estimate_tokens(tools or [])),
        )

    def tokens(self, messages: list[dict], tools: list[dict] | None) -> int:
        """Estimate the next request from the last provider input-token count."""
        return self.meter.tokens(messages, estimate_tokens(tools or []))

    def observe(self, messages: list[dict], tools: list[dict] | None, usage: dict | None) -> None:
        """Record a successful request; its pending results have now been seen."""
        self.meter.observe((usage or {}).get('input_tokens'), messages,
                           tool_schema_tokens=estimate_tokens(tools or []))
        self.pending.clear()

    def compact(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        *,
        target_tokens: int | None = None,
        include_pending: bool = False,
        min_chars: int | None = None,
        short_marker: bool = False,
    ) -> list[dict[str, Any]]:
        """Offload only old results needed to get below the pressure threshold.

        Args:
            messages: Mutable current worker conversation.
            tools: Exact schemas for the next model request.
            target_tokens: Explicit target for an emergency pass. When given,
                the pass runs even if the prompt is under the normal trigger —
                used when the prompt outgrew the window between two passes.
            include_pending: Allow offloading results no model request has
                carried yet. Only an emergency pass may do this: the fresh
                batch is normally protected, but a prompt over the hard limit
                has to give something up or the whole task is lost.
            min_chars: Smallest result worth offloading. The normal pass skips
                results below a tenth of the delivery limit, because saving a
                tiny result costs more than it saves. An emergency pass lowers
                the floor: a transcript made of many small results still
                overflows, and each of them is bytes the worker no longer has
                to carry.
            short_marker: Leave a compact marker instead of the full recovery
                instruction. An emergency pass needs the bytes, and the full
                marker is longer than a small result holds.

        Returns:
            Receipts for results successfully saved to disk. An unavailable
            reader or failed write leaves the original result in context.
        """
        budget = self.budget(messages, tools)
        trigger = min(budget.micro_at, budget.total)
        if not self.can_read_files:
            return []
        if target_tokens is None:
            if self.tokens(messages, tools) <= trigger:
                return []
            # Leave headroom below the trigger instead of stopping exactly on
            # it: stopping on the threshold makes the next iteration cross it
            # again, and each crossing rewrites the message prefix — which
            # invalidates the provider's prompt cache and costs a full
            # re-prefill next call.
            target = max(1, int(trigger * COMPACT_HEADROOM))
        else:
            target = max(1, int(target_tokens))
        floor = TOOL_RESULT_LIMIT // 10 if min_chars is None else max(1, int(min_chars))
        receipts = []
        for message in messages:
            if self.tokens(messages, tools) <= target:
                break
            content = message.get('content')
            call_id = message.get('tool_call_id')
            if (message.get('role') != 'tool'
                    or (call_id in self.pending and not include_pending)
                    or not isinstance(content, str) or content.startswith(_OFFLOADED)
                    or content.startswith(_OFFLOADED_FILE)):
                continue
            digest = hashlib.sha256(content.encode()).hexdigest()
            if len(content) < floor:
                continue
            try:
                paths = self._save_result(redact_tool_result(content), digest)
            except (OSError, ValueError):
                logger.warning('Could not preserve worker context result', exc_info=True)
                continue
            marker = (
                _short_marker(paths) if short_marker
                else _file_marker(paths) if message.get('name') == 'read_file'
                else _result_marker(paths)
            )
            if len(content) <= len(marker):
                continue
            message['content'] = marker
            receipts.append({'tool_call_id': call_id, 'paths': paths, 'characters': len(content)})
        return receipts

    def _save_result(self, content: str, digest: str) -> list[str]:
        """Save parts that fit through the real read_file result envelope.

        JSON escaping and the path count toward the shared result cap. Splitting
        prevents a successfully saved observation from being truncated again
        when the model reads it back. Existing symlinks cannot redirect writes.
        """
        return save_result_parts(
            content, self.artifact_dir / "context-results" / digest, self.artifact_dir,
        )
