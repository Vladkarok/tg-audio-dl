"""Summarise the bot's ``request {json}`` log lines (see src/telemetry.py).

    ssh HOST 'docker logs --since 168h youtube-download-bot-bot-1 2>&1' \\
        | python scripts/request_stats.py

What real use looked like: how many requests, how many failed and why, the
cache hit rate, and the medians of each phase for new and cached tracks.
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter
from typing import Any

_MARKER = " request {"


def parse(lines: list[str]) -> list[dict[str, Any]]:
    events = []
    for line in lines:
        at = line.find(_MARKER)
        if at == -1:
            continue
        try:
            events.append(json.loads(line[at + len(" request ") :]))
        except json.JSONDecodeError:
            continue
    return events


def _median(values: list[float]) -> str:
    return f"{statistics.median(values):.2f}" if values else "–"


def render(events: list[dict[str, Any]]) -> str:
    if not events:
        return "No request events."
    out = [f"{len(events)} requests"]
    out.append(
        "outcomes: "
        + ", ".join(
            f"{k} {v}" for k, v in Counter(e["outcome"] for e in events).items()
        )
    )
    caches = Counter(e.get("cache", "?") for e in events)
    out.append("cache: " + ", ".join(f"{k} {v}" for k, v in caches.items()))
    routes = Counter(e["player_js"] for e in events if "player_js" in e)
    if routes:
        fallbacks = sum(1 for e in events if e.get("player_js_fallback"))
        out.append(
            "YouTube player JS: "
            + ", ".join(f"{k} {v}" for k, v in routes.items())
            + f"; fell back {fallbacks}"
        )
    formats = Counter(
        f"{e['format']}@{round(e['abr'])}k"
        for e in events
        if e.get("format") and isinstance(e.get("abr"), int | float)
    )
    if formats:
        out.append("formats: " + ", ".join(f"{k} {v}" for k, v in formats.items()))
    reasons = Counter(e["retry_reason"][:80] for e in events if e.get("retry_reason"))
    for reason, count in reasons.most_common(5):
        out.append(f"retried {count}x: {reason}")
    for cache in ("miss", "hit"):
        group = [e for e in events if e.get("cache") == cache and e["outcome"] == "ok"]
        if not group:
            continue
        phases = sorted({p for e in group for p in e.get("phases", {})})
        out.append(f"\n{cache} ({len(group)} ok), median seconds:")
        out.append(f"  total {_median([e['total_s'] for e in group])}")
        for phase in phases:
            values = [e["phases"][phase] for e in group if phase in e["phases"]]
            out.append(f"  {phase} {_median(values)}")
        rss = [e["peak_rss_mb"] for e in group if "peak_rss_mb" in e]
        out.append(f"  peak RSS {max(rss):.0f} MB" if rss else "")
    return "\n".join(line for line in out if line)


def main() -> None:
    print(render(parse(sys.stdin.read().splitlines())))


if __name__ == "__main__":
    main()
