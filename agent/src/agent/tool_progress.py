"""Per-run tool observations, independent of the activity watchdog."""

from __future__ import annotations

import hashlib
import json
from collections import Counter

NO_PROGRESS_LIMIT = 8
#: Identical failures tolerated before an exact repeat is refused. Blocking
#: on the FIRST one makes a transient failure permanent: a rate limit, a
#: network blip or the 1800s tool timeout says nothing about the arguments,
#: and only a successful *mutating* call clears the ledger -- which a pure
#: research run may never make. The second identical failure is the one that
#: shows the call itself is the problem. #1353's loop reissued the same
#: rejected path ~35 times, so a threshold of 2 still kills it well inside
#: NO_PROGRESS_LIMIT.
FAILURE_BLOCK_THRESHOLD = 2
#: How many times the *same kind* of failure may recur on one tool without a
#: new observation before the run must change approach. The exact-argument block above
#: cannot catch a loop where every attempt fixes one field and fails on the
#: next (the screenshot's export loop: market -> value type -> source_ids ->
#: input_keys -> as_of, seven different payloads, one failure class). The
#: fingerprint groups by tool + error code so that family is caught too.
FAILURE_FAMILY_BLOCK_THRESHOLD = 4
#: Error codes that describe a repairable payload shape rather than a broken
#: tool or a missing file. They are the codes a repair loop produces.
_REPAIRABLE_ERROR_CODES = frozenset({
    "SCHEMA_VALIDATION_FAILED",
    "EVIDENCE_VALIDATION_FAILED",
    "INVALID_PAYLOAD",
    "INVALID_FORMAT",
    "MISSING_FORMATS",
    # The export loop hit this code most often, and it was invisible to the
    # repair budget: a run could rotate schema -> evidence -> incomplete
    # source and never accumulate one family.
    "SOURCE_READ_INCOMPLETE",
})
#: How many repair failures of one tool may accumulate before the tool is
#: blocked, whatever failure class they belong to. A repair loop that rotates
#: failure codes is still one loop: on a live TCB run the export was called
#: six times with three different codes and never got closer to a file.
FAILURE_TOOL_BLOCK_THRESHOLD = 6
#: Missing capabilities make an identical retry unproductive; another
#: issuer or source may still be available through the same tool.
TERMINAL_ERROR_CODES = frozenset({
    "statement_source_not_configured",
})
#: What to do when one failure family runs out of repair budget. The generic
#: sentence told the model to "check the schema", which is the wrong move for
#: a read that never finished: the fix is to read the range that is still
#: owed, or to drop that source and its claims and export what is proven.
FAMILY_REMEDIES = {
    "SOURCE_READ_INCOMPLETE": (
        "Các tài liệu bạn trích dẫn chưa được đọc hết. Đọc nốt đúng khoảng còn "
        "thiếu theo next_step (offset là ký tự đầu tiên còn nợ, không phải cuối "
        "lần đọc trước), hoặc bỏ các nguồn đó cùng mọi kết luận lấy từ chúng khỏi "
        "báo cáo rồi xuất lại. Không sửa lại payload y như cũ."
    ),
}
#: What the user can do next, whatever stalled: #1363's case was an artifact
#: the agent could not find, where only the exact path helps.
_NEXT_STEP = (
    "Retry the request, rerun the missing research step with a narrower scope "
    "(fewer symbols, another data source), or give the exact file path if you "
    "meant an existing artifact."
)
RECOVERY_MESSAGE = (
    "I stopped because repeated tool attempts did not produce new information, "
    "so I cannot reliably answer. " + _NEXT_STEP
)
#: How each kind of unproductive tool call is described in the stop message.
_NOTE_TEXT = {
    "error": "failed",
    "repeat": "returned results it had already returned",
    "blocked": "was refused before running",
    "skipped": "was skipped as a repeat of a call that already succeeded",
    "cached": "was served from cache",
    "replayed": "was restored after context compaction",
    "compact": "was asked to compact the context",
}


def _failure_code(result: str) -> str:
    """Machine-readable error code from a failed tool envelope, if any."""
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("error_code") or payload.get("code") or "")


def _failure_detail(result: str) -> str:
    """Short reason from a failed tool envelope, for the stop message."""
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return str(result or "")[:120]
    if not isinstance(payload, dict):
        return ""
    return str(
        payload.get("error_code") or payload.get("error") or payload.get("message") or ""
    )[:120]


def _validation_issues(result: str) -> frozenset[tuple[str, str]]:
    """Stable field/problem pairs; malformed diagnostics cannot imply progress."""
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return frozenset()
    errors = payload.get("field_errors") if isinstance(payload, dict) else None
    if not isinstance(errors, list) or not errors:
        return frozenset()
    if any(not isinstance(item, dict) or not isinstance(item.get("field"), str)
           or not isinstance(item.get("problem"), str) for item in errors):
        return frozenset()
    return frozenset((item["field"], item["problem"]) for item in errors)


class ToolProgress:
    """Bound repeated discovery without treating activity as new evidence."""

    def __init__(self) -> None:
        self.failed: dict[tuple[str, str], int] = {}
        self._failed_families: dict[tuple[str, str], int] = {}
        self._repair_issues: dict[tuple[str, str], frozenset[tuple[str, str]]] = {}
        # Repair budget per tool, whatever failure class the rounds rotate
        # through, and the last code seen for that tool.
        self._tool_repairs: dict[str, int] = {}
        self._tool_repair_codes: dict[str, str] = {}
        self._observations: set[tuple[str, str | None, str]] = set()
        self._new_observation = False
        self._context_restored = False
        self._context_restore_grace_used = False
        self.stalled_iterations = 0
        self._notes: list[tuple[str, str, str]] = []
        self._stall_notes: list[tuple[str, str, str]] = []

    def note(self, kind: str, tool: str, detail: str = "") -> None:
        """Record why a call in this iteration produced nothing new.

        Args:
            kind: One of the ``_NOTE_TEXT`` keys.
            tool: Tool name.
            detail: Error code or message, when there is one.
        """
        self._notes.append((kind, tool, detail))

    def record(
        self,
        name: str,
        key: tuple[str, str] | None,
        result: str,
        *,
        success: bool,
        is_readonly: bool = True,
    ) -> None:
        """Record an executed call; synthetic skips must not enter this ledger."""
        if not success:
            if key is not None:
                self.failed[key] = self.failed.get(key, 0) + 1
            detail = _failure_detail(result)
            code = _failure_code(result)
            if code in _REPAIRABLE_ERROR_CODES:
                family = (name, code)
                issues = _validation_issues(result)
                previous = self._repair_issues.get(family)
                if issues and (previous is None or issues < previous):
                    self._repair_issues[family] = issues
                    if previous is not None:
                        # Only a shrinking best-known issue set proves a repair made progress.
                        self._failed_families[family] = 0
                        self._new_observation = True
                self._failed_families[family] = self._failed_families.get(family, 0) + 1
                # One budget per tool, not per failure class: a repair loop
                # that rotates codes must not escape the repair budget.
                self._tool_repairs[name] = self._tool_repairs.get(name, 0) + 1
                self._tool_repair_codes[name] = code
            elif code in TERMINAL_ERROR_CODES:
                # A missing capability for this payload must not block another issuer/source.
                if key is not None:
                    self.failed[key] = FAILURE_BLOCK_THRESHOLD
            self.note("error", name, detail)
            return
        if not is_readonly:
            self.failed.clear()
            self._failed_families.clear()
            self._repair_issues.clear()
            self._tool_repairs.clear()
            self._tool_repair_codes.clear()
        if not is_readonly and key is None:
            self._new_observation = True
            return
        try:
            observation_payload = json.loads(result)
            if (
                is_readonly
                and name == "web_search"
                and isinstance(observation_payload, dict)
                and isinstance(observation_payload.get("results"), list)
            ):
                # The first-party search envelope echoes the requested query
                # and routing backend. Rephrasing a search that returns the
                # same hits (including no hits) is not new evidence. Restrict
                # this projection to known envelope metadata: actual hits,
                # snippets, warnings and other source fields remain intact.
                # ``result`` returned to the model/grounding ledger is never
                # modified; only this progress fingerprint uses the projection.
                observation_payload.pop("query", None)
                observation_payload.pop("backends", None)
            elif (
                is_readonly
                and name == "read_url"
                and isinstance(observation_payload, dict)
                and isinstance(observation_payload.get("url"), str)
                and isinstance(observation_payload.get("content"), str)
            ):
                # Local cache bookkeeping changes on each hit without changing
                # the retrieved page. Keep the upstream ``cached`` disclosure,
                # publication timestamps and all page/source content intact.
                observation_payload.pop("memory_cached", None)
                observation_payload.pop("cache_age_seconds", None)
            elif (
                is_readonly
                and name == "parallel_web_search"
                and isinstance(observation_payload, dict)
                and isinstance(observation_payload.get("results"), list)
            ):
                # The multi-engine envelope echoes the query, the expanded
                # query list, and the measured latency. None of those are
                # evidence: re-running the same search returns the same hits
                # with a different latency number, which would look like new
                # information every time. The hits themselves stay in.
                observation_payload.pop("primary_query", None)
                observation_payload.pop("all_queries", None)
                observation_payload.pop("latency_ms", None)
            elif (
                is_readonly
                and name == "concurrent_scraper"
                and isinstance(observation_payload, dict)
            ):
                # The scraper envelope carries a latency measurement and the
                # per-URL fetch diagnostics. A repeated scrape of the same
                # pages changes both without changing the evidence.
                token_stats = observation_payload.get("token_stats")
                if isinstance(token_stats, dict):
                    token_stats.pop("latency_ms", None)
                observation_payload.pop("fetch_errors", None)
                observation_payload.pop("reader_fallback_failures", None)
            result = json.dumps(observation_payload, sort_keys=True, ensure_ascii=False)
        except (ValueError, TypeError):
            pass
        observation = (
            name,
            None if is_readonly else key[1],
            hashlib.sha256(result.encode("utf-8")).hexdigest(),
        )
        if observation not in self._observations:
            self._observations.add(observation)
            self._new_observation = True
            # New evidence can repair validation failures; exact failed calls stay blocked.
            self._failed_families.clear()
            self._repair_issues.clear()
        else:
            self.note("repeat", name)

    def mark_context_restored(self) -> None:
        """Grant one run-scoped grace iteration after compaction restores evidence.

        Replaying a cached readonly result is not a new external observation, so
        it must never reset the no-progress history indefinitely. The first
        restoration in a run may hold the current stall count for one iteration
        so the model gets a chance to consume the restored payload; later
        restorations do not extend the budget. A genuinely new observation still
        resets the stall chain through :meth:`record`.
        """
        if self._context_restore_grace_used:
            return
        self._context_restore_grace_used = True
        self._context_restored = True

    def is_blocked(self, key: tuple[str, str]) -> bool:
        """Whether this exact call failed often enough to refuse a repeat.

        Args:
            key: Canonical call identity (name, serialized arguments).

        Returns:
            ``True`` once the identity reached :data:`FAILURE_BLOCK_THRESHOLD`
            failures without an intervening successful mutation.
        """
        return self.failed.get(key, 0) >= FAILURE_BLOCK_THRESHOLD

    def blocked_family(self, name: str) -> str | None:
        """The error code whose repeated repairs have exhausted their budget.

        A repair loop changes the arguments every round, so the exact-call
        block never fires. Grouping by tool + error code bounds repairs until
        a genuinely new tool observation supplies grounds for another attempt.

        Args:
            name: Tool name.

        Returns:
            The error code when its family hit the threshold, else ``None``.
        """
        for (tool, code), count in self._failed_families.items():
            if tool == name and count >= FAILURE_FAMILY_BLOCK_THRESHOLD:
                return code
        # No single class exhausted its budget, but the tool as a whole did:
        # a repair loop that rotates failure classes is still one loop.
        if self._tool_repairs.get(name, 0) >= FAILURE_TOOL_BLOCK_THRESHOLD:
            return self._tool_repair_codes.get(name)
        return None

    def finish_iteration(self) -> bool:
        """Return whether the run exhausted its consecutive no-progress budget."""
        if self._new_observation:
            self.stalled_iterations = 0
            self._stall_notes.clear()
        elif self._context_restored:
            # One grace iteration: preserve, but do not erase, prior stall
            # history. This lets the next model turn see the restored evidence
            # without allowing replay-only loops to run forever.
            pass
        else:
            self.stalled_iterations += 1
            self._stall_notes.extend(self._notes)
        self._notes = []
        self._new_observation = False
        self._context_restored = False
        return self.stalled_iterations >= NO_PROGRESS_LIMIT

    def recovery_message(self) -> str:
        """Say what the stalled iterations kept doing, not just that they stalled.

        The fixed message this replaces described one scenario (an answer lost
        to compaction) for every stop, so a user whose data source was down or
        whose request was refused by the identity check read about "the
        previous summary" and could not tell what to change.

        Returns:
            The stop message shown to the user.
        """
        if not self._stall_notes:
            return RECOVERY_MESSAGE
        counts = Counter(self._stall_notes)
        parts = []
        for (kind, tool, detail), count in counts.most_common(5):
            text = f"{tool} {_NOTE_TEXT.get(kind, kind)}"
            if detail:
                text += f" ({detail})"
            parts.append(f"{text} x{count}")
        return (
            f"I stopped because {self.stalled_iterations} tool rounds in a row "
            "produced no new information: "
            + "; ".join(parts)
            + ". I cannot reliably answer from this. "
            + _NEXT_STEP
        )
