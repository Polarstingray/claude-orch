"""Pure formatting helpers that turn approval payloads into readable text.

Used by the TUI approval panel, the ``--no-tui`` console observer, ``claude-orch
status`` and notification bodies, so a human sees the same summary everywhere.
Every function here is side-effect free and works on plain dicts (the payloads
persisted in the store), so old or partial payloads still format: unknown keys
fall back to a generic ``key: value`` listing instead of raising.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

INDENT = "  "
ELLIPSIS = "…"

# payload keys that are bookkeeping, not information for the human
_HIDDEN_KEYS = frozenset({"handled"})


# --- small helpers -----------------------------------------------------
def one_line(text: Any, limit: int | None = None) -> str:
    """Collapse whitespace (incl. newlines) and optionally truncate to ``limit`` chars."""
    s = " ".join(str(text if text is not None else "").split())
    return truncate(s, limit) if limit is not None else s


def truncate(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters, ending in an ellipsis if cut."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + ELLIPSIS


def truncate_lines(text: str, limit: int) -> str:
    """Truncate at a line boundary where possible, so summaries never end mid-row.

    Keeps whole lines while they fit; if not even the first line fits, it is
    cut with :func:`truncate`. Adds a ``… (N more line(s))`` marker when lines
    were dropped.
    """
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    kept: list[str] = []
    used = 0
    for i, line in enumerate(lines):
        rest = len(lines) - i
        marker = f"{ELLIPSIS} ({rest} more line{'s' if rest != 1 else ''})"
        need = len(line) + (1 if kept else 0)
        if used + need + 1 + len(marker) > limit:
            if not kept:
                return truncate(line, limit)
            return "\n".join(kept + [marker])
        kept.append(line)
        used += need
    return "\n".join(kept)


def _deps(deps: Iterable[str] | None) -> str:
    deps = list(deps or [])
    return ", ".join(deps) if deps else "none"


def _money(v: Any) -> str:
    try:
        return f"${float(v):.4f}"
    except (TypeError, ValueError):
        return "-" if v is None else str(v)


# --- graph changes (replans) -------------------------------------------
def describe_change(entry: dict[str, Any]) -> str:
    """One readable line for a change-log entry (``GraphChange.to_log_entry``).

    Accepts either the full log entry (``{"change_type", "payload", ...}``) or
    the bare payload with a ``change_type`` key.
    """
    ctype = entry.get("change_type", "?")
    p = entry.get("payload", entry) or {}
    nid = p.get("node_id", "?")
    if ctype == "add_node":
        spec = p.get("node") or {}
        role = (spec.get("role") or {}).get("name", "?")
        tier = spec.get("requested_tier") or spec.get("permission_tier") or "read_only"
        line = (f"add node {spec.get('id', nid)} [{role}] tier={tier} "
                f"deps={_deps(spec.get('dependencies'))}")
        if p.get("dependents"):
            line += f" before {', '.join(p['dependents'])}"
        checks = [c.get("command") for c in spec.get("checks") or [] if isinstance(c, dict)]
        if checks:
            line += f" checks={'; '.join(str(c) for c in checks)}"
        if spec.get("task"):
            line += f": {one_line(spec['task'], 160)}"
        return line
    if ctype == "remove_node":
        reason = p.get("reason")
        return f"remove node {nid}" + (f" ({one_line(reason, 160)})" if reason else "")
    if ctype == "change_edge":
        verb = "add" if p.get("op") == "add" else "remove"
        return f"{verb} dependency {p.get('from_id', '?')} -> {p.get('to_id', '?')}"
    if ctype == "change_role":
        role = (p.get("role") or {}).get("name", "?")
        line = f"change role of {nid} to [{role}]"
        if p.get("task"):
            line += f", new task: {one_line(p['task'], 160)}"
        return line
    if ctype == "change_permission":
        prev = p.get("previous")
        return f"set tier of {nid} " + (f"{prev} -> " if prev else "to ") + str(p.get("tier", "?"))
    return f"{ctype}: {one_line(json.dumps(p, default=str), 160)}"


# --- per-kind body formatters -------------------------------------------
def _grant_lines(grants: list[dict[str, Any]], with_task: bool) -> list[str]:
    lines = []
    for g in grants:
        line = f"{INDENT}{g.get('node_id', '?')} [{g.get('role', '?')}]: {g.get('from', '?')} -> {g.get('to', '?')}"
        reason = g.get("reason")
        if reason and reason != "planned tier":
            line += f" — {one_line(reason, 200)}"
        lines.append(line)
        if with_task and g.get("task"):
            lines.append(f"{INDENT * 2}task: {one_line(g['task'], 300)}")
    return lines


def _plan_lines(payload: dict[str, Any]) -> list[str]:
    plan = payload.get("plan")
    grants = {g.get("node_id"): g for g in payload.get("grants") or []}
    if isinstance(plan, list) and plan:
        lines = [f"Plan ({len(plan)} node{'s' if len(plan) != 1 else ''}):"]
        for i, n in enumerate(plan, 1):
            nid = n.get("id", "?")
            current = n.get("permission_tier") or "read_only"
            requested = n.get("requested_tier")
            if requested and nid in grants:
                tier = f"{current} -> {requested} (needs approval)"
            else:
                tier = requested or current
            lines.append(f"{INDENT}{i}. {nid} [{n.get('role', '?')}]  tier: {tier}")
            lines.append(f"{INDENT * 2}deps: {_deps(n.get('dependencies'))}")
            lines.append(f"{INDENT * 2}task: {one_line(n.get('task'), 300)}")
        return lines
    summary = payload.get("plan_summary")
    if summary:  # older payloads: preformatted string
        return ["Plan:"] + [f"{INDENT}{ln.strip()}" for ln in str(summary).splitlines() if ln.strip()]
    return []


def _checks_lines(checks: list[dict[str, Any]]) -> list[str]:
    if not checks:
        return []
    lines = ["Custom check commands (run by the orchestrator):"]
    lines += [f"{INDENT}{c.get('node_id', '?')}: {c.get('command')}" for c in checks]
    return lines


def format_escalation(payload: dict[str, Any]) -> str:
    grants = payload.get("grants") or []
    is_plan = "plan" in payload or "plan_summary" in payload
    lines = _plan_lines(payload) if is_plan else []
    if grants:
        if lines:
            lines.append("")
        lines.append("Elevated access requested:")
        lines += _grant_lines(grants, with_task=not is_plan)
    elif is_plan:
        lines += ["", "No elevated access requested."]
    checks = _checks_lines(payload.get("checks") or [])
    if checks:
        lines += [""] + checks
    return "\n".join(lines)


def format_replan(payload: dict[str, Any]) -> str:
    changes = payload.get("changes")
    if not isinstance(changes, list):
        changes = [payload["change"]] if payload.get("change") else []
    lines = [f"Proposed change{'s' if len(changes) != 1 else ''}:"]
    lines += [f"{INDENT}- {describe_change(c)}" for c in changes] or [f"{INDENT}(none)"]
    if payload.get("trigger"):
        lines.append(f"Trigger: {one_line(payload['trigger'], 400)}")
    return "\n".join(lines)


def format_retry_ceiling(payload: dict[str, Any]) -> str:
    lines = []
    if payload.get("node_id"):
        lines.append(f"Node: {payload['node_id']}" + (f" [{payload['role']}]" if payload.get("role") else ""))
    if payload.get("stage"):
        lines.append(f"Stage: {payload['stage']}")
    if payload.get("what"):
        lines.append(f"Task: {one_line(payload['what'], 300)}")
    if payload.get("why"):
        lines.append(f"Why: {one_line(payload['why'], 400)}")
    if payload.get("last_error"):
        lines.append(f"Last error: {one_line(payload['last_error'], 400)}")
    attempts = payload.get("attempts") or []
    if attempts:
        lines.append("Attempts:")
        for a in attempts:
            if not isinstance(a, dict):
                lines.append(f"{INDENT}- {one_line(a, 200)}")
                continue
            detail = a.get("detail") or (a.get("verification_result") or {}).get("detail") or a.get("error")
            num = a.get("n", a.get("attempt_number", "?"))
            status = a.get("status", a.get("final_status", "?"))
            lines.append(f"{INDENT}#{num} {status}" + (f": {one_line(detail, 200)}" if detail else ""))
    lines.append("Approve to grant more retries; deny halts the run.")
    return "\n".join(lines)


def format_budget_ceiling(payload: dict[str, Any]) -> str:
    lines = []
    if payload.get("node_id"):
        lines.append(f"Node: {payload['node_id']}")
    scope = payload.get("scope", "run")
    lines.append(f"Scope: {scope}")
    lines.append(f"Spent: {_money(payload.get('spent_usd'))} of {_money(payload.get('ceiling_usd'))}")
    if payload.get("new_ceiling_usd") is not None:
        lines.append(f"Approving raises the {scope} ceiling to {_money(payload['new_ceiling_usd'])}.")
    elif payload.get("note"):
        lines.append(one_line(payload["note"]))
    return "\n".join(lines)


def format_merge_conflict(payload: dict[str, Any]) -> str:
    lines = [
        f"Node: {payload.get('node_id', '?')}",
        f"Merge: {payload.get('branch', '?')} -> {payload.get('integration_branch', '?')}",
    ]
    files = payload.get("conflicted_files") or []
    if files:
        lines.append("Conflicted files:")
        lines += [f"{INDENT}{f}" for f in files]
    markers = payload.get("unresolved_markers") or []
    if markers:
        lines.append(f"Conflict markers left in: {', '.join(str(m) for m in markers)}")
    if payload.get("resolver_status"):
        lines.append(f"Resolver: {payload['resolver_status']}")
    if payload.get("reason"):
        lines.append(f"Reason: {one_line(payload['reason'], 400)}")
    lines.append("Approve to retry the node; deny halts the run.")
    return "\n".join(lines)


def format_generic(payload: dict[str, Any]) -> str:
    lines = []
    for k, v in payload.items():
        if k in _HIDDEN_KEYS:
            continue
        val = v if isinstance(v, str) else json.dumps(v, default=str)
        lines.append(f"{k}: {one_line(val, 300)}")
    return "\n".join(lines)


_FORMATTERS = {
    "escalation": format_escalation,
    "replan": format_replan,
    "retry_ceiling": format_retry_ceiling,
    "budget_ceiling": format_budget_ceiling,
    "merge_conflict": format_merge_conflict,
}


def format_payload(kind: str, payload: dict[str, Any] | None) -> str:
    """Readable multi-line body for an approval payload of the given kind."""
    kind = getattr(kind, "value", kind)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):  # malformed (e.g. a string): show it, don't raise
        return one_line(payload, 300)
    payload = dict(payload)
    fmt = _FORMATTERS.get(str(kind), format_generic)
    try:
        return fmt(payload)
    except Exception:  # noqa: BLE001 - malformed payload: never break the UI over it
        return format_generic(payload)


def kind_label(kind: str, payload: dict[str, Any] | None = None) -> str:
    kind = str(getattr(kind, "value", kind))
    if kind == "escalation" and isinstance(payload, dict) and ("plan" in payload or "plan_summary" in payload):
        return "plan approval"
    return kind.replace("_", " ")


def format_approval(
    kind: str, title: str, payload: dict[str, Any] | None, approval_id: str | None = None,
) -> str:
    """Header (kind + title + id) followed by :func:`format_payload`."""
    head = f"[{kind_label(kind, payload)}] {title}"
    if approval_id:
        head += f"\nid: {approval_id}"
    body = format_payload(kind, payload)
    return f"{head}\n\n{body}" if body else head


def summarize_approval(kind: str, title: str, payload: dict[str, Any] | None, limit: int = 600) -> str:
    """Short body for notifications: title line plus the readable payload, line-truncated."""
    return truncate_lines(f"{kind_label(kind, payload)}: {title}\n{format_payload(kind, payload)}".rstrip(), limit)


def raw_payload_json(payload: dict[str, Any] | None, limit: int | None = None) -> str:
    """The raw payload as indented JSON (minus bookkeeping keys)."""
    keep = {k: v for k, v in (payload or {}).items() if k not in _HIDDEN_KEYS}
    text = json.dumps(keep, indent=2, default=str)
    return truncate(text, limit) if limit is not None else text
