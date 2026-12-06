# The measure-change-measure loop

How a change to this bot is judged: by numbers from the machine it runs on,
before and after, not by whether it looks faster.

Production is the test bed. The bot has one real user, its owner, so the bench
runs next to the live bot, sends real tracks to the owner's chat, and deletes
them afterwards.

## What is measured

| Goal | Metric | Where it comes from |
|---|---|---|
| Download speed | `extract`, `fetch`, `postprocess` seconds; fetch MB/s | `_PhaseClock` in `downloader/client.py` |
| Upload speed | `upload` (new track), `send_file_id` (cached track) | `send_track` in `bot/delivery.py` |
| Reliability | `outcome` per request: `ok`, `download_error:<kind>`, `send_failed`, `too_large`, `exception:<type>`; `retries` | handlers and downloader |
| Machine resources | `cpu_self_s` (Python), `cpu_children_s` (ffmpeg, deno), `peak_rss_mb` | `src/telemetry.py` |
| Code quality | tests, suite time, coverage, ruff, mypy, LOC, functions over complexity 10 | `scripts/quality.py` |

Every request the live bot serves logs the same event as one
`request {json}` line, so real use is measured too.

## The tools

```bash
# Benchmark this checkout on the production host (3 runs of each corpus URL).
scripts/bench_prod.sh --label my-change
# Dependencies changed (uv.lock, pyproject.toml, Dockerfile)? Ship an image:
scripts/bench_prod.sh --build --label my-change

# Compare two results; one argument summarises a single result.
python scripts/bench_compare.py bench/results/BASE.json bench/results/NEW.json

# Code quality, with the change from a saved earlier run.
python scripts/quality.py > /tmp/quality-base.json   # on master, once this tooling is merged
python scripts/quality.py --md --against /tmp/quality-base.json

# What real use looked like over the last week.
ssh kc-vprojects 'docker logs --since 168h youtube-download-bot-bot-1 2>&1' \
  | python scripts/request_stats.py
```

The corpus is `bench/corpus.local.txt` (gitignored: the tracks actually used),
else `bench/corpus.txt`. Results land in `bench/results/` (gitignored).

## One iteration

1. **Baseline.** Bench `master` with the current corpus. Reuse a baseline only
   if it was taken the same day with the same yt-dlp version: YouTube and the
   network move under you.
2. **Hypothesis.** One change, with the number it should move and why.
3. **Change** on a branch, with tests. `pytest`, ruff, mypy green.
4. **Measure.** Bench the branch. Compare. A delta smaller than the spread
   (`~` in the table) is noise: rerun with more `--runs` or call it no result.
5. **PR** using the template: what changed, why, how, and the before/after
   tables, including what got worse.
6. **Release** is the owner's call: merging does not deploy, a `v*` tag does.
   After the deploy, `request_stats.py` over the following days shows whether
   real use agrees with the bench.

## Caveats

- Bench numbers are from the production host's network, which is the point,
  and they vary by time of day. Compare runs taken close together.
- `cpu_*` and `peak_rss_mb` are process-wide. In the bench nothing else runs in
  the process; in the live bot, overlapping requests share them.
  `peak_rss_mb` is a high-water mark for the process, not per request.
- The bench shares the bot's Telegram token and local Bot API server. It sends
  nothing but uploads, so it does not compete with the bot's polling.
