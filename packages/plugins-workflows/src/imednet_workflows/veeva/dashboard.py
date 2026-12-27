"""Aggregates one Study into a self-contained HTML dashboard."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date
from html import escape
from importlib.resources import files
from string import Template
from typing import Any

from .planner import EntityKind, SourceData, SyncAction, SyncPlan

ENROLLED = "Enrolled"
_PLOT_WIDTH, _PLOT_HEIGHT = 560, 200
_PLOT_LEFT, _PLOT_TOP, _PLOT_RIGHT, _PLOT_BOTTOM = 52, 12, 12, 28


@dataclass(frozen=True, slots=True)
class Alignment:
    """How many iMednet rows of one kind already match Vault."""

    in_sync: int
    waiting: int
    attention: int


@dataclass(frozen=True, slots=True)
class SiteRow:
    """One Site's counts on both sides. ``vault_subjects`` is None when it is not matched."""

    site: str
    subjects: int
    enrolled: int
    visits: int
    vault_subjects: int | None
    attention: int


@dataclass(frozen=True, slots=True)
class AttentionRow:
    """How many rows are blocked for the same reason."""

    kind: EntityKind
    reason: str
    count: int


@dataclass(frozen=True, slots=True)
class DashboardData:
    """Study metrics. Holds counts only: no Subject identifiers."""

    study_key: str
    generated_at: str
    simulated: bool
    alignment: dict[str, Alignment]
    subjects_by_status: dict[str, int]
    enrollment: list[tuple[str, int]]
    enrolled_without_date: int
    sites: list[SiteRow]
    attention: list[AttentionRow]
    warnings: list[str] = field(default_factory=list)

    @property
    def subjects(self) -> int:
        """Return the number of live iMednet Subjects."""
        return sum(self.subjects_by_status.values())

    def to_dict(self) -> dict[str, Any]:
        """Return the metrics as JSON-ready data."""
        return asdict(self)


def _alignment(plan: SyncPlan, kind: EntityKind) -> Alignment:
    actions = Counter(change.action for change in plan.changes if change.kind == kind)
    return Alignment(
        in_sync=actions[SyncAction.UNCHANGED],
        waiting=sum(actions[a] for a in (SyncAction.CREATE, SyncAction.LINK, SyncAction.UPDATE)),
        attention=actions[SyncAction.BLOCKED],
    )


def _enrollment_dates(source: SourceData) -> list[str]:
    dates: list[str] = []
    for subject in source.subjects:
        text = str(subject.enrollment_start_date or "")[:10]
        if subject.is_deleted or not text:
            continue
        try:
            dates.append(date.fromisoformat(text).isoformat())
        except ValueError:
            continue
    return sorted(dates)


def build_dashboard(
    source: SourceData, plan: SyncPlan, *, simulated: bool = False
) -> DashboardData:
    """Count one Study's Subjects and Visits, and how far Vault matches them."""
    live = [s for s in source.subjects if not s.is_deleted]
    site_of = {s.subject_id: s.site_id for s in live}
    subjects = Counter(s.site_id for s in live)
    enrolled = Counter(s.site_id for s in live if str(s.subject_status or "") == ENROLLED)
    visits = Counter(
        site_of[v.subject_id] for v in source.visits if v.subject_id in site_of and not v.deleted
    )
    blocked = [c for c in plan.changes if c.action is SyncAction.BLOCKED]
    blocked_sites = Counter(c.site_label for c in blocked)
    reasons = Counter((c.kind, c.reason or "") for c in blocked)
    dates = _enrollment_dates(source)
    cumulative = {day: index for index, day in enumerate(dates, start=1)}
    return DashboardData(
        study_key=plan.study_key,
        generated_at=plan.created_at.isoformat(timespec="minutes"),
        simulated=simulated,
        alignment={"Subjects": _alignment(plan, "subject"), "Visits": _alignment(plan, "visit")},
        subjects_by_status=dict(
            Counter(str(s.subject_status or "No status") for s in live).most_common()
        ),
        enrollment=list(cumulative.items()),
        enrolled_without_date=sum(
            str(s.subject_status or "") == ENROLLED and not s.enrollment_start_date for s in live
        ),
        sites=[
            SiteRow(
                site=site.site_name or str(site.site_id),
                subjects=subjects[site.site_id],
                enrolled=enrolled[site.site_id],
                visits=visits[site.site_id],
                vault_subjects=plan.vault_subjects.get(site.site_id or 0),
                attention=blocked_sites[site.site_name],
            )
            for site in source.sites
        ],
        attention=[AttentionRow(k, reason, n) for (k, reason), n in reasons.most_common()],
        warnings=list(plan.warnings),
    )


def _tile(label: str, value: str, note: str) -> str:
    return (
        f'<div class="tile"><div class="label">{escape(label)}</div>'
        f'<div class="value">{escape(value)}</div><div class="note">{escape(note)}</div></div>'
    )


def _table(caption: str, headers: list[str], rows: list[list[str | int]]) -> str:
    numeric = {i for row in rows for i, value in enumerate(row) if isinstance(value, int)}

    def cell(value: str | int, index: int) -> str:
        text = escape(f"{value:,}" if isinstance(value, int) else value)
        if index == 0:
            return f'<th scope="row">{text}</th>'
        return f"<td{' class=number' if index in numeric else ''}>{text}</td>"

    head = "".join(
        f'<th scope="col"{" class=number" if i in numeric else ""}>{escape(name)}</th>'
        for i, name in enumerate(headers)
    )
    body = "".join(f"<tr>{''.join(cell(v, i) for i, v in enumerate(row))}</tr>" for row in rows)
    return (
        f'<div class="scroll"><table><caption class="sr">{escape(caption)}</caption>'
        f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _status_chart(counts: dict[str, int]) -> str:
    if not counts:
        return '<p class="empty">No Subjects yet.</p>'
    peak = max(counts.values())
    return "".join(
        f'<div class="bar-row" tabindex="0" data-tip="{escape(name)}: {count:,} Subjects">'
        f'<span class="bar-name">{escape(name)}</span><span class="bar-track">'
        f'<span class="bar" style="width:{count / peak:.2%}"></span></span>'
        f'<span class="bar-value">{count:,}</span></div>'
        for name, count in counts.items()
    )


def _alignment_chart(alignment: dict[str, Alignment]) -> str:
    rows: list[str] = []
    for name, part in alignment.items():
        total = part.in_sync + part.waiting + part.attention
        if not total:
            rows.append(
                f'<div class="stack-name">{name}</div><p class="empty">Nothing to sync.</p>'
            )
            continue
        blocks = "".join(
            f'<span class="block {css}" style="flex-grow:{count}" tabindex="0" '
            f'data-tip="{name}, {label}: {count:,} of {total:,} ({count / total:.0%})">'
            f"</span>"
            for css, label, count in (
                ("synced", "in sync", part.in_sync),
                ("waiting", "ready to sync", part.waiting),
                ("attention", "needs attention", part.attention),
            )
            if count
        )
        rows.append(
            f'<div class="stack-name">{name} <span>{part.in_sync:,} of {total:,} in sync</span>'
            f'</div><div class="stack">{blocks}</div>'
        )
    return "".join(rows)


def _axis_step(peak: int) -> int:
    """Return a round step (1, 2 or 5 times a power of ten) giving at most five gridlines."""
    scale = 1
    while True:
        for factor in (1, 2, 5):
            if peak <= factor * scale * 5:
                return factor * scale
        scale *= 10


def _enrollment_chart(points: list[tuple[str, int]]) -> str:
    if not points:
        return '<p class="empty">No enrollment dates in iMednet yet.</p>'
    days = [date.fromisoformat(day).toordinal() for day, _ in points]
    span = max(days[-1] - days[0], 1)
    step = _axis_step(points[-1][1])
    top = -(-points[-1][1] // step) * step
    width = _PLOT_WIDTH - _PLOT_LEFT - _PLOT_RIGHT
    height = _PLOT_HEIGHT - _PLOT_TOP - _PLOT_BOTTOM

    def y_of(value: int) -> float:
        return round(_PLOT_TOP + height * (1 - value / top), 1)

    marks = [
        {
            "x": round(_PLOT_LEFT + width * (day - days[0]) / span, 1),
            "y": y_of(n),
            "t": f"{when}: {n:,} enrolled",
        }
        for day, (when, n) in zip(days, points, strict=True)
    ]
    grid = "".join(
        f'<line class="{"axis" if value == 0 else "grid"}" x1="{_PLOT_LEFT}" '
        f'x2="{_PLOT_WIDTH - _PLOT_RIGHT}" y1="{y_of(value)}" y2="{y_of(value)}"/>'
        f'<text x="{_PLOT_LEFT - 8}" y="{y_of(value) + 4}" text-anchor="end">{value:,}</text>'
        for value in range(0, top + 1, step)
    )
    # Enrollment changes on a day and then holds, so the line steps instead of sloping.
    path = f"M{marks[0]['x']} {marks[0]['y']}" + "".join(
        f"H{mark['x']}V{mark['y']}" for mark in marks[1:]
    )
    last = marks[-1]
    ends = f'<text x="{_PLOT_LEFT}" y="{_PLOT_HEIGHT - 6}">{points[0][0]}</text>'
    if len(points) > 1:
        ends += (
            f'<text x="{_PLOT_WIDTH - _PLOT_RIGHT}" y="{_PLOT_HEIGHT - 6}" '
            f'text-anchor="end">{points[-1][0]}</text>'
        )
    table = _table("Cumulative enrollment", ["Date", "Enrolled"], [[d, n] for d, n in points])
    return (
        f'<svg id="enrollment" viewBox="0 0 {_PLOT_WIDTH} {_PLOT_HEIGHT}" role="img" '
        f"data-points='{escape(json.dumps(marks))}' "
        f'aria-label="Cumulative enrollment, {points[-1][1]:,} by {points[-1][0]}">'
        f'{grid}{ends}<path class="line" d="{path}"/>'
        f'<line class="cross" y1="{_PLOT_TOP}" y2="{_PLOT_TOP + height}" hidden/>'
        f'<circle class="dot" r="5" cx="{last["x"]}" cy="{last["y"]}"/></svg>'
        f"<details><summary>Show as table</summary>{table}</details>"
    )


def _attention_list(data: DashboardData) -> str:
    if not data.attention:
        return '<p class="empty">Nothing is blocked.</p>'
    return _table(
        "Rows that need attention",
        ["Reason", "Type", "Rows"],
        [[row.reason, row.kind.title(), row.count] for row in data.attention],
    )


def render_dashboard(data: DashboardData) -> str:
    """Return the dashboard as one HTML file with no external requests."""
    parts = data.alignment.values()
    in_sync = sum(p.in_sync for p in parts)
    total = in_sync + sum(p.waiting + p.attention for p in parts)
    attention = sum(p.attention for p in parts)
    matched = sum(row.vault_subjects is not None for row in data.sites)
    notes = list(data.warnings)
    if data.enrolled_without_date:
        notes.append(
            f"{data.enrolled_without_date:,} enrolled Subjects have no enrollment date in iMednet, "
            "so the enrollment chart leaves them out."
        )
    template = Template(files(__package__).joinpath("dashboard.html").read_text(encoding="utf-8"))
    return template.substitute(
        study=escape(data.study_key),
        generated=escape(data.generated_at.replace("T", " ").replace("+00:00", " UTC")),
        banner='<p class="banner">Simulated data. Not a real Study.</p>' if data.simulated else "",
        tiles="".join(
            (
                _tile(
                    "In sync with Vault",
                    f"{in_sync / total:.0%}" if total else "-",
                    f"{in_sync:,} of {total:,} Subjects and Visits",
                ),
                _tile(
                    "Subjects",
                    f"{data.subjects:,}",
                    f"{data.subjects_by_status.get(ENROLLED, 0):,} currently enrolled",
                ),
                _tile("Sites", f"{len(data.sites):,}", f"{matched:,} matched to Vault"),
                _tile("Needs attention", f"{attention:,}", "Blocked until resolved"),
            )
        ),
        alignment=_alignment_chart(data.alignment),
        status=_status_chart(data.subjects_by_status),
        enrollment=_enrollment_chart(data.enrollment),
        attention=_attention_list(data),
        sites=_table(
            "Sites",
            ["Site", "Subjects", "Enrolled", "Visits", "Subjects in Vault", "Needs attention"],
            [
                [
                    row.site,
                    row.subjects,
                    row.enrolled,
                    row.visits,
                    "Not matched" if row.vault_subjects is None else row.vault_subjects,
                    row.attention,
                ]
                for row in data.sites
            ],
        ),
        notes="".join(f"<li>{escape(note)}</li>" for note in notes),
    )
