#!/usr/bin/env python3
"""KPMG TWOA Defect aging for E2E-* labelled defects (GitHub Pages snapshot).

Source: gate-pd232 (profile kpmg-atlassian-dependencies).
Scope: issuetype = Defect with any label starting with E2E-.
"""

from __future__ import annotations

import argparse
import html
import os
import statistics
import sys
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from artifact.atlassian import AtlassianAdapter  # noqa: E402

from extensions.twoa_programme.jira_search import search_all  # noqa: E402

NZ_TZ = ZoneInfo("Pacific/Auckland")
DEFAULT_PROFILE = "kpmg-atlassian-dependencies"
DEFAULT_OUTPUT = _REPO_ROOT / "docs" / "sefk" / "e2e-defect-aging.html"
SEVERITY_FIELD = "customfield_10309"

AGE_BANDS: list[tuple[str, int | None]] = [
    ("0–2", 2),
    ("3–5", 5),
    ("6–10", 10),
    ("11–20", 20),
    ("21+", None),
]

FIXING_STATUSES = frozenset(
    {
        "Open",
        "In Progress",
        "Reopened",
        "Update Tenants",
        "Validate Master Tenant",
    }
)
RETESTING_STATUSES = frozenset({"Retest"})
PARKED_STATUSES = frozenset({"Deferred"})
CLOSED_STATUSES = frozenset({"Closed", "Rejected"})


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build KPMG E2E Defect aging HTML for GitHub Pages."
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write the HTML report snapshot.",
    )
    parser.add_argument(
        "--profile",
        default=DEFAULT_PROFILE,
        help=f"Atlassian profile (default: {DEFAULT_PROFILE}).",
    )
    parser.add_argument(
        "--profiles-dir",
        default=None,
        help="Profiles directory (default: ARTIFACT_PROFILES_DIR or config/profiles).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help=f"Output HTML path (default: {DEFAULT_OUTPUT}).",
    )
    return parser.parse_args()


def normalize_text(value: Any, default: str = "—") -> str:
    if value is None:
        return default
    if isinstance(value, dict):
        for key in ("value", "name", "displayName"):
            if value.get(key):
                return str(value[key]).strip() or default
        return default
    text = str(value).strip()
    return text if text else default


def parse_jira_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def nz_date(value: datetime | None) -> date | None:
    if value is None:
        return None
    return value.astimezone(NZ_TZ).date()


def working_days_between(start: date, end: date) -> int:
    """Inclusive-of-start exclusive-of-end style age: count weekdays from start to end.

    If created on a weekday, that day counts as day 0 until the next working day.
    Age in working days = number of weekdays strictly after start up to and including end,
    with same-day = 0.
    """
    if end < start:
        return 0
    days = 0
    cursor = start
    while cursor < end:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            days += 1
    return days


def age_band(age_wd: int) -> str:
    for label, upper in AGE_BANDS:
        if upper is None or age_wd <= upper:
            return label
    return "21+"


def ownership_bucket(status: str) -> str:
    if status in RETESTING_STATUSES:
        return "Testers retesting"
    if status in FIXING_STATUSES:
        return "KPMG fixing"
    if status in PARKED_STATUSES:
        return "Parked (Deferred)"
    if status == "Closed":
        return "Closed"
    if status == "Rejected":
        return "Rejected"
    return f"Other ({status})"


def age_end_date(
    status: str,
    *,
    as_of: date,
    resolution: date | None,
    updated: date | None,
) -> date:
    """Open items age to as-of; Closed/Rejected age to resolution (fallback updated)."""
    if status in CLOSED_STATUSES:
        return resolution or updated or as_of
    return as_of


def issue_link(base: str, key: str) -> str:
    return f"{base.rstrip('/')}/browse/{key}"


def e2e_labels(labels: list[Any]) -> list[str]:
    return sorted({str(lab) for lab in labels if str(lab).startswith("E2E-")})


def failed_retest_count(issue: dict[str, Any]) -> int:
    """Count RETEST → REOPENED transitions in changelog."""
    count = 0
    for history in (issue.get("changelog") or {}).get("histories", []) or []:
        for item in history.get("items", []) or []:
            if item.get("field") != "status":
                continue
            if (
                normalize_text(item.get("fromString"), "") == "Retest"
                and normalize_text(item.get("toString"), "") == "Reopened"
            ):
                count += 1
    return count


def heatmap_table(
    rows: list[str],
    cols: list[str],
    matrix: dict[tuple[str, str], int],
    row_label: str,
) -> str:
    header = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    body_rows: list[str] = []
    for row in rows:
        cells = "".join(
            f"<td class='n'>{matrix.get((row, col), 0)}</td>" for col in cols
        )
        body_rows.append(
            f"<tr><th scope='row'>{html.escape(row)}</th>{cells}</tr>"
        )
    return (
        f"<table class='heat'><thead><tr><th>{html.escape(row_label)}</th>"
        f"{header}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>"
    )


def median_or_dash(values: list[int]) -> str:
    if not values:
        return "—"
    return f"{statistics.median(values):.0f}"


def main() -> int:
    args = parse_args()
    profiles_dir = args.profiles_dir or os.environ.get(
        "ARTIFACT_PROFILES_DIR", str(_REPO_ROOT / "config" / "profiles")
    )
    adapter = AtlassianAdapter.from_profile(args.profile, profiles_dir=profiles_dir)
    base = (getattr(adapter, "site_url", None) or adapter.http.base_url or "").rstrip("/")
    if "api.atlassian.com" in base:
        base = "https://gate-pd232.atlassian.net"

    as_of = datetime.now(NZ_TZ).date()
    jql = "project = TWOA AND issuetype = Defect ORDER BY created ASC"
    fields = [
        "summary",
        "status",
        "priority",
        "labels",
        "created",
        "updated",
        "resolutiondate",
        "assignee",
        SEVERITY_FIELD,
    ]
    raw = search_all(adapter, jql, fields, expand="changelog", page_size=100)
    issues = [
        issue
        for issue in raw
        if e2e_labels((issue.get("fields") or {}).get("labels") or [])
    ]

    rows: list[dict[str, Any]] = []
    for issue in issues:
        fields_data = issue.get("fields") or {}
        key = normalize_text(issue.get("key"), "")
        status = normalize_text((fields_data.get("status") or {}).get("name"), "")
        priority = normalize_text((fields_data.get("priority") or {}).get("name"), "Unspecified")
        severity = normalize_text(fields_data.get(SEVERITY_FIELD), "Unspecified")
        created = parse_jira_datetime(fields_data.get("created"))
        created_d = nz_date(created) or as_of
        resolution_d = nz_date(parse_jira_datetime(fields_data.get("resolutiondate")))
        updated_d = nz_date(parse_jira_datetime(fields_data.get("updated")))
        end_d = age_end_date(
            status, as_of=as_of, resolution=resolution_d, updated=updated_d
        )
        age_wd = working_days_between(created_d, end_d)
        age_basis = (
            "to resolution"
            if status in CLOSED_STATUSES
            else "still open"
        )
        fails = failed_retest_count(issue)
        labels = e2e_labels(fields_data.get("labels") or [])
        rows.append(
            {
                "key": key,
                "summary": normalize_text(fields_data.get("summary")),
                "status": status,
                "priority": priority,
                "severity": severity,
                "assignee": normalize_text(
                    (fields_data.get("assignee") or {}).get("displayName"), "Unassigned"
                ),
                "owner": ownership_bucket(status),
                "age_wd": age_wd,
                "age_basis": age_basis,
                "band": age_band(age_wd),
                "failed_retest": fails,
                "labels": labels,
                "created": created_d.isoformat(),
            }
        )

    active = [r for r in rows if r["owner"] in {"KPMG fixing", "Testers retesting"}]
    parked = [r for r in rows if r["owner"] == "Parked (Deferred)"]
    closed = [r for r in rows if r["owner"] == "Closed"]
    rejected = [r for r in rows if r["owner"] == "Rejected"]
    open_like = [r for r in rows if r["owner"] not in {"Closed", "Rejected"}]
    band_labels = [label for label, _ in AGE_BANDS]

    priority_order = ["Highest", "High", "Medium", "Low", "Lowest", "Unspecified"]
    seen_priorities = {r["priority"] for r in active}
    priority_rows = [p for p in priority_order if p in seen_priorities] + sorted(
        seen_priorities - set(priority_order)
    )

    severity_order = ["Critical", "Blocker", "Major", "Minor", "Cosmetic", "Unspecified"]
    seen_severities = {r["severity"] for r in active}
    severity_rows = [s for s in severity_order if s in seen_severities] + sorted(
        seen_severities - set(severity_order)
    )

    pri_matrix: dict[tuple[str, str], int] = defaultdict(int)
    sev_matrix: dict[tuple[str, str], int] = defaultdict(int)
    for r in active:
        pri_matrix[(r["priority"], r["band"])] += 1
        sev_matrix[(r["severity"], r["band"])] += 1

    owner_counts = Counter(r["owner"] for r in rows)
    ever_failed = sum(1 for r in rows if r["failed_retest"] > 0)
    currently_reopened = sum(1 for r in rows if r["status"] == "Reopened")
    fail_events = sum(r["failed_retest"] for r in rows)
    ages = [r["age_wd"] for r in active]
    high_open = sum(1 for r in active if r["priority"] == "High")
    in_retest = sum(1 for r in active if r["owner"] == "Testers retesting")

    label_set = sorted({lab for r in rows for lab in r["labels"]})
    generated = datetime.now(NZ_TZ).strftime("%d %b %Y %H:%M %Z")

    table_body = []
    for r in sorted(rows, key=lambda x: (-x["age_wd"], x["priority"], x["key"])):
        fail_badge = (
            f' <span class="badge-failed">{r["failed_retest"]}× fail</span>'
            if r["failed_retest"]
            else ""
        )
        table_body.append(
            "<tr>"
            f'<td><a href="{html.escape(issue_link(base, r["key"]))}" target="_blank" '
            f'rel="noopener">{html.escape(r["key"])}</a>{fail_badge}</td>'
            f"<td>{html.escape(r['summary'])}</td>"
            f"<td>{html.escape(r['priority'])}</td>"
            f"<td>{html.escape(r['severity'])}</td>"
            f"<td>{html.escape(r['status'])}</td>"
            f"<td>{html.escape(r['owner'])}</td>"
            f"<td class='n'>{r['age_wd']}</td>"
            f"<td>{html.escape(r['band'])}</td>"
            f"<td>{html.escape(r['age_basis'])}</td>"
            f"<td>{html.escape(r['assignee'])}</td>"
            f"<td>{html.escape(', '.join(r['labels']))}</td>"
            "</tr>"
        )

    owner_cards = "".join(
        f"<article class='card'><div class='k'>{html.escape(name)}</div>"
        f"<div class='v'>{count}</div></article>"
        for name, count in sorted(owner_counts.items(), key=lambda x: (-x[1], x[0]))
    )

    doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>KPMG E2E Defect Aging</title>
  <style>
    :root {{
      --bg: #f4f6f8;
      --ink: #172b4d;
      --muted: #5e6c84;
      --accent: #0052cc;
      --card: #ffffff;
      --line: #dfe1e6;
      --warn: #974f0c;
      --bad: #de350b;
    }}
    body {{
      margin: 0;
      font-family: "Segoe UI", Tahoma, Arial, sans-serif;
      color: var(--ink);
      background: radial-gradient(circle at 15% 0%, #e9f2ff 0%, var(--bg) 42%);
    }}
    .wrap {{ max-width: 1280px; margin: 0 auto; padding: 24px; }}
    h1 {{ margin: 0 0 6px; font-size: 28px; }}
    h2 {{ margin: 28px 0 10px; font-size: 18px; }}
    .sub {{ color: var(--muted); margin: 0 0 18px; line-height: 1.45; }}
    .meta {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 12px;
      margin: 18px 0 8px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 10px;
      padding: 12px 14px;
      box-shadow: 0 2px 12px rgba(9, 30, 66, 0.06);
    }}
    .k {{ font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
    .v {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
    .heat, .issues {{
      width: 100%;
      border-collapse: collapse;
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 10px;
      overflow: hidden;
    }}
    .heat th, .heat td, .issues th, .issues td {{
      text-align: left;
      padding: 8px 10px;
      border-top: 1px solid var(--line);
      font-size: 14px;
      vertical-align: top;
    }}
    .heat thead th, .issues thead th {{
      background: #f7f8fa;
      font-size: 12px;
      color: var(--muted);
      text-transform: uppercase;
    }}
    .heat td.n, .issues td.n {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .heat th[scope='row'] {{ background: #fafbfc; white-space: nowrap; }}
    a {{ color: var(--accent); text-decoration: none; }}
    .badge-failed {{
      display: inline-block;
      background: var(--bad);
      color: #fff;
      font-size: 11px;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 3px;
      margin-left: 6px;
    }}
    .note {{
      color: var(--muted);
      font-size: 13px;
      margin: 8px 0 16px;
    }}
    .footer {{ margin-top: 22px; color: var(--muted); font-size: 12px; }}
    .grid-2 {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
      gap: 16px;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>KPMG E2E Defect Aging</h1>
    <p class="sub">
      Project <strong>TWOA</strong> on gate-pd232 · issue type <strong>Defect</strong> ·
      labels matching <strong>E2E-*</strong> ({html.escape(', '.join(label_set) or 'none')}) ·
      as of <strong>{html.escape(as_of.isoformat())}</strong> NZ ·
      includes Closed and Rejected ·
      age = weekdays from created to as-of (still open) or to resolution (Closed/Rejected);
      weekends excluded; public holidays not applied
    </p>

    <section class="meta">
      <article class="card"><div class="k">All E2E Defects</div><div class="v">{len(rows)}</div></article>
      <article class="card"><div class="k">Still open</div><div class="v">{len(open_like)}</div></article>
      <article class="card"><div class="k">Active (Fixing + Retest)</div><div class="v">{len(active)}</div></article>
      <article class="card"><div class="k">Closed</div><div class="v">{len(closed)}</div></article>
      <article class="card"><div class="k">Rejected</div><div class="v">{len(rejected)}</div></article>
      <article class="card"><div class="k">Priority High (active)</div><div class="v">{high_open}</div></article>
      <article class="card"><div class="k">In Retest</div><div class="v">{in_retest}</div></article>
      <article class="card"><div class="k">Currently Reopened</div><div class="v">{currently_reopened}</div></article>
      <article class="card" style="border-color:#de350b"><div class="k">Ever failed retest</div><div class="v" style="color:#de350b">{ever_failed}</div></article>
      <article class="card"><div class="k">Fail events (RETEST→REOPENED)</div><div class="v">{fail_events}</div></article>
      <article class="card"><div class="k">Median age (active, WD)</div><div class="v">{median_or_dash(ages)}</div></article>
      <article class="card"><div class="k">Parked (Deferred)</div><div class="v">{len(parked)}</div></article>
    </section>

    <h2>Ownership</h2>
    <p class="note">
      KPMG fixing = Open, In Progress, Reopened, Update Tenants, Validate Master Tenant ·
      Testers retesting = Retest · Parked = Deferred · Closed / Rejected included
    </p>
    <section class="meta">{owner_cards}</section>

    <h2>Aging heatmaps (active only — still open in Fixing or Retest)</h2>
    <div class="grid-2">
      <div>
        <h2 style="margin-top:0">By Priority</h2>
        {heatmap_table(priority_rows, band_labels, pri_matrix, "Priority")}
      </div>
      <div>
        <h2 style="margin-top:0">By Severity</h2>
        {heatmap_table(severity_rows, band_labels, sev_matrix, "Severity")}
      </div>
    </div>
    <p class="note">
      Priority uses Jira Priority (High / Medium / Low). Severity uses field
      {html.escape(SEVERITY_FIELD)} (e.g. Major / Minor / Cosmetic) — not the same scale.
    </p>

    <h2>Defects</h2>
    <table class="issues">
      <thead>
        <tr>
          <th>Key</th><th>Summary</th><th>Priority</th><th>Severity</th>
          <th>Status</th><th>Owner</th><th>Age WD</th><th>Band</th><th>Age basis</th>
          <th>Assignee</th><th>E2E labels</th>
        </tr>
      </thead>
      <tbody>
        {''.join(table_body) if table_body else '<tr><td colspan="11">No matching defects.</td></tr>'}
      </tbody>
    </table>

    <p class="footer">
      Generated {html.escape(generated)} · profile {html.escape(args.profile)} ·
      JQL: {html.escape(jql)} · then filtered to labels starting with E2E- ·
      Failed retest = changelog transition Retest → Reopened
    </p>
  </div>
</body>
</html>
"""

    summary = (
        f"rows={len(rows)} open={len(open_like)} active={len(active)} "
        f"closed={len(closed)} rejected={len(rejected)} parked={len(parked)} "
        f"ever_failed={ever_failed} fail_events={fail_events}"
    )
    if not args.write:
        print(summary)
        print("Pass --write to save the HTML snapshot.")
        return 0

    out_path = Path(args.output)
    if not out_path.is_absolute():
        out_path = _REPO_ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    print(str(out_path))
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
