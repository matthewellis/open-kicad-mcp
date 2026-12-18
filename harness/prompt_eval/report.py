# SPDX-License-Identifier: Apache-2.0
"""The HTML page for one run: per brief, the exact prompt, pictures, checks and tool calls."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_STYLE = """
body{font:15px/1.5 -apple-system,system-ui,sans-serif;margin:0;background:#f6f6f4;color:#1d1d1b}
main{max-width:1200px;margin:0 auto;padding:24px}
h1{font-size:24px}h2{font-size:20px;margin-top:40px;border-top:1px solid #ddd;padding-top:24px}
h3{font-size:16px;margin:20px 0 8px}
table{border-collapse:collapse;background:#fff}td,th{padding:4px 10px;border:1px solid #e3e3e0;
text-align:left;vertical-align:top}th{background:#efefec}
.pass{color:#11703a;font-weight:600}.fail{color:#b3261e;font-weight:600}
pre{white-space:pre-wrap;background:#fff;border:1px solid #e3e3e0;padding:12px;font-size:13px;
max-height:420px;overflow:auto}
.pics{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:16px}
figure{margin:0;background:#fff;border:1px solid #e3e3e0;padding:8px}
figure img{width:100%;height:auto;background:#fff}figcaption{font-size:13px;color:#555}
details{margin:8px 0}summary{cursor:pointer;font-weight:600}
.calls{font:12px/1.6 ui-monospace,monospace;background:#fff;border:1px solid #e3e3e0;padding:8px}
.calls span{display:inline-block;margin:0 6px 2px 0;padding:0 4px;background:#eef}
"""


def _e(value: Any) -> str:
    return html.escape(str(value))


def _mark(ok: bool | None) -> str:
    if ok is None:
        return "<span>n/a</span>"
    return '<span class="pass">pass</span>' if ok else '<span class="fail">fail</span>'


def _table(rows: Sequence[tuple[str, Any]]) -> str:
    body = "".join(f"<tr><th>{_e(k)}</th><td>{v}</td></tr>" for k, v in rows)
    return f"<table>{body}</table>"


def review_html(case: Mapping[str, Any]) -> str:
    wrapped = case.get("review") or {}
    rated = wrapped.get("review")
    if not rated:
        stopped = wrapped.get("stopped")
        return (
            ""
            if not wrapped
            else f"<h3>Review</h3><p>No review ({_e(stopped or 'no answer')}).</p>"
        )
    parts = [f"<h3>Review: {_e(rated.get('overall'))}/10 ({_e(wrapped.get('model'))})</h3>"]
    parts.append(f"<p>{_e(rated.get('verdict', ''))}</p>")
    parts.append(_table([(k, f"{_e(v)}/5") for k, v in (rated.get("ratings") or {}).items()]))
    findings = rated.get("findings") or []
    if findings:
        rows = "".join(
            f"<tr><td>{_e(f.get('severity'))}</td><td>{_e(f.get('area'))}</td>"
            f"<td>{_e(f.get('finding'))}<br><small>{_e(f.get('evidence'))}</small></td></tr>"
            for f in findings
        )
        parts.append(
            "<h3>Findings</h3><table><tr><th>severity</th><th>area</th><th>finding</th></tr>"
            f"{rows}</table>"
        )
    improvements = rated.get("improvements") or []
    if improvements:
        rows = "".join(
            f"<tr><td>{_e(i.get('target'))}</td><td><b>{_e(i.get('change'))}</b><br>"
            f"{_e(i.get('why'))}<br><small>{_e(i.get('evidence'))}</small></td></tr>"
            for i in improvements
        )
        parts.append(
            "<h3>Proposed improvements</h3><table><tr><th>where</th><th>change</th></tr>"
            f"{rows}</table>"
        )
    return "\n".join(parts)


def comparison_html(case: Mapping[str, Any]) -> str:
    comparison = case.get("comparison")
    if not comparison:
        return ""
    brief = case["brief"]
    rated = ((case.get("review") or {}).get("review") or {}).get("similarity") or {}
    parts = [f"<h3>Compared with the original {_e(brief.get('reference'))} "
             f"({_e(brief.get('level'))} brief)</h3>"]  # fmt: skip
    if rated:
        parts.append(f"<p><b>Similarity {_e(rated.get('score'))}/10.</b> "
                     f"{_e(rated.get('reasons'))}</p>")  # fmt: skip
    rows = [
        ("parts", f"{comparison.get('parts', {}).get('original')} original, "
                  f"{comparison.get('parts', {}).get('built')} built"),
        ("value overlap", _e(comparison.get("value_overlap"))),
        ("footprint overlap", _e(comparison.get("footprint_overlap"))),
        ("nets", _e(comparison.get("nets"))),
        ("copper layers", _e(comparison.get("copper_layers"))),
        ("outline (mm)", _e(comparison.get("outline_mm"))),
        ("missing values", _e(", ".join(comparison.get("missing_values") or []))),
        ("extra values", _e(", ".join(comparison.get("extra_values") or []))),
    ]  # fmt: skip
    if "netlist" in comparison:
        rows.append(("netlist", _e(comparison["netlist"])))
    parts.append(_table(rows))
    pictures = case.get("original_pictures") or {}
    if pictures:
        parts.append('<h3>The original</h3><div class="pics">')
        for name, path in pictures.items():
            parts.append(
                f'<figure><a href="{_e(path)}"><img src="{_e(path)}" alt="{_e(name)}"></a>'
                f"<figcaption>original: {_e(name)}</figcaption></figure>"
            )
        parts.append("</div>")
    return "\n".join(parts)


def history_html(brief_id: str, history: Sequence[Mapping[str, Any]]) -> str:
    rows = [h for h in history if h.get("brief") == brief_id][-10:]
    if len(rows) < 2:
        return ""
    body = "".join(
        f"<tr><td>{_e(h.get('run'))}</td><td>{_e(h.get('commit'))}</td>"
        f"<td>{_e(h.get('model'))}</td>"
        f"<td>{_e(h.get('checks_passed'))}/{_e(h.get('checks_total'))}</td>"
        f"<td>{_e(h.get('overall'))}</td><td>{_e(h.get('similarity', '-'))}</td>"
        f"<td>{_e(h.get('tool_calls'))}</td>"
        f"<td>{_e(h.get('tool_errors'))}</td><td>{_e(h.get('duration_s'))}</td></tr>"
        for h in rows
    )
    return (
        "<h3>Earlier runs of this brief</h3><table><tr><th>run</th><th>commit</th><th>model</th>"
        "<th>checks</th><th>rating</th><th>similarity</th><th>calls</th><th>errors</th>"
        "<th>time (s)</th></tr>"
        f"{body}</table>"
    )


def case_html(
    case: Mapping[str, Any], base: Path, history: Sequence[Mapping[str, Any]] = ()
) -> str:
    brief, session, scores = case["brief"], case.get("session") or {}, case.get("score") or {}
    checks = scores.get("checks") or {}
    passed = sum(1 for ok in checks.values() if ok)
    parts = [f'<h2 id="{_e(brief["id"])}">{_e(brief["id"])}: {_e(brief.get("title", ""))}</h2>']
    parts.append(
        f"<p>{passed} of {len(checks)} checks pass. Folder: <code>{_e(case['folder'])}</code></p>"
    )
    parts.append("<h3>Prompt</h3>")
    parts.append(f"<pre>{_e(brief['prompt'])}</pre>")
    parts.append("<details><summary>System instructions given with it</summary>")
    parts.append(f"<pre>{_e(case.get('instructions', ''))}</pre></details>")
    parts.append(review_html(case))
    parts.append(comparison_html(case))
    parts.append(history_html(brief["id"], history))
    parts.append("<h3>Checks</h3>")
    parts.append(_table([(name, _mark(ok)) for name, ok in checks.items()]))
    pictures = case.get("pictures") or {}
    if pictures:
        parts.append('<h3>Pictures</h3><div class="pics">')
        for name, path in pictures.items():
            parts.append(
                f'<figure><a href="{_e(path)}"><img src="{_e(path)}" alt="{_e(name)}"></a>'
                f"<figcaption>{_e(name)}</figcaption></figure>"
            )
        parts.append("</div>")
    parts.append("<h3>Session</h3>")
    tokens = session.get("tokens") or {}
    parts.append(
        _table(
            [
                ("model", _e(session.get("model"))),
                ("stopped by harness", _e(session.get("stopped") or "no")),
                ("result", _e(session.get("result_subtype"))),
                ("turns", _e(session.get("turns"))),
                ("time", f"{_e(session.get('duration_s'))} s"),
                ("cost (API price)", _e(session.get("cost_usd"))),
                ("tokens", _e(", ".join(f"{k}: {v}" for k, v in tokens.items()))),
                ("tool calls", _e(session.get("tool_calls"))),
                ("tools used", _e(session.get("distinct_tools"))),
                ("tool errors", _e(session.get("tool_errors"))),
            ]
        )
    )
    trace_file = Path(case["folder"]) / "trace.md"
    if trace_file.exists():
        name = f"{brief['id']}/trace.md"
        parts.append(
            f"<details><summary>Agent trace: what it said and did, step by step "
            f'(<a href="{_e(name)}">trace.md</a>)</summary>'
            f"<pre>{_e(trace_file.read_text('utf-8'))}</pre></details>"
        )
    parts.append("<h3>Claude's summary</h3>")
    parts.append(f"<pre>{_e(session.get('final_message') or '(none)')}</pre>")
    order = case.get("calls_in_order") or []
    if order:
        calls = "".join(f"<span>{_e(name.split('__')[-1])}</span>" for name in order)
        parts.append(f"<details><summary>All {len(order)} tool calls in order</summary>")
        parts.append(f'<div class="calls">{calls}</div></details>')
    by_tool = session.get("calls_by_tool") or {}
    errors = session.get("errors_by_tool") or {}
    if by_tool:
        rows = [(name.split("__")[-1], f"{n} calls, {errors.get(name, 0)} errors")
                for name, n in by_tool.items()]  # fmt: skip
        parts.append("<details><summary>Calls per tool</summary>" + _table(rows) + "</details>")
    measured = {k: v for k, v in scores.items() if k not in ("checks",)}
    parts.append("<details><summary>Measurements</summary>")
    parts.append(f"<pre>{_e(json.dumps(measured, indent=2))}</pre></details>")
    return "\n".join(parts)


def write(
    run: Path, cases: Sequence[Mapping[str, Any]], history: Sequence[Mapping[str, Any]] = ()
) -> Path:
    rows = []
    for case in cases:
        checks = (case.get("score") or {}).get("checks") or {}
        session = case.get("session") or {}
        rows.append(
            "<tr>"
            f'<td><a href="#{_e(case["brief"]["id"])}">{_e(case["brief"]["id"])}</a></td>'
            f"<td>{_mark((case.get('score') or {}).get('complete'))}</td>"
            f"<td>{sum(1 for ok in checks.values() if ok)}/{len(checks)}</td>"
            f"<td>{_e(((case.get('review') or {}).get('review') or {}).get('overall', '-'))}</td>"
            f"<td>{_e(session.get('tool_calls'))}</td>"
            f"<td>{_e(session.get('tool_errors'))}</td>"
            f"<td>{_e(session.get('duration_s'))} s</td>"
            "</tr>"
        )
    head = (
        "<tr><th>brief</th><th>complete</th><th>checks</th><th>rating /10</th><th>tool calls</th>"
        "<th>tool errors</th><th>time</th></tr>"
    )
    page = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        f"<title>Prompt evaluation {_e(run.name)}</title><style>{_STYLE}</style></head>"
        f"<body><main><h1>Prompt evaluation {_e(run.name)}</h1>"
        '<p><a href="feedback.md">All proposed improvements</a></p>'
        f"<table>{head}{''.join(rows)}</table>"
        + "".join(case_html(case, run, history) for case in cases)
        + "</main></body></html>"
    )
    path = run / "report.html"
    path.write_text(page, "utf-8")
    return path
