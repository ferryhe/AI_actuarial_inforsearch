#!/usr/bin/env python3
"""Run the repository's unified, non-mutating Python quality gate."""

from __future__ import annotations

import argparse
import codecs
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Sequence

SOURCE_PATHS = ("ai_actuarial", "scripts", "tests", "config")
RUFF_PATHS = (*SOURCE_PATHS, "doc_to_md", ".agents/skills/local-actuarial-flow/scripts")


def _normalize_path(raw_path: str, root: Path) -> str:
    normalized_raw = raw_path.strip().replace("\\", "/")
    path = Path(normalized_raw)
    if not path.is_absolute():
        path = root / path
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return normalized_raw


def parse_pylint_output(output: str, root: Path) -> list[str]:
    messages = json.loads(output or "[]")
    return sorted(
        {
            " | ".join(
                (
                    _normalize_path(str(message["path"]), root),
                    str(message["message-id"]),
                    str(message.get("obj") or message.get("module") or "<module>"),
                    str(message["message"]),
                )
            )
            for message in messages
        }
    )


def compare_violations(
    current: Sequence[str], baseline: Sequence[str]
) -> tuple[list[str], list[str]]:
    current_set = set(current)
    baseline_set = set(baseline)
    return sorted(current_set - baseline_set), sorted(baseline_set - current_set)


def update_baseline(baseline_path: Path, current: dict[str, Sequence[str]]) -> None:
    """Remove resolved Pylint violations without accepting new ones."""
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    tools = data.get("tools", {})
    for tool, violations in current.items():
        if tool not in tools:
            raise ValueError(f"Unknown quality baseline tool: {tool}")
        new, _stale = compare_violations(violations, tools[tool])
        if new:
            raise ValueError(f"Quality baseline update would grow {tool}: {', '.join(new)}")
    for tool, violations in current.items():
        tools[tool] = sorted(set(violations))
    baseline_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _run(
    command: Sequence[str], root: Path, *, echo_output: bool = True
) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(command)}", flush=True)
    with subprocess.Popen(
        command,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        assert process.stdout is not None
        decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
        )
        output = []
        while chunk := process.stdout.read1(4096):
            text = decoder.decode(chunk)
            output.append(text)
            if echo_output:
                sys.stdout.write(text)
                sys.stdout.flush()
        text = decoder.decode(b"", final=True)
        output.append(text)
        if echo_output:
            sys.stdout.write(text)
            sys.stdout.flush()
        return subprocess.CompletedProcess(command, process.wait(), "".join(output))


def _ruff(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    result = _run([sys.executable, "-m", "ruff", *args, *RUFF_PATHS], root)
    if result.returncode not in {0, 1}:
        raise RuntimeError(f"ruff {args[0]} failed with exit code {result.returncode}")
    return result


def _pylint_scan(root: Path) -> tuple[list[str], str]:
    result = _run(
        [
            sys.executable,
            "-m",
            "pylint",
            "--errors-only",
            "--disable=import-error",
            "--output-format=json",
            *SOURCE_PATHS,
        ],
        root,
        echo_output=False,
    )
    try:
        violations = parse_pylint_output(result.stdout, root)
    except json.JSONDecodeError as exc:
        raise RuntimeError("pylint did not produce valid JSON") from exc
    return violations, result.stdout


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", default="reports/quality-gate")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--static-only", action="store_true", help="run the static checks only")
    mode.add_argument(
        "--update-baseline",
        action="store_true",
        help="remove resolved Pylint violations; additions are always rejected",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    report_dir = root / args.report_dir
    report_dir.mkdir(parents=True, exist_ok=True)

    pytest_result = None if args.static_only else _run([sys.executable, "-m", "pytest", "-q"], root)
    try:
        lint = _ruff(root, "check")
        formatting = _ruff(root, "format", "--check")
        pylint_violations, pylint_output = _pylint_scan(root)
    except RuntimeError as exc:
        print(f"quality gate error: {exc}", file=sys.stderr)
        return 2

    baseline_path = root / "quality-gate-baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))["tools"]
    current = {"pylint": pylint_violations}
    comparisons = {
        tool: compare_violations(violations, baseline[tool]) for tool, violations in current.items()
    }

    direct_failures = []
    if pytest_result is not None and pytest_result.returncode:
        direct_failures.append("pytest")
    if lint.returncode:
        direct_failures.append("ruff check")
    if formatting.returncode:
        direct_failures.append("ruff format")
    if args.update_baseline and not direct_failures:
        try:
            update_baseline(baseline_path, current)
        except ValueError as exc:
            print(f"quality gate error: {exc}", file=sys.stderr)
            return 2
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))["tools"]
        comparisons = {
            tool: compare_violations(violations, baseline[tool])
            for tool, violations in current.items()
        }

    ok = not direct_failures and all(not new and not stale for new, stale in comparisons.values())
    payload = {
        "ok": ok,
        "direct_failures": direct_failures,
        "tools": {
            tool: {"violations": current[tool], "new": new, "stale": stale}
            for tool, (new, stale) in comparisons.items()
        },
    }
    (report_dir / "quality-gate.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (report_dir / "quality-gate.txt").write_text(
        "\n".join(
            [
                f"quality gate: {'PASS' if ok else 'FAIL'}",
                f"direct failures: {', '.join(direct_failures) or 'none'}",
                *[
                    f"{tool}: {len(current[tool])} baseline violations, "
                    f"{len(new)} new, {len(stale)} stale"
                    for tool, (new, stale) in comparisons.items()
                ],
                "",
                "Ruff check output:",
                lint.stdout,
                "Ruff format output:",
                formatting.stdout,
                "Pylint output:",
                pylint_output,
                *(["Pytest output:", pytest_result.stdout] if pytest_result is not None else []),
            ]
        ),
        encoding="utf-8",
    )
    print(f"quality gate: {'PASS' if ok else 'FAIL'}")
    for tool, (new, stale) in comparisons.items():
        for path in new:
            print(f"  new {tool} violation: {path}")
        for path in stale:
            print(f"  stale {tool} baseline: {path}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
