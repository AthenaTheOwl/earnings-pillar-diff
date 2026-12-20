from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

from earnings_pillar_diff.model import build_delta_rows, normalize_line_items
from earnings_pillar_diff.scoring import (
    DEFAULT_USER_AGENT,
    TICKERS,
    comparison_basis,
    filing_form,
    fiscal_period_end,
    require_action,
    require_ticker,
)
from earnings_pillar_diff.xbrl import (
    extract_facts,
    is_lease_axis,
    is_lease_commitment,
    line_item_label,
    line_items_for_period,
)

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"


def load_json(path: Path) -> Any:
    # Surface bad --prior-file/--current-file/--delta-file paths as clean CLI
    # errors instead of raw tracebacks: a missing, unreadable, or directory
    # path is user input, not a bug.
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path} is not valid JSON: {exc}") from exc


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def request_text(url: str, user_agent: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return response.read().decode("utf-8", errors="replace")


def command_fetch(args: argparse.Namespace) -> int:
    try:
        ticker = require_ticker(args.ticker)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    user_agent = args.user_agent or DEFAULT_USER_AGENT

    if args.filing_url:
        filing_url = args.filing_url
        filing_text = request_text(filing_url, user_agent)
    else:
        cik = TICKERS[ticker]
        submissions_url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        submissions = json.loads(request_text(submissions_url, user_agent))
        recent = submissions["filings"]["recent"]
        desired_form = filing_form(args.quarter)
        # match the requested fiscal period, not just the form: the newest
        # 10-K is not the 10-K for an older --quarter.
        try:
            period_end = fiscal_period_end(args.quarter, submissions.get("fiscalYearEnd", ""))
        except ValueError as exc:
            raise SystemExit(f"{exc}; pass --filing-url instead") from exc
        report_dates = recent.get("reportDate") or []

        def matches_period(idx: int) -> bool:
            try:
                reported = dt.date.fromisoformat(report_dates[idx])
            except (IndexError, TypeError, ValueError):
                return False
            # 52/53-week fiscal calendars end a few days off the nominal date
            return abs((reported - period_end).days) <= 15

        selected_index = next(
            (
                idx
                for idx, form in enumerate(recent["form"])
                if form == desired_form
                and recent["primaryDocument"][idx]
                and matches_period(idx)
            ),
            None,
        )
        if selected_index is None:
            raise SystemExit(
                f"no {desired_form} filing for {ticker} {args.quarter} "
                f"(period ending ~{period_end.isoformat()}); pass --filing-url"
            )
        accession = recent["accessionNumber"][selected_index]
        primary = recent["primaryDocument"][selected_index]
        cik_int = str(int(cik))
        accession_path = accession.replace("-", "")
        filing_url = (
            "https://www.sec.gov/Archives/edgar/data/"
            f"{cik_int}/{accession_path}/{primary}"
        )
        filing_text = request_text(filing_url, user_agent)

    suffix = ".htm" if "<html" in filing_text.lower() else ".txt"
    filing_path = output_dir / f"{ticker}-{args.quarter}{suffix}"
    filing_path.write_text(filing_text, encoding="utf-8")
    write_json(
        output_dir / f"{ticker}-{args.quarter}.meta.json",
        {
            "ticker": ticker,
            "quarter": args.quarter,
            "filing_url": filing_url,
            "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "path": filing_path.as_posix(),
        },
    )
    print(f"wrote {filing_path}")
    return 0


def command_extract(args: argparse.Namespace) -> int:
    path = Path(args.filing)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise SystemExit(f"cannot read {path}: {exc.strerror or exc}") from exc
    rows = line_items_for_period(
        extract_facts(text), args.period_end, args.duration_months, args.anchor
    )
    if args.tag:
        wanted = set(args.tag)
        rows = [row for row in rows if row["tag"] in wanted]
    if not rows:
        raise SystemExit(f"no USD facts in {path} for period ending {args.period_end}")
    write_json(Path(args.output), {"line_items": rows})
    print(f"wrote {args.output} ({len(rows)} fact(s))")
    return 0


def command_diff(args: argparse.Namespace) -> int:
    ticker = args.ticker.upper()
    prior_items = normalize_line_items(load_json(Path(args.prior_file)))
    current_items = normalize_line_items(load_json(Path(args.current_file)))
    rows = build_delta_rows(prior_items, current_items, args.anchor)
    row_dicts = [row.to_dict() for row in rows]

    output = Path(args.output)
    write_json(
        output,
        {
            "ticker": ticker,
            "quarter": args.quarter,
            "basis": "USD millions unless noted",
            "material_deltas": [row for row in row_dicts if row["material"]],
            "all_deltas": row_dicts,
        },
    )
    print(f"wrote {output}")
    return 0


def fmt_number(value: float) -> str:
    if value.is_integer():
        return f"{int(value):,}"
    return f"{value:,.1f}"


def fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:+.1f}%"


def command_memo(args: argparse.Namespace) -> int:
    try:
        action = require_action(args.action)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    payload = load_json(Path(args.delta_file))
    deltas = payload.get("material_deltas", [])
    if not deltas:
        raise SystemExit("delta file has no material_deltas")

    pillars = [item.strip() for item in args.pillars.split(",") if item.strip()]
    if not pillars:
        raise SystemExit("--pillars must name at least one pillar")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    lines = [
        "---",
        f"ticker: {args.ticker.upper()}",
        f"quarter: {args.quarter}",
        f"filing_url: {args.filing_url}",
        f"filing_date: {args.filing_date}",
        "pillars_affected:",
    ]
    lines.extend(f"  - {pillar}" for pillar in pillars)
    lines.extend(
        [
            f"action: {action}",
            f'revert_threshold: "{args.revert_threshold}"',
            "---",
            "",
            "## Line-item deltas",
            "| XBRL tag | Reported as | Prior | Current | Delta | EDGAR anchor |",
            "|---|---|---:|---:|---:|---|",
        ]
    )
    for row in deltas:
        delta_text = f"{fmt_number(float(row['delta']))} ({fmt_pct(row.get('percent_delta'))})"
        axis = str(row.get("axis") or "")
        tag_cell = f"{row['tag']} on {axis}" if axis else str(row["tag"])
        lines.append(
            "| "
            f"{tag_cell} | {reported_as(row)} | {fmt_number(float(row['prior']))} | "
            f"{fmt_number(float(row['current']))} | {delta_text} | "
            f"[{row['tag']}]({row.get('anchor') or args.filing_url}) |"
        )
    lines.extend(
        [
            "",
            "## Pillar effects",
            *(f"- {pillar} CONFIRMS: material filing deltas changed the tracked input." for pillar in pillars),
            "",
            "## Action",
            f"{action}.",
            "",
            "## Revert threshold",
            args.revert_threshold,
            "",
        ]
    )
    output.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {output}")
    return 0


def reported_as(row: dict[str, Any]) -> str:
    """Name a delta row by what it measures, with the members it summed.

    The name comes from the tag and its axis, never from a free-text label:
    a purchase-obligation tag on a lease axis is a lease commitment, and its
    value is the sum of the lease-class members on each side.
    """
    axis = str(row.get("axis") or "")
    label = line_item_label(str(row.get("tag", "")), axis)
    if not is_lease_axis(axis):
        return label
    prior = " + ".join(row.get("prior_members") or []) or "none"
    current = " + ".join(row.get("current_members") or []) or "none"
    return f"{label}, lease classes summed (prior: {prior}; current: {current})"


def latest_report(reports_dir: Path = REPORTS) -> Path | None:
    return max(
        reports_dir.glob("*.jsonl"),
        key=lambda path: (read_report(path)[0].get("filing_date") or "", path.name),
        default=None,
    )


def read_report(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Split a report jsonl into its single header row and its delta rows."""
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    header: dict[str, Any] = {}
    deltas: list[dict[str, Any]] = []
    for row in rows:
        if row.get("type") == "report":
            header = row
        elif row.get("type") == "delta":
            deltas.append(row)
    return header, deltas


def parse_usd(text: Any) -> float:
    """Pull a signed USD-millions number out of strings like '-USD 15,700M'."""
    if isinstance(text, (int, float)):
        return float(text)
    cleaned = re.sub(r"[^\d.\-+]", "", str(text).replace(",", ""))
    if cleaned in {"", "-", "+", "."}:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def short_tag(tag: str) -> str:
    return tag.split(":", 1)[-1]


def row_label(row: dict[str, Any]) -> str:
    """The line-item column, named from the tag and its axis (see reported_as)."""
    return line_item_label(str(row.get("tag", "?")), row.get("axis"))


def command_show(args: argparse.Namespace) -> int:
    """Print a readable, ranked view of a committed report (no args needed)."""
    path = Path(args.report) if args.report else latest_report()
    if path is None or not path.is_file():
        raise SystemExit(
            "no report found under reports/*.jsonl — run a diff + memo pass first"
        )
    header, deltas = read_report(path)
    if not deltas:
        raise SystemExit(f"{path.name} has no delta rows")

    ticker = header.get("ticker", path.stem.split("-")[0])
    quarter = header.get("quarter", "?")
    action = header.get("action", "?")
    pillars = ", ".join(header.get("pillars_affected", [])) or "none"
    form = filing_form(str(quarter))

    ranked = sorted(deltas, key=lambda d: abs(parse_usd(d.get("delta"))), reverse=True)

    print(f"earnings-pillar-diff - {ticker} {quarter} {form} line-item deltas")
    print(
        f"{len(deltas)} delta(s) vs {comparison_basis(form)}, ranked by absolute change. "
        f"action: {action}  |  pillars: {pillars}\n"
    )
    header_line = (
        f"{'line item':<46} {'prior':>14} {'current':>14} {'delta':>14} {'pct':>8}"
    )
    print(header_line)
    print("-" * len(header_line))
    for row in ranked:
        print(
            f"{row_label(row)[:46]:<46} "
            f"{str(row.get('prior', '')):>14} "
            f"{str(row.get('current', '')):>14} "
            f"{str(row.get('delta', '')):>14} "
            f"{str(row.get('percent_delta', '')):>8}"
        )

    notes = [row for row in ranked if is_lease_commitment(str(row.get("tag", "")), row.get("axis"))]
    for row in notes:
        print(
            f"\n{row_label(row)}: {row.get('tag')} on {row.get('axis')}, reported as a "
            "lease commitment, not a purchase obligation. "
            f"members used: prior {' + '.join(row.get('prior_members') or []) or 'none'}; "
            f"current {' + '.join(row.get('current_members') or []) or 'none'}."
        )
        first = row.get("as_first_reported")
        if isinstance(first, dict):
            print(
                f"corrected {row.get('corrected', '?')}: first reported as "
                f"{first.get('prior')} -> {first.get('current')} "
                f"({first.get('delta')}, {first.get('percent_delta')}), "
                f"{first.get('basis', 'a different basis')}."
            )

    top = ranked[0]
    print(
        f"\nbiggest move: {row_label(top)} "
        f"{top.get('prior')} -> {top.get('current')} "
        f"({top.get('delta')}, {top.get('percent_delta')}). "
        f"action on {ticker} {quarter}: {action}."
    )
    if header.get("revert_threshold"):
        print(f"revert threshold: {header['revert_threshold']}")
    for note in header.get("corrections") or []:
        print(f"correction: {note}")
    return 0


def command_validate(args: argparse.Namespace) -> int:
    repo_root = Path(args.root)
    commands = [
        [sys.executable, "scripts/voice_lint.py", "earnings_diff/", "corrections/"],
        [sys.executable, "scripts/validate_memo_schema.py"],
        [
            sys.executable,
            "scripts/check_pillar_references.py",
            "--pillar-repo",
            args.pillar_repo,
        ],
    ]
    for command in commands:
        completed = subprocess.run(command, cwd=repo_root)  # noqa: S603
        if completed.returncode:
            return completed.returncode
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="epd")
    parser.add_argument("--version", action="version", version="epd 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    fetch = sub.add_parser("fetch", help="cache an EDGAR filing document")
    fetch.add_argument("--ticker", required=True)
    fetch.add_argument("--quarter", required=True)
    fetch.add_argument("--filing-url", default=None)
    fetch.add_argument("--output-dir", default="data/filings")
    fetch.add_argument("--user-agent", default=None)
    fetch.set_defaults(func=command_fetch)

    extract = sub.add_parser(
        "extract", help="pull USD line items for one period out of a cached inline XBRL filing"
    )
    extract.add_argument("--filing", required=True, help="cached .htm filing (see fetch)")
    extract.add_argument("--period-end", required=True, help="balance date, YYYY-MM-DD")
    extract.add_argument(
        "--duration-months",
        type=int,
        default=12,
        help="length of duration facts to keep: 12 for a 10-K year, 3 for a quarter",
    )
    extract.add_argument("--tag", action="append", default=None, help="keep only this tag (repeatable)")
    extract.add_argument("--anchor", default="", help="EDGAR URL to record on each line item")
    extract.add_argument("--output", required=True)
    extract.set_defaults(func=command_extract)

    diff = sub.add_parser("diff", help="compute line-item deltas from JSON files")
    diff.add_argument("--ticker", required=True)
    diff.add_argument("--quarter", required=True)
    diff.add_argument("--prior-file", required=True)
    diff.add_argument("--current-file", required=True)
    diff.add_argument("--output", default=None)
    diff.add_argument("--anchor", default="")
    diff.set_defaults(func=command_diff)

    memo = sub.add_parser("memo", help="render a memo from a delta JSON file")
    memo.add_argument("--ticker", required=True)
    memo.add_argument("--quarter", required=True)
    memo.add_argument("--delta-file", required=True)
    memo.add_argument("--pillars", required=True)
    memo.add_argument("--action", required=True)
    memo.add_argument("--revert-threshold", required=True)
    memo.add_argument("--filing-url", required=True)
    memo.add_argument("--filing-date", required=True)
    memo.add_argument("--output", required=True)
    memo.set_defaults(func=command_memo)

    show = sub.add_parser("show", help="print a readable ranked view of a committed report")
    show.add_argument(
        "--report",
        default=None,
        help="path to a report jsonl (default: latest under reports/)",
    )
    show.set_defaults(func=command_show)

    validate = sub.add_parser("validate", help="run repository validation gates")
    validate.add_argument("--root", default=ROOT.as_posix())
    # defaults to the bundled fixture pillar repo so a bare `validate` is
    # read-only and self-contained: no network, no sibling repo required.
    validate.add_argument(
        "--pillar-repo", default=(ROOT / "tests" / "fixtures" / "pillar_repo").as_posix()
    )
    validate.set_defaults(func=command_validate)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "diff" and args.output is None:
        args.output = f"data/deltas/{args.ticker.upper()}-{args.quarter}.json"
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
