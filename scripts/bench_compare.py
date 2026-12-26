"""Compare two benchmark results, or summarise one, as a Markdown table.

    python scripts/bench_compare.py BASE.json [NEW.json]

Medians per track and request kind (``fresh`` = download + upload, ``resend``
= by file_id), with the spread (max - min) beside each so noise is visible.
A delta counts as a change only when it is larger than both sides' spread;
otherwise it is marked ``~`` (within noise).
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# (column, where it is in a run, unit). Lower is better for all of them.
_METRICS: list[tuple[str, str, str]] = [
    ("total", "total_s", "s"),
    ("extract", "phases.extract", "s"),
    ("fetch", "phases.fetch", "s"),
    ("postproc", "phases.postprocess", "s"),
    ("upload", "phases.upload", "s"),
    ("send by id", "phases.send_file_id", "s"),
    ("cpu py", "cpu_self_s", "s"),
    ("cpu ffmpeg+deno", "cpu_children_s", "s"),
    ("peak RSS", "peak_rss_mb", "MB"),
]


def _get(run: dict[str, Any], path: str) -> float | None:
    value: Any = run
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return float(value) if isinstance(value, int | float) else None


def _groups(doc: dict[str, Any]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in doc["runs"]:
        # Results from before the URL was left out of the rows may have only it.
        name = run.get("video_id") or run["url"]
        groups[(name, run["kind"])].append(run)
    return groups


def _stats(runs: list[dict[str, Any]], path: str) -> tuple[float, float] | None:
    values = [
        v for r in runs if r.get("outcome") == "ok" and (v := _get(r, path)) is not None
    ]
    if not values:
        return None
    return statistics.median(values), max(values) - min(values)


def _fmt(stat: tuple[float, float] | None, unit: str) -> str:
    if stat is None:
        return "–"
    median, spread = stat
    return f"{median:.2f}{unit} ±{spread / 2:.2f}"


def _delta(base: tuple[float, float] | None, new: tuple[float, float] | None) -> str:
    if base is None or new is None or base[0] == 0:
        return ""
    change = new[0] - base[0]
    pct = change / base[0] * 100
    noise = max(base[1], new[1])
    mark = "~" if abs(change) <= noise else ("🟢" if change < 0 else "🔴")
    return f" ({pct:+.0f}% {mark})"


def _outcomes(runs: list[dict[str, Any]]) -> str:
    ok = sum(1 for r in runs if r.get("outcome") == "ok")
    bad = [r.get("outcome", "?") for r in runs if r.get("outcome") != "ok"]
    return f"{ok}/{len(runs)}" + (f" ({', '.join(sorted(set(bad)))})" if bad else "")


def _size(runs: list[dict[str, Any]]) -> str:
    sizes = [r["downloaded_bytes"] for r in runs if r.get("downloaded_bytes")]
    audio = [r["audio_s"] for r in runs if r.get("audio_s")]
    parts = []
    if sizes:
        parts.append(f"{statistics.median(sizes) / 1e6:.1f} MB")
    if audio:
        parts.append(f"{statistics.median(audio) / 60:.0f} min")
    return ", ".join(parts)


def render(base: dict[str, Any], new: dict[str, Any] | None) -> str:
    lines = []
    for label, doc in (("base", base), ("new", new)):
        if doc is None:
            continue
        lines.append(
            f"- **{label}**: `{doc.get('label')}` @ `{doc.get('git_sha')}`, "
            f"yt-dlp {doc.get('ytdlp')}, {doc.get('started')}, "
            f"proxy={'on' if doc.get('proxy') else 'off'}"
        )
    lines.append("")
    base_groups = _groups(base)
    new_groups = _groups(new) if new is not None else {}
    keys = list(dict.fromkeys([*base_groups, *new_groups]))
    for name, kind in keys:
        b_runs = base_groups.get((name, kind), [])
        n_runs = new_groups.get((name, kind), [])
        size = _size(b_runs or n_runs)
        lines.append(f"**{name}** · {kind}" + (f" · {size}" if size else ""))
        lines.append("")
        header = "| metric | base |" + (" new |" if new is not None else "")
        lines.append(header)
        lines.append("|---|---|" + ("---|" if new is not None else ""))
        ok_row = f"| ok | {_outcomes(b_runs)} |"
        if new is not None:
            ok_row += f" {_outcomes(n_runs)} |"
        lines.append(ok_row)
        for column, path, unit in _METRICS:
            b = _stats(b_runs, path)
            n = _stats(n_runs, path) if new is not None else None
            if b is None and n is None:
                continue
            row = f"| {column} | {_fmt(b, unit)} |"
            if new is not None:
                row += f" {_fmt(n, unit)}{_delta(b, n)} |"
            lines.append(row)
        if kind == "fresh":
            speed_b = _speed(b_runs)
            speed_n = _speed(n_runs) if new is not None else None
            if speed_b or speed_n:
                row = f"| fetch speed | {speed_b or '–'} |"
                if new is not None:
                    row += f" {speed_n or '–'} |"
                lines.append(row)
        lines.append("")
    return "\n".join(lines)


def _speed(runs: list[dict[str, Any]]) -> str | None:
    speeds = [
        r["fetched_bytes"] / r["phases"]["fetch"] / 1e6
        for r in runs
        if r.get("outcome") == "ok"
        and r.get("fetched_bytes")
        and r.get("phases", {}).get("fetch")
    ]
    return f"{statistics.median(speeds):.1f} MB/s" if speeds else None


def main() -> None:
    if not 2 <= len(sys.argv) <= 3:
        sys.exit(__doc__)
    base = json.loads(Path(sys.argv[1]).read_text())
    new = json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv) == 3 else None
    print(render(base, new))


if __name__ == "__main__":
    main()
