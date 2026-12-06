"""Code-quality numbers for this checkout, as JSON (or a Markdown table with --md).

    python scripts/quality.py [--md] [--against BASE.json]

Tests passed and failed, suite time, line coverage, ruff and mypy findings,
lines of code in src/, and how many functions exceed a cyclomatic complexity
of 10 (ruff's C901). With --against, the Markdown table shows the change from
an earlier run of this script.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _run(*cmd: str, ok: tuple[int, ...] = (0, 1)) -> subprocess.CompletedProcess[str]:
    """Run *cmd*; an exit code outside *ok* means the tool itself failed.

    The linters exit 1 for findings, which is a result; anything else (a bad
    config, a crash) would read as zero findings, so it stops the script.
    """
    result = subprocess.run(  # noqa: S603 - fixed commands, no shell
        cmd,
        cwd=ROOT,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=900,
    )
    if result.returncode not in ok:
        sys.exit(f"{' '.join(cmd[:4])} failed ({result.returncode}):\n{result.stderr}")
    return result


def measure() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        cov_json = Path(tmp) / "cov.json"
        start = time.monotonic()
        tests = _run(
            "uv", "run", "pytest", "-q", "-p", "no:cacheprovider",
            f"--cov-report=json:{cov_json}", "--cov-report=", "--cov-fail-under=0",
        )  # fmt: skip
        suite_s = time.monotonic() - start
        coverage = json.loads(cov_json.read_text())["totals"]["percent_covered"]
    summary = tests.stdout.strip().splitlines()[-1] if tests.stdout else ""
    counts = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|error)", summary)}

    ruff = _run("uv", "run", "ruff", "check", "--output-format=json", "src", "tests")
    complexity = _run(
        "uv", "run", "ruff", "check", "--select=C901", "--output-format=json",
        "--config=lint.mccabe.max-complexity=10", "src",
    )  # fmt: skip
    mypy = _run("uv", "run", "mypy", "src")
    mypy_errors = re.search(r"Found (\d+) error", mypy.stdout)
    if mypy.returncode == 1 and mypy_errors is None:
        sys.exit(f"mypy failed without a summary:\n{mypy.stdout}{mypy.stderr}")
    loc = sum(
        1
        for path in (ROOT / "src").rglob("*.py")
        for line in path.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    )
    return {
        "kind": "quality",
        "git_sha": _run("git", "rev-parse", "--short", "HEAD", ok=(0,)).stdout.strip(),
        "tests_passed": counts.get("passed", 0),
        "tests_failed": counts.get("failed", 0) + counts.get("error", 0),
        "suite_s": round(suite_s, 1),
        "coverage_pct": round(coverage, 1),
        "ruff_findings": len(json.loads(ruff.stdout or "[]")),
        "mypy_errors": int(mypy_errors.group(1)) if mypy_errors else 0,
        "src_loc": loc,
        "complex_functions": len(json.loads(complexity.stdout or "[]")),
    }


def markdown(new: dict[str, Any], base: dict[str, Any] | None) -> str:
    rows = ["| metric | " + ("base | " if base else "") + "now |", "|---|---|"]
    if base:
        rows[1] += "---|"
    for key, value in new.items():
        if key in ("kind", "git_sha"):
            continue
        if base is None:
            rows.append(f"| {key} | {value} |")
            continue
        old = base.get(key)
        diff = ""
        if isinstance(old, int | float) and old != value:
            diff = f" ({value - old:+g})"
        rows.append(f"| {key} | {old} | {value}{diff} |")
    return "\n".join(rows)


def main() -> None:
    args = sys.argv[1:]
    base = None
    if "--against" in args:
        base = json.loads(Path(args[args.index("--against") + 1]).read_text())
    result = measure()
    if "--md" in args:
        print(markdown(result, base))
    else:
        print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
