from collections import Counter

import pytest

from scripts.pytest_shard import SHARDS, _digest, assign_shards, check_collection


def test_partition_uses_history_and_assigns_new_files_deterministically():
    counts = Counter({"slow.py": 1, "medium.py": 10, "fast.py": 1, "new.py": 2})
    durations = {"slow.py": 50, "medium.py": 20, "fast.py": 10, "removed.py": 100}
    expected = {"slow.py": 1, "medium.py": 2, "fast.py": 3, "new.py": 3}
    assert assign_shards(counts, durations) == expected
    assert assign_shards(Counter(dict(reversed(list(counts.items())))), durations) == expected
    assert set(expected.values()) == set(SHARDS)


def test_collection_gate_rejects_missing_or_repeated_tests():
    nodeids = ["slow.py::test_a", "medium.py::test_b", "fast.py::test_c"]
    manifests = [{"collection": _digest(nodeids), "selected": [nodeid]} for nodeid in nodeids]
    assert check_collection(manifests) == 3
    with pytest.raises(ValueError, match="exactly once"):
        check_collection(manifests[:2])
    with pytest.raises(ValueError, match="exactly once"):
        check_collection([*manifests, manifests[0]])
