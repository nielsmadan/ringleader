from __future__ import annotations

import argparse
import math
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from .. import codex_history, overview, projects, prune, registry, stateio
from ..agents import source_of
from ..archive_paths import archive_file, lifecycle_thread
from ..compaction.apply import (
    CompactionStats,
    compaction_candidates,
    digest_document,
    document_sha256,
    grace_expired,
    publish_digest,
    ratio,
    record_title,
    remove_originals,
    stage_digest,
)
from ..compaction.engine import (
    EFFORTS,
    MIN_NOTES_WORDS,
    NOTES_FACTOR,
    PROMPT_VERSION,
    REASONING_SHARE,
    Attempt,
    CompletionPort,
    Effort,
    FatalError,
    SessionError,
    TransientError,
    chunk_chars,
    compact_text,
    target_words,
)
from ..compaction.notes_cache import FileNotesCache
from ..compaction.redact import redact
from ..compaction.render import (
    RENDER_VERSION,
    RenderedSession,
    on_disk_bytes,
    render_for_compaction,
)
from ..config import (
    Config,
    RetentionPolicy,
    announce_delete_gate,
    delete_default_notice,
    delete_gate,
    load_config,
    retention_policy,
)
from ..durations import NEVER
from ..enrichment import Breaker
from ..paths import archive_root, handoffs_dir, state_dir
from . import default_registry
from .roundup import _sigint_cancels

if TYPE_CHECKING:
    import httpx

MAX_RENDER_CHARS: Final = 3_000_000
MIN_RENDER_CHARS: Final = 200
MAX_SKIPPED_SHARE: Final = 0.2
READABLE_PER_RAW: Final = 0.06
BREAKER_LIMIT: Final = 3
NOTES_MAX_AGE_DAYS: Final = 30
GRACE_BATCH: Final = 25
PRICING_URL: Final = "https://openrouter.ai/api/v1/models"
PRICING_TIMEOUT: Final = 5.0
CONNECT_HINT: Final = "run `rl config connect` to choose an OpenRouter connection"
DELETE_ONLY_HINT: Final = (
    "to only delete, pass --limit 0 or turn compaction off with "
    "`rl config set archive.compact_after 0`"
)
CANCELLED_EXIT: Final = 130

CHARS_PER_TOKEN: Final = 4
TOKENS_PER_WORD: Final = 1.4
WORST_CHARS_PER_TOKEN: Final = 3
PROMPT_OVERHEAD_TOKENS: Final = 600
_SECONDS_PER_DAY: Final = 86_400


class ConnectionProblem(Exception): ...


@dataclass(frozen=True, slots=True)
class Pricing:
    prompt: float
    completion: float
    context_tokens: int | None

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return input_tokens * self.prompt + output_tokens * self.completion


@dataclass(frozen=True, slots=True)
class Estimate:
    calls: int
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class CompactItem:
    row: dict[str, Any]
    transcript: Path
    raw_bytes: int
    estimate: Estimate


@dataclass(frozen=True, slots=True)
class RetentionPlan:
    policy: RetentionPolicy
    now: datetime
    delete_rows: list[dict[str, Any]]
    handoffs: list[Path]
    compact: list[CompactItem]
    grace: list[dict[str, Any]]
    skipped: list[tuple[dict[str, Any], str]]
    model_id: str
    effort: Effort
    pricing: Pricing | None

    def estimated_cost(self, item: CompactItem) -> float | None:
        if self.pricing is None:
            return None
        return self.pricing.cost(item.estimate.input_tokens, item.estimate.output_tokens)

    @property
    def empty(self) -> bool:
        return not (self.delete_rows or self.handoffs or self.compact or self.grace)


@dataclass(slots=True)
class _CompactTotals:
    compacted: int = 0
    raw_in: int = 0
    digest_out: int = 0
    spent: float = 0.0
    cost_known: bool = True
    skipped: int = 0
    stopped: bool = False
    cancelled: bool = False

    def charge(self, cost: float | None) -> None:
        if cost is None:
            self.cost_known = False
        else:
            self.spent += cost


def _now() -> datetime:
    return datetime.now(UTC)


def pricing_transport() -> httpx.BaseTransport | None:
    return None


def open_port(cfg: Config, *, http_client: httpx.Client | None = None) -> CompletionPort:
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    from ..camlock_connection import camlock_client, connection_settings  # noqa: PLC0415
    from ..compaction.camlock_port import camlock_port  # noqa: PLC0415

    try:
        settings = connection_settings(cfg)
    except ValueError as error:
        raise ConnectionProblem(f"{error}; {CONNECT_HINT}") from error
    if settings is None:
        raise ConnectionProblem(f"no compaction connection is configured; {CONNECT_HINT}")
    client = camlock_client(model=cfg.compact_model, http_client=http_client)
    try:
        available = client.status(settings).key_available
    except camlock.CamlockError as error:
        raise ConnectionProblem(
            f"the API key is unavailable ({error.code}); {CONNECT_HINT}"
        ) from error
    if not available:
        raise ConnectionProblem(f"no OpenRouter API key is available; {CONNECT_HINT}")
    return camlock_port(client, settings, effort=cast(Effort, cfg.compact_effort))


def resolve_model_id(model: str) -> str:
    import camlock  # noqa: PLC0415 -- lazy: camlock stays off the startup path

    levels = {level.value: level for level in camlock.ModelLevel}
    level = levels.get(model)
    if level is None:
        return model
    from ..compaction.camlock_port import TASK_NAME  # noqa: PLC0415 -- lazy, same reason

    return camlock.Task(TASK_NAME, level).resolve_model(camlock.Provider.OPENROUTER)


def _price(value: object) -> float | None:
    try:
        price = float(cast(str, value))
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and price >= 0 else None


def parse_pricing(payload: object, model_id: str) -> Pricing | None:
    models = payload.get("data") if isinstance(payload, dict) else None
    found = next((m for m in models or () if isinstance(m, dict) and m.get("id") == model_id), None)
    pricing = found.get("pricing") if found else None
    if not isinstance(pricing, dict):
        return None
    prompt, completion = _price(pricing.get("prompt")), _price(pricing.get("completion"))
    if prompt is None or completion is None:
        return None
    context = found.get("context_length") if found else None
    return Pricing(
        prompt, completion, context if isinstance(context, int) and context > 0 else None
    )


def fetch_catalog() -> object:
    import httpx  # noqa: PLC0415 -- lazy: only a plan with compaction work needs it

    try:
        with httpx.Client(timeout=PRICING_TIMEOUT, transport=pricing_transport()) as client:
            response = client.get(PRICING_URL)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        return None


def fetch_pricing(model_id: str) -> Pricing | None:
    return parse_pricing(fetch_catalog(), model_id)


def worst_prompt_tokens(chars: int) -> int:
    return math.ceil(chars / WORST_CHARS_PER_TOKEN) + PROMPT_OVERHEAD_TOKENS


def output_tokens(visible_tokens: float, effort: Effort) -> int:
    return math.ceil(visible_tokens / (1 - REASONING_SHARE[effort]))


def estimate_tokens(raw_bytes: int, effort: Effort, context_tokens: int | None) -> Estimate:
    return estimate_for_chars(round(raw_bytes * READABLE_PER_RAW), effort, context_tokens)


def estimate_for_chars(chars: int, effort: Effort, context_tokens: int | None) -> Estimate:
    target = target_words(chars)
    window = chunk_chars(context_tokens)
    digest_tokens = target * TOKENS_PER_WORD
    if chars <= window:
        calls, input_tokens, visible = 1, chars / CHARS_PER_TOKEN, digest_tokens
    else:
        parts = math.ceil(chars / window)
        notes_tokens = max(MIN_NOTES_WORDS * parts, NOTES_FACTOR * target) * TOKENS_PER_WORD
        calls = parts + 1
        input_tokens = chars / CHARS_PER_TOKEN + notes_tokens
        visible = notes_tokens + digest_tokens
    return Estimate(
        calls=calls,
        input_tokens=math.ceil(input_tokens + calls * PROMPT_OVERHEAD_TOKENS),
        output_tokens=output_tokens(visible, effort),
    )


def _money(value: float) -> str:
    return f"${value:.3f}" if value < 1 else f"${value:.2f}"


def build_plan(  # noqa: PLR0913 -- one plan from every input the preview shows
    reg: dict[str, Any],
    cfg: Config,
    policy: RetentionPolicy,
    now: datetime,
    *,
    root: Path,
    selectors: list[str] | None,
    limit: int | None,
    delete: bool,
    remove_grace: bool = True,
) -> RetentionPlan:
    now_iso = now.isoformat()
    delete_after = policy.delete_after if delete else NEVER
    delete_rows = prune.archive_purge_candidates(
        reg,
        now_iso,
        delete_after=delete_after,
        archive=root,
        selected=projects.filter_by_projects(reg.get("archived", []), selectors),
    )
    handoffs = (
        []
        if selectors
        else prune.handoff_purge_candidates(
            handoffs_dir(), now.timestamp(), delete_after=delete_after
        )
    )
    eligible, skipped = compaction_candidates(reg, now, policy, root)
    eligible = projects.filter_by_projects(eligible, selectors)
    skipped_rows = projects.filter_by_projects([row for row, _ in skipped], selectors)
    kept = {id(row) for row in skipped_rows}
    skipped = [(row, reason) for row, reason in skipped if id(row) in kept]
    if limit is not None:
        eligible = eligible[:limit]
    effort = cast(Effort, cfg.compact_effort)
    model_id = resolve_model_id(cfg.compact_model)
    pricing = fetch_pricing(model_id) if eligible else None
    context = pricing.context_tokens if pricing else None
    items = [(row, _compact_item(row, root, effort, context)) for row in eligible]
    compact = [item for _, item in items if item is not None]
    vanished = [row for row, item in items if item is None]
    skipped += [(row, "archived transcript vanished while planning") for row in vanished]
    history = codex_history.References(reg, archive=root)
    grace = []
    if remove_grace:
        selected = projects.filter_by_projects(reg.get("archived", []), selectors)
        grace = [
            row
            for row in grace_expired(reg, now, root, selected=selected)
            if history.allows(lifecycle_thread(row), _warn)
        ]
    return RetentionPlan(
        policy=policy,
        now=now,
        delete_rows=delete_rows,
        handoffs=handoffs,
        compact=compact,
        grace=grace,
        skipped=skipped,
        model_id=model_id,
        effort=effort,
        pricing=pricing,
    )


def _compact_item(
    row: dict[str, Any], root: Path, effort: Effort, context: int | None
) -> CompactItem | None:
    transcript = archive_file(row, root)
    if transcript is None:
        return None
    try:
        size = on_disk_bytes(source_of(row), transcript, transcript.stat().st_size)
    except OSError:
        return None
    return CompactItem(row, transcript, size, estimate_tokens(size, effort, context))


def describe_plan(plan: RetentionPlan) -> list[str]:
    policy = plan.policy
    lines = [
        (
            f"policy: compact after {policy.compact_after}, delete after {policy.delete_after} "
            "(from archivedAt)"
        )
    ]
    skips = [f"  skip  {record_title(row)}: {reason}" for row, reason in plan.skipped]
    if plan.skipped:
        skips.append(f"{len(plan.skipped)} session(s) past compact_after skipped")
    if plan.empty:
        return [*lines, *skips, "nothing to do"]
    for row in plan.delete_rows:
        lines.append(
            f"  delete  {str(row.get('archivedAt'))[:10]}  {record_title(row)}  "
            f"{row.get('project') or '(unknown)'}"
        )
    lines.extend(f"  delete  handoff {path.name}" for path in plan.handoffs)
    if plan.delete_rows or plan.handoffs:
        lines.append(
            f"{len(plan.delete_rows)} archived session(s) and {len(plan.handoffs)} handoff "
            f"export(s) to delete (archive.delete_after={policy.delete_after})"
        )
    lines.extend(
        f"  remove originals  {record_title(row)}  (compacted {str(row.get('compactedAt'))[:10]})"
        for row in plan.grace
    )
    if plan.grace:
        lines.append(f"{len(plan.grace)} compacted session(s) past grace: originals to remove")
    lines.extend(
        f"  compact  {str(item.row.get('archivedAt'))[:10]}  {record_title(item.row)}  "
        f"({overview.human_size(item.raw_bytes)})"
        for item in plan.compact
    )
    if plan.compact:
        lines.extend(_compaction_summary(plan))
    return [*lines, *skips]


def _compaction_summary(plan: RetentionPlan) -> list[str]:
    raw = sum(item.raw_bytes for item in plan.compact)
    calls = sum(item.estimate.calls for item in plan.compact)
    tokens_in = sum(item.estimate.input_tokens for item in plan.compact)
    tokens_out = sum(item.estimate.output_tokens for item in plan.compact)
    costs = [plan.estimated_cost(item) for item in plan.compact]
    cost = "cost unknown" if None in costs else f"~{_money(sum(c or 0.0 for c in costs))}"
    return [
        (
            f"{len(plan.compact)} session(s) to compact: {overview.human_size(raw)} raw, "
            f"~{round(raw * READABLE_PER_RAW):,} readable chars"
        ),
        (
            f"  estimate: {calls} call(s), ~{tokens_in:,} input + ~{tokens_out:,} output tokens "
            f"(incl. reasoning), {plan.model_id} effort {plan.effort}, {cost}"
        ),
    ]


def _confirm(plan: RetentionPlan) -> bool:
    parts = []
    if plan.delete_rows or plan.handoffs:
        parts.append(f"delete {len(plan.delete_rows)} archived + {len(plan.handoffs)} handoffs")
    if plan.grace:
        parts.append(f"remove originals of {len(plan.grace)}")
    if plan.compact:
        parts.append(f"compact {len(plan.compact)}")
    try:
        answer = input(f"Proceed to {', '.join(parts)}? [y/N] ").strip().lower()
    except EOFError:
        answer = ""
    return answer in ("y", "yes")


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _delete(plan: RetentionPlan, registry_path: str, root: Path) -> tuple[int, int]:
    wanted = {registry.identity(row) for row in plan.delete_rows}
    now_iso = plan.now.isoformat()
    deleted: list[int] = []

    def purge(reg: dict[str, Any]) -> None:
        candidates = prune.archive_purge_candidates(
            reg,
            now_iso,
            delete_after=plan.policy.delete_after,
            archive=root,
            selected=(row for row in reg.get("archived", ()) if registry.identity(row) in wanted),
        )
        deleted.append(
            prune.purge_archived(
                reg, candidates, now_iso, archive_root_path=str(root), report=_warn
            )
        )

    if wanted:
        with stateio.sigterm_deferred():
            registry.mutate_registry(registry_path, purge)
    handoffs = prune.purge_handoffs(
        handoffs_dir(),
        plan.handoffs,
        plan.now.timestamp(),
        delete_after=plan.policy.delete_after,
        report=_warn,
    )
    return sum(deleted), handoffs


def _record_removed(registry_path: str, rows: list[dict[str, Any]], now_iso: str) -> int:
    if not rows:
        return 0
    gone: list[str] = []

    def mark(reg: dict[str, Any]) -> None:
        for row in rows:
            try:
                registry.mark_originals_removed(reg, registry.qualified_id(row), now_iso)
            except KeyError:
                gone.append(row["sessionId"])

    with stateio.sigterm_deferred():
        registry.mutate_registry(registry_path, mark)
    for session_id in gone:
        _warn(f"{session_id} left the archive before its removal was recorded")
    return len(rows) - len(gone)


def _remove_grace(
    plan: RetentionPlan, registry_path: str, root: Path, cancelled: Callable[[], bool]
) -> int:
    wanted = {registry.identity(row) for row in plan.grace}
    fresh = registry.load_registry(registry_path)
    now_iso = plan.now.isoformat()
    removed = 0
    pending: list[dict[str, Any]] = []
    for row in grace_expired(fresh, plan.now, root):
        if cancelled():
            break
        if registry.identity(row) not in wanted:
            continue
        try:
            files = remove_originals(row, root, _warn, reg=fresh)
        except (OSError, RuntimeError) as error:
            _warn(f"kept originals of {row['sessionId']}: {error}")
            continue
        if files is None:
            continue
        pending.append(row)
        if len(pending) >= GRACE_BATCH:
            removed += _record_removed(registry_path, pending, now_iso)
            pending = []
    return removed + _record_removed(registry_path, pending, now_iso)


@dataclass(frozen=True, slots=True)
class Refusal:
    code: str
    message: str


def render_refusal(rendered: RenderedSession) -> Refusal | None:
    chars = len(rendered.text)
    if rendered.turns == 0:
        return Refusal("no_turns", "no user or assistant turns to compact")
    if chars < MIN_RENDER_CHARS:
        return Refusal("too_short", f"only {chars} readable chars")
    if rendered.skipped_lines > MAX_SKIPPED_SHARE * rendered.lines:
        return Refusal(
            "unreadable", f"{rendered.skipped_lines} of {rendered.lines} lines could not be read"
        )
    if chars > MAX_RENDER_CHARS:
        return Refusal("too_large", f"{chars:,} readable chars, above {MAX_RENDER_CHARS:,}")
    return None


def _record_refusal(registry_path: str, row: dict[str, Any], refusal: Refusal, at: str) -> None:
    selector = registry.qualified_id(row)

    def mark(reg: dict[str, Any]) -> None:
        registry.mark_compaction_skipped(
            reg, selector, reason=refusal.code, render_version=RENDER_VERSION, at=at
        )

    try:
        with stateio.sigterm_deferred():
            registry.mutate_registry(registry_path, mark)
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        _warn(f"could not record that {row['sessionId']} was refused: {error}")


def _same_session(
    reg: dict[str, Any], item: CompactItem, rendered: RenderedSession, root: Path
) -> dict[str, Any] | None:
    row = registry.SessionIndex(reg).find(registry.qualified_id(item.row), bucket="archived")
    if row is None or row.get("compactedAt") or archive_file(row, root) != item.transcript:
        return None
    try:
        stat = item.transcript.stat()
    except OSError:
        return None
    return row if (stat.st_size, stat.st_mtime_ns) == rendered.transcript_stat else None


def _commit(  # noqa: PLR0913 -- one session's commit state
    registry_path: str,
    item: CompactItem,
    rendered: RenderedSession,
    staged: Path,
    *,
    stats: CompactionStats,
    compacted_at: str,
    root: Path,
) -> str | None:
    outcome: list[str] = []

    def apply(reg: dict[str, Any]) -> None:
        row = _same_session(reg, item, rendered, root)
        if row is None:
            outcome.append("changed or left the archive while it was compacted")
            return
        publish_digest(staged, item.transcript, reg)
        registry.mark_compacted(
            reg,
            registry.qualified_id(row),
            compacted_at=compacted_at,
            stats=stats.to_json(),
        )

    try:
        with stateio.sigterm_deferred():
            registry.mutate_registry(registry_path, apply)
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        outcome.append(f"{type(error).__name__}: {error}")
    return outcome[0] if outcome else None


def attempt_cost(pricing: Pricing | None, attempt: Attempt) -> float | None:
    reply = attempt.reply
    if reply is not None and reply.cost_usd is not None:
        return reply.cost_usd
    if pricing is None:
        return None
    if reply is not None and reply.input_tokens is not None and reply.output_tokens is not None:
        return pricing.cost(reply.input_tokens, reply.output_tokens)
    return pricing.cost(worst_prompt_tokens(attempt.prompt_chars), attempt.max_output_tokens)


def session_cost(pricing: Pricing | None, attempts: list[Attempt]) -> float | None:
    costs = [attempt_cost(pricing, attempt) for attempt in attempts]
    known = [cost for cost in costs if cost is not None]
    return sum(known) if len(known) == len(costs) else None


@dataclass(frozen=True, slots=True)
class _Prepared:
    rendered: RenderedSession
    text: str
    redactions: int
    estimate: float | None


@dataclass(frozen=True, slots=True)
class _Compacted:
    document: str
    stats: CompactionStats


@dataclass(frozen=True, slots=True)
class _OverBudget:
    estimate: float


def _prepare(plan: RetentionPlan, item: CompactItem) -> _Prepared | Refusal:
    rendered = render_for_compaction(item.row, item.transcript)
    refusal = render_refusal(rendered)
    if refusal is not None:
        return refusal
    text, found = redact(rendered.text)
    estimate = None
    if plan.pricing is not None:
        tokens = estimate_for_chars(len(text), plan.effort, plan.pricing.context_tokens)
        estimate = plan.pricing.cost(tokens.input_tokens, tokens.output_tokens)
    return _Prepared(rendered, text, rendered.redactions + found, estimate)


def _compact_one(
    plan: RetentionPlan,
    item: CompactItem,
    prepared: _Prepared,
    port: CompletionPort,
    *,
    cache: FileNotesCache,
    on_attempt: Callable[[Attempt], None],
) -> _Compacted:
    digest = compact_text(
        prepared.text,
        port,
        effort=plan.effort,
        notes_cache=cache,
        model=plan.model_id,
        context_tokens=plan.pricing.context_tokens if plan.pricing else None,
        on_attempt=on_attempt,
    )
    stats = CompactionStats(
        model=digest.model,
        effort=plan.effort,
        raw_bytes=prepared.rendered.raw_bytes,
        input_chars=len(prepared.text),
        digest_chars=len(digest.markdown),
        calls=digest.calls,
        input_tokens=digest.input_tokens,
        output_tokens=digest.output_tokens,
        cost_usd=digest.cost_usd,
        redactions=prepared.redactions,
        digest_sha256="",
        render_version=RENDER_VERSION,
        prompt_version=PROMPT_VERSION,
    )
    document = digest_document(item.row, digest, stats, plan.now.isoformat())
    return _Compacted(document, replace(stats, digest_sha256=document_sha256(document)))


def _publish(
    plan: RetentionPlan,
    item: CompactItem,
    prepared: _Prepared,
    done: _Compacted,
    *,
    root: Path,
    registry_path: str,
) -> str | None:
    try:
        staged = stage_digest(item.transcript, done.document)
    except OSError as error:
        return f"could not write the digest: {error}"
    try:
        return _commit(
            registry_path,
            item,
            prepared.rendered,
            staged,
            stats=done.stats,
            compacted_at=plan.now.isoformat(),
            root=root,
        )
    finally:
        staged.unlink(missing_ok=True)


def _compact_session(  # noqa: PLR0913 -- one session's inputs and hooks
    plan: RetentionPlan,
    item: CompactItem,
    port: CompletionPort,
    *,
    cache: FileNotesCache,
    registry_path: str,
    root: Path,
    budget: float | None,
    on_attempt: Callable[[Attempt], None],
) -> _Compacted | _OverBudget | Refusal | str:
    prepared = _prepare(plan, item)
    if isinstance(prepared, Refusal):
        return prepared
    if budget is not None and (prepared.estimate or 0.0) > budget:
        return _OverBudget(prepared.estimate or 0.0)
    done = _compact_one(plan, item, prepared, port, cache=cache, on_attempt=on_attempt)
    problem = _publish(plan, item, prepared, done, root=root, registry_path=registry_path)
    return done if problem is None else problem


def _compacted_line(item: CompactItem, done: _Compacted, cost: float | None) -> str:
    size = len(done.document.encode("utf-8"))
    stats = done.stats
    price = "cost unknown" if cost is None else _money(cost)
    return (
        f"compacted {record_title(item.row)}: {overview.human_size(stats.raw_bytes)} → "
        f"{overview.human_size(size)} ({ratio(size, stats.raw_bytes)} raw, "
        f"{ratio(stats.digest_chars, stats.input_chars)} readable), {price}"
    )


def _breaker_key(error: SessionError | TransientError) -> str:
    return f"{type(error).__name__}:{error.code}"


def _compact(  # noqa: PLR0913 -- the phase's inputs
    plan: RetentionPlan,
    registry_path: str,
    root: Path,
    port: CompletionPort,
    *,
    cache: FileNotesCache,
    max_cost: float | None,
    cancelled: Callable[[], bool],
) -> _CompactTotals:
    totals = _CompactTotals()
    breaker = Breaker(limit=BREAKER_LIMIT)
    for item in plan.compact:
        if cancelled():
            totals.cancelled = True
            break
        label = record_title(item.row)
        attempts: list[Attempt] = []
        try:
            result = _compact_session(
                plan,
                item,
                port,
                cache=cache,
                registry_path=registry_path,
                root=root,
                budget=None if max_cost is None else max_cost - totals.spent,
                on_attempt=attempts.append,
            )
        except KeyboardInterrupt:
            totals.charge(session_cost(plan.pricing, attempts))
            totals.cancelled = True
            break
        except FatalError as error:
            totals.charge(session_cost(plan.pricing, attempts))
            print(f"stopping: {error}", file=sys.stderr)
            totals.stopped = True
            break
        except (SessionError, TransientError) as error:
            totals.charge(session_cost(plan.pricing, attempts))
            totals.skipped += 1
            print(f"skipped {label}: {type(error).__name__}: {error}", file=sys.stderr)
            breaker.record_failure(_breaker_key(error))
            if breaker.tripped.is_set():
                print(f"stopping: {breaker.reason}", file=sys.stderr)
                totals.stopped = True
                break
            continue
        except OSError as error:
            totals.charge(session_cost(plan.pricing, attempts))
            totals.skipped += 1
            print(f"skipped {label}: {error}", file=sys.stderr)
            continue
        cost = session_cost(plan.pricing, attempts)
        totals.charge(cost)
        if attempts:
            breaker.record_success()
        if isinstance(result, _OverBudget):
            print(
                f"stopping: compacting {label} (~{_money(result.estimate)}) would exceed "
                f"--max-cost {_money(max_cost or 0.0)} ({_money(totals.spent)} spent)"
            )
            break
        if isinstance(result, Refusal):
            totals.skipped += 1
            print(f"skipped {label}: {result.message}", file=sys.stderr)
            _record_refusal(registry_path, item.row, result, plan.now.isoformat())
            continue
        if isinstance(result, str):
            totals.skipped += 1
            print(f"skipped {label}: {result}", file=sys.stderr)
            continue
        totals.compacted += 1
        totals.raw_in += result.stats.raw_bytes
        totals.digest_out += len(result.document.encode("utf-8"))
        print(_compacted_line(item, result, cost))
    return totals


def _summary(deleted: tuple[int, int], removed: int, totals: _CompactTotals, skipped: int) -> str:
    spent = _money(totals.spent) if totals.cost_known else f"{_money(totals.spent)} + cost unknown"
    return (
        f"deleted {deleted[0]} archived, {deleted[1]} handoffs; removed originals for "
        f"{removed}; compacted {totals.compacted} ({overview.human_size(totals.raw_in)} → "
        f"{overview.human_size(totals.digest_out)}, {spent}); skipped {skipped + totals.skipped}"
    )


def _usd(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"must be a finite amount of 0 or more, not {text!r}")
    return value


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rl retention",
        description="delete archived sessions past archive.delete_after and compact those past "
        "archive.compact_after into digests (preview unless --apply)",
    )
    ap.add_argument("--registry", default=str(default_registry()))
    ap.add_argument(
        "--project", action="append", default=None, help="repo/dir selector; repeatable"
    )
    ap.add_argument(
        "--limit",
        type=int,
        default=None,
        help="compact at most N sessions (0 compacts nothing: delete only)",
    )
    ap.add_argument(
        "--max-cost", type=_usd, default=None, help="stop compacting before spending over USD"
    )
    ap.add_argument(
        "--no-delete",
        action="store_true",
        help="compact only; deletes nothing (no archive purge, no removal of originals)",
    )
    ap.add_argument("--apply", action="store_true", help="act on the plan (otherwise preview)")
    ap.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    return ap


def _gate_deletion(policy: RetentionPolicy, *, apply: bool, no_delete: bool) -> bool:
    if no_delete:
        return False
    gate = delete_gate(policy.delete_after, delete_default_notice(), deleting=apply)
    announce_delete_gate(gate, print, _warn)
    return not gate.skipped


def _preflight(
    plan: RetentionPlan, cfg: Config, max_cost: float | None, http_client: httpx.Client
) -> CompletionPort | int:
    try:
        port = open_port(cfg, http_client=http_client)
    except ConnectionProblem as error:
        _warn(f"rl retention: {error}")
        _warn(f"rl retention: {DELETE_ONLY_HINT}")
        return 2
    if max_cost is not None and plan.pricing is None:
        _warn("rl retention: the model's price is unknown, so --max-cost cannot be enforced")
        return 2
    return port


def _execute(plan: RetentionPlan, args: argparse.Namespace, cfg: Config, root: Path) -> int:
    with ExitStack() as stack:
        if not stack.enter_context(stateio.retention_lock()) or not stack.enter_context(
            stateio.roundup_lock()
        ):
            _warn("rl retention: another retention or roundup run holds the lock")
            return 1
        port: CompletionPort | None = None
        if plan.compact:
            import httpx  # noqa: PLC0415 -- lazy: only a run with compaction work needs it

            http_client = stack.enter_context(httpx.Client(trust_env=False))
            checked = _preflight(plan, cfg, args.max_cost, http_client)
            if isinstance(checked, int):
                return checked
            port = checked
        if not args.yes and not _confirm(plan):
            print("aborted, nothing changed")
            return 0
        cancel = threading.Event()
        with _sigint_cancels(cancel):
            return _run_phases(plan, args, root, port, cancel.is_set)


def _run_phases(
    plan: RetentionPlan,
    args: argparse.Namespace,
    root: Path,
    port: CompletionPort | None,
    cancelled: Callable[[], bool],
) -> int:
    with stateio.publish_lock():
        deleted = _delete(plan, args.registry, root)
        removed = _remove_grace(plan, args.registry, root, cancelled)
    totals = _CompactTotals(cancelled=cancelled())
    if port is not None and not totals.cancelled:
        cache = FileNotesCache(state_dir() / "compaction" / "notes")
        cache.prune(plan.now.timestamp() - NOTES_MAX_AGE_DAYS * _SECONDS_PER_DAY)
        totals = _compact(
            plan,
            args.registry,
            root,
            port,
            cache=cache,
            max_cost=args.max_cost,
            cancelled=cancelled,
        )
    print(_summary(deleted, removed, totals, len(plan.skipped)))
    if totals.cancelled:
        print("rl retention: cancelled; run it again to finish", file=sys.stderr)
        return CANCELLED_EXIT
    return 1 if totals.stopped else 0


@codex_history.reuse_headers()
def cmd_retention(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    if args.limit is not None and args.limit < 0:
        _warn("rl retention: --limit must be 0 or more")
        return 2
    cfg = load_config()
    try:
        policy = retention_policy(cfg)
    except ValueError as error:
        _warn(f"rl retention: {error}")
        return 2
    if cfg.compact_effort not in EFFORTS:
        _warn(f"rl retention: compact.effort must be one of {', '.join(EFFORTS)}")
        return 2
    if args.apply and not args.yes and not sys.stdin.isatty():
        _warn("rl retention: --apply needs a terminal to confirm, or --yes")
        return 2
    root = archive_root()
    delete = _gate_deletion(policy, apply=args.apply, no_delete=args.no_delete)
    plan = build_plan(
        registry.load_registry(args.registry),
        cfg,
        policy,
        _now(),
        root=root,
        selectors=args.project,
        limit=args.limit,
        delete=delete,
        remove_grace=not args.no_delete,
    )
    for line in describe_plan(plan):
        print(line)
    if not args.apply:
        if not plan.empty:
            print("(preview — re-run with --apply)")
        return 0
    if plan.empty:
        return 0
    return _execute(plan, args, cfg, root)
