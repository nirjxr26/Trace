"""Reusable completion core: ranking, preview, fuzzy, cache, limit 8, no SQLAlchemy."""

import heapq
from collections.abc import Callable, Iterable
from typing import Any

from trace_core.core.clock import now_utc

_CACHE: dict[str, tuple[float, Any]] = {}
_TTL = 2.0  # seconds
_MAX_CACHE = 64
_COMPLETION_LIMIT = 8


def _cached(key: str, loader: Callable[[], list[tuple[str, str]]]) -> list[tuple[str, str]]:
    now = now_utc().timestamp()
    cached = _CACHE.get(key)
    if cached is not None and now - cached[0] < _TTL:
        _CACHE[key] = _CACHE.pop(key)
        return cached[1]
    val = loader()
    _CACHE.pop(key, None)
    _CACHE[key] = (now, val)
    while len(_CACHE) > _MAX_CACHE:
        _CACHE.pop(next(iter(_CACHE)))
    return val


def _service_key(service: Any, kind: str, extra: str = "") -> str:
    """Stable cache key from sanitized DB identity. Never id() or raw URLs."""
    from trace_core.core.database.session import db_identity

    try:
        ident = db_identity(getattr(service, "session_manager", None))
    except Exception:
        ident = "unknown"
    return f"{kind}:{ident}:{extra}"


def cached_complete(
    kind: str,
    service: Any,
    loader: Callable[[], list[tuple[str, str]]],
    limit: int | None = _COMPLETION_LIMIT,
    extra: str = "",
) -> list[tuple[str, str]]:
    """Single source for cached completion loaders. try/except→[], slice to limit (None: loader bounds)."""

    def _safe() -> list[tuple[str, str]]:
        try:
            return loader()
        except Exception:
            return []

    rows = _cached(_service_key(service, kind, extra), _safe)
    return rows if limit is None else rows[:limit]


def _fetch_cases(case_service: Any, include_deleted: bool = False) -> list[Any]:
    """Single source for completion case reads. Raises on DB failure (callers coerce to [])."""
    from trace_core.cases.dto import CaseFilterDto
    from trace_core.core.dto import DEFAULT_PAGE_SIZE

    return case_service.list_cases(CaseFilterDto(include_deleted=include_deleted, limit=DEFAULT_PAGE_SIZE))


def _distinct_terms(values: Iterable[Any], label: str, limit: int) -> list[tuple[str, str]]:
    """Sorted unique non-empty terms with preview labels. Single source for tag/search/actor lists."""
    terms = heapq.nsmallest(limit, {t for t in values if t})
    return [(t, f"{label} · {t}") for t in terms]


def _is_subsequence(s: str, q: str) -> bool:
    it = iter(s.lower())
    return all(ch in it for ch in q)


def _swapped_variants(q: str) -> list[str]:
    chars = list(q)
    variants = {"".join(chars[:i] + [chars[i + 1], chars[i]] + chars[i + 2 :]) for i in range(len(chars) - 1)}
    return sorted(variants)


def _extend_with_transpositions(
    candidates: list[tuple[str, str]], q: str, merged: list[tuple[str, str]], limit: int
) -> None:
    for variant in _swapped_variants(q):
        for c in candidates:
            if c not in merged and (c[0].lower().startswith(variant) or variant in c[0].lower()):
                merged.append(c)
                if len(merged) >= limit:
                    return


def filter_completions(
    candidates: list[tuple[str, str]], query: str, limit: int = _COMPLETION_LIMIT
) -> list[tuple[str, str]]:
    """Prefix → substring → fuzzy (contains) ranking, capped to 8. Pure, no DB."""
    if not query:
        return candidates[:limit]
    q = query.lower()
    prefix: list[tuple[str, str]] = []
    prefix_seen: set[tuple[str, str]] = set()
    for candidate in candidates:
        if candidate[0].lower().startswith(q):
            prefix.append(candidate)
            prefix_seen.add(candidate)
            if len(prefix) >= limit:
                return prefix[:limit]

    merged = list(prefix)
    for candidate in candidates:
        if len(merged) >= limit:
            return merged[:limit]
        if candidate in prefix_seen:
            continue
        if q in candidate[0].lower():
            merged.append(candidate)

    # fuzzy: all chars of query appear in order in candidate
    merged_seen = set(merged)
    fuzzy: list[tuple[str, str]] = []
    for candidate in candidates:
        if len(merged) + len(fuzzy) >= limit:
            break
        if candidate in merged_seen:
            continue
        if _is_subsequence(candidate[0], q):
            fuzzy.append(candidate)
    merged = (merged + fuzzy)[:limit]
    if len(merged) < limit and len(q) > 3:
        _extend_with_transpositions(candidates, q, merged, limit)
    return merged[:limit]


def complete_paths(prefix: str, limit: int = _COMPLETION_LIMIT) -> list[tuple[str, str]]:
    import os
    from pathlib import Path

    raw = Path(prefix or ".")
    parent = raw.parent
    stem = raw.name.lower()
    try:
        entries = [(entry, entry.is_dir()) for entry in parent.iterdir()]
    except OSError:
        return []
    entries.sort(key=lambda pair: (not pair[1], pair[0].name.lower()))
    out: list[tuple[str, str]] = []
    for entry, is_dir in entries:
        if stem and not entry.name.lower().startswith(stem):
            continue
        out.append((str(entry) + (os.sep if is_dir else ""), "dir" if is_dir else "file"))
        if len(out) >= limit:
            break
    return out


def rank_cases(cases: list[Any], active_number: str | None = None) -> list[Any]:
    """Active first, then recent (updated_at desc), then OPEN before others."""
    from trace_core.core.canonical import parse_trailing_seq

    def _key(c: Any) -> tuple[int, float, int, int]:
        is_active = 0 if active_number and c.number == active_number else 1
        # updated_at is always a real datetime on domain entities and DTOs; the
        # ValueError guard is the only escape a malformed row can trigger.
        try:
            ts = c.updated_at.timestamp()
        except (AttributeError, ValueError):
            ts = 0
        raw_status = getattr(c, "status", "")
        is_open = 0 if getattr(raw_status, "value", raw_status) == "OPEN" else 1
        # tie-breaker: larger case number (more recent) first when ts equal
        return (is_active, -ts, is_open, -(parse_trailing_seq(str(c.number)) or 0))

    return sorted(cases, key=_key)


def preview_case(c: Any, bp: str | None = None, term_w: int | None = None) -> tuple[str, str]:
    """Human preview: 2026-CR-0029 · CLOSED · Laptop SSD (width-aware)."""
    from trace_core.core.ui.renderers import breakpoint_width, fit_text, title_max_width

    if bp is None or term_w is None:
        bp, term_w = breakpoint_width()
    max_title = min(title_max_width(bp, term_w) or 36, 36)
    if bp == "XS":
        max_title = min(max_title, 14)

    status = getattr(c, "status", "")
    status_str = getattr(status, "value", str(status)) if status else ""
    raw_title = getattr(c, "title", "") or ""
    title = fit_text(raw_title, max_title)
    return (c.number, f"{c.number} · {status_str} · {title}".strip(" ·"))


def complete_from_audit(audit_service: Any, limit: int = _COMPLETION_LIMIT) -> list[tuple[str, str]]:
    """Seq completions with preview, cached 2s, limit 8."""

    def _load() -> list[tuple[str, str]]:
        from trace_core.audit.dto import AuditFilterDto

        evts = audit_service.list_event_summaries(AuditFilterDto(limit=20))
        out = []
        for e in evts:
            preview = f"Seq {e.seq} · {e.action.value} · {e.subject_case_number}"
            out.append((str(e.seq), preview))
        return out

    return cached_complete("audit", audit_service, _load, limit)


def number_group(number: str) -> str:
    """Middle-code group (CR/NR/CLI/…) for case numbers. Single source."""
    return number.split("-")[1] if "-" in number else "OTHER"


def group_by_prefix(cases: list[Any]) -> tuple[dict[str, list[Any]], list[str]]:
    """Group cases by middle code (CR/NR/CLI), keeping first-seen group order. Single source
    shared by the case table and REPL case completion."""
    grouped: dict[str, list[Any]] = {}
    order: list[str] = []
    for c in cases:
        prefix = number_group(c.number)
        if prefix not in grouped:
            grouped[prefix] = []
            order.append(prefix)
        grouped[prefix].append(c)
    return grouped, order


def _grouped_rows(grouped: dict[str, list[Any]], order: list[str], limit: int) -> list[tuple[str, str]]:
    """Flatten grouped cases to rows. Headers never consume the limit."""
    from trace_core.core.ui.renderers import breakpoint_width

    bp, term_w = breakpoint_width()
    out: list[tuple[str, str]] = []
    shown = 0
    for pref in order:
        if shown >= limit:
            break
        # header as non-insertable separator (text="" display="── CR ──")
        if len(order) > 1:
            out.append(("", f"── {pref} ──"))
        for c in grouped[pref]:
            if shown >= limit:
                break
            out.append(preview_case(c, bp, term_w))
            shown += 1
    return out


def complete_from_cases(
    case_service: Any, active_number: str | None = None, limit: int = _COMPLETION_LIMIT
) -> list[tuple[str, str]]:
    """Case-number completions ranked active→recent→open, grouped by prefix CR/NR/CLI, cached 2s, limit 8."""

    def _load() -> list[tuple[str, str]]:
        ranked = rank_cases(_fetch_cases(case_service, include_deleted=True), active_number)
        return _grouped_rows(*group_by_prefix(ranked), limit)

    return cached_complete("cases", case_service, _load, None, extra=active_number or "")


def complete_tags(case_service: Any, limit: int = _COMPLETION_LIMIT) -> list[tuple[str, str]]:
    """Tag completions from live case taxonomy."""

    def _load() -> list[tuple[str, str]]:
        return _distinct_terms([t for c in _fetch_cases(case_service) for t in c.tags], "Tag", limit)

    return cached_complete("tags", case_service, _load, limit)


def complete_search_terms(case_service: Any, limit: int = _COMPLETION_LIMIT) -> list[tuple[str, str]]:
    """Title/examiner completions for search boxes."""

    def _load() -> list[tuple[str, str]]:
        cases = _fetch_cases(case_service)
        return _distinct_terms([c.title for c in cases] + [c.lead_examiner for c in cases], "Search", limit)

    return cached_complete("search", case_service, _load, limit)


def complete_actors(audit_service: Any, limit: int = _COMPLETION_LIMIT) -> list[tuple[str, str]]:
    """Actor completions from live ledger."""

    def _load() -> list[tuple[str, str]]:
        evts = audit_service.list_event_summaries()[:50]
        return _distinct_terms([e.actor for e in evts], "Actor", limit)

    return cached_complete("actors", audit_service, _load, limit)
