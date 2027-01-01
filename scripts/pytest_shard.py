"""Partition CI pytest runs by file and verify that the three jobs cover the whole suite."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

SHARDS = (1, 2, 3)


def assign_shards(counts: Counter[str], durations: dict[str, float]) -> dict[str, int]:
    # shortcut: historical times can age, refresh them when one job finishes much later.
    weights = {path: max(durations.get(path, count * 0.4), 0.1) for path, count in counts.items()}
    totals = dict.fromkeys(SHARDS, 0.0)
    assigned = {}
    for path in sorted(weights, key=lambda path: (-weights[path], path)):
        shard = min(SHARDS, key=totals.__getitem__)
        assigned[path] = shard
        totals[shard] += weights[path]
    return assigned


def _digest(nodeids: list[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(nodeids)).encode("utf-8")).hexdigest()


def pytest_addoption(parser):
    parser.addoption("--ci-shard", type=int, choices=SHARDS)


def pytest_collection_finish(session):
    shard = session.config.getoption("--ci-shard")
    if shard is None:
        return
    root = session.config.rootpath
    durations = json.loads((root / ".github/pytest-durations.json").read_text(encoding="utf-8"))
    paths = [item.path.relative_to(root).as_posix() for item in session.items]
    assigned = assign_shards(Counter(paths), durations)
    selected, deselected = [], []
    for path, item in zip(paths, session.items, strict=True):
        (selected if assigned[path] == shard else deselected).append(item)
    report = root / "reports/quality-pytest/collection.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {
                "collection": _digest([item.nodeid for item in session.items]),
                "selected": [item.nodeid for item in selected],
            }
        ),
        encoding="utf-8",
    )
    session.config.hook.pytest_deselected(items=deselected)
    session.items[:] = selected


def check_collection(manifests: list[dict[str, str | list[str]]]) -> int:
    selected = [nodeid for manifest in manifests for nodeid in manifest["selected"]]
    collection = _digest(selected)
    if len(selected) != len(set(selected)) or any(
        manifest["collection"] != collection for manifest in manifests
    ):
        raise ValueError("CI pytest shards must cover the full collection exactly once")
    return len(selected)


if __name__ == "__main__":
    artifacts = Path(sys.argv[1])
    prefix = f"{sys.argv[2]}-" if len(sys.argv) > 2 else ""
    manifests = [
        json.loads(
            (artifacts / f"quality-part-pytest-{prefix}{shard}/collection.json").read_text(
                encoding="utf-8"
            )
        )
        for shard in SHARDS
    ]
    print(f"Verified {check_collection(manifests)} tests across {len(SHARDS)} shards")
