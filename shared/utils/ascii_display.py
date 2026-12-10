"""ASCII display layouts for agent exchanges, discovery, and trace output."""

MAX_WIDTH = 70


def _pad(text: str, width: int = MAX_WIDTH - 4) -> str:
    if len(text) > width:
        return text[: width - 1] + ">"
    return text.ljust(width)


def _box(label: str, lines: list[str]) -> str:
    border = "+" + "-" * (MAX_WIDTH - 2) + "+"
    rows = [border]
    rows.append("|  " + _pad(label) + "|")
    rows.append(border)
    for line in lines:
        rows.append("|  " + _pad(line) + "|")
    rows.append(border)
    return "\n".join(rows)


def query_block(question: str, source: str = "", user: str = "", ts: str = "") -> str:
    lines = [f'"{question}"']
    meta_parts = []
    if source:
        meta_parts.append(f"source: {source}")
    if user:
        meta_parts.append(f"user: {user}")
    if ts:
        meta_parts.append(f"ts: {ts}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))
    return _box("QUERY", lines)


def response_block(
    summary: str, status: str = "OK", tokens: str = "", latency: str = "", cost: str = ""
) -> str:
    lines = [f">> {summary}"]
    lines.append(f"STATUS: {status}")
    stat_parts = []
    if tokens:
        stat_parts.append(f"tokens: {tokens}")
    if latency:
        stat_parts.append(f"latency: {latency}")
    if cost:
        stat_parts.append(f"cost: {cost}")
    if stat_parts:
        lines.append(" | ".join(stat_parts))
    return _box("AGENT RESPONSE", lines)


def exchange_block(
    question: str,
    summary: str,
    status: str = "OK",
    source: str = "",
    user: str = "",
    ts: str = "",
    tokens: str = "",
    latency: str = "",
    cost: str = "",
) -> str:
    q = query_block(question, source=source, user=user, ts=ts)
    connector = " " * 30 + "|\n" + " " * 30 + "v"
    r = response_block(summary, status=status, tokens=tokens, latency=latency, cost=cost)
    return f"{q}\n{connector}\n{r}"


def stage_block(title: str, lines: list[str]) -> str:
    """Announce a pipeline stage (phase or numbered step) with a summary."""
    return _box(title, [f"* {line}" for line in lines])


def discovery_block(title: str, findings: list[str]) -> str:
    # The prefix is added here, but rules/00-zone-questions.md shows the *rendered*
    # title, so callers reasonably pass it already prefixed. Absorb it either way.
    title = title.strip()
    if title.upper().startswith("DISCOVERED:"):
        title = title[len("DISCOVERED:"):].lstrip()
    lines = []
    for f in findings:
        lines.append(f"* {f}")
    return _box(f"DISCOVERED: {title}", lines)


def entity_block(entities: list[dict]) -> str:
    lines = []
    row = ""
    for i, e in enumerate(entities):
        name = e.get("name", "?")
        cols = e.get("columns", 0)
        etype = e.get("type", "?")
        cell = f"[{name} ({cols} cols, {etype})]"
        if len(row) + len(cell) + 3 > MAX_WIDTH - 4:
            lines.append(row.rstrip())
            row = ""
        row += cell + "  "
    if row.strip():
        lines.append(row.rstrip())
    return _box("DISCOVERED ENTITIES", lines)


def checklist_block(title: str, items: list[tuple[bool, str]]) -> str:
    lines = []
    for done, text in items:
        mark = "x" if done else " "
        lines.append(f"[{mark}] {text}")
    return _box(title, lines)


PHASES = [
    (0, "Health Check", "checking tools and connections"),
    (1, "Discovery", "your answers drive every rule"),
    (2, "Dedup / Validate", "overlap and connectivity"),
    (3, "Profile", "sampling your data"),
    (4, "Build", "agents build, tests gate steps"),
    (5, "Deploy", "ship, verify, then go live"),
]


def phase_tracker(current: int, workload: str = "", note: str = "") -> str:
    """Progress banner: which phase is running, which are done. Pure ASCII, width 70."""
    if not any(n == current for n, _, _ in PHASES):
        raise ValueError(f"unknown phase {current}; expected 0-{PHASES[-1][0]}")
    last = PHASES[-1][0]
    barw = 30
    filled = round(barw * current / last)
    pct = round(100 * current / last)
    title = f"PHASE {current} OF {last} - {dict((n, t) for n, t, _ in PHASES)[current].upper()}"
    if workload:
        title += f"  [{workload}]"
    lines = [f"[{'#' * filled}{'-' * (barw - filled)}] {pct:3d}%", ""]
    for n, name, blurb in PHASES:
        mark = "[x]" if n < current else "[>]" if n == current else "[ ]"
        tail = f"  <-- {blurb}" if n == current else ""
        lines.append(f"{mark} {n}  {name}{tail}")
    if note:
        lines += ["", f"* {note}"]
    return _box(title, lines)


_LOGO = [
    "  ###    ####     ###    ####  ",
    " #   #   #   #   #   #   #   # ",
    " #####   #   #   #   #   ####  ",
    " #   #   #   #   #   #   #     ",
    " #   #   ####     ###    #     ",
]


def title_banner(subtitle: str = "Agentic Data Onboarding System") -> str:
    """ADOP logo, shown once at the very start of a run (before PHASE 0)."""
    border = "+" + "-" * (MAX_WIDTH - 2) + "+"
    inner = MAX_WIDTH - 2
    rows = [border, "|" + " " * inner + "|"]
    rows += ["|" + line.center(inner) + "|" for line in _LOGO]
    rows += ["|" + " " * inner + "|", "|" + subtitle.center(inner) + "|",
             "|" + "Bronze -> Silver -> Gold".center(inner) + "|", border]
    return "\n".join(rows)


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["title"]:
        raise SystemExit(print(title_banner()))

    for p in (sys.argv[1:] or [str(n) for n, _, _ in PHASES]):
        print(phase_tracker(int(p)))
