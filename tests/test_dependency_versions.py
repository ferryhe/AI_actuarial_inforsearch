import tomllib
from pathlib import Path

from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]


def test_mistralai_is_pinned_to_supported_version() -> None:
    requirements = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    pins = [line for line in requirements if line.startswith("mistralai==")]

    assert len(pins) == 1
    version = pins[0].split("==", 1)[1]
    assert Version(version) >= Version("1.12.4")
    assert "mistralai==1.0.0" not in requirements


def test_python_and_office_runtime_contract() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["requires-python"] == ">=3.13"
    assert (ROOT / ".python-version").read_text().strip() == "3.14"
    assert (ROOT / "Dockerfile").read_text().startswith("FROM python:3.14-slim\n")
    assert [dep for dep in project["dependencies"] if dep.lower().startswith("markitdown")] == [
        "markitdown[pdf,docx,xlsx]>=0.1.3"
    ]
