"""Tests for the next-tag computation in scripts/release.sh."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release.sh"
TODAY = "2026.12.4"
USAGE_ERROR = 2


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env=_env(),
    )


def _env() -> dict[str, str]:
    # Ignore the developer's git config (e.g. tag.gpgsign) so tags are plain.
    return {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "RELEASE_DATE": TODAY,
    }


def _next_tag(tmp_path: Path, tags: list[str]) -> str:
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(clone))
    _git(clone, "commit", "--allow-empty", "-m", "init")
    for tag in tags:
        _git(clone, "tag", tag)
    _git(clone, "push", "origin", "HEAD:main", "--tags")
    # Drop local tags so the script must fetch them from origin.
    for tag in tags:
        _git(clone, "tag", "-d", tag)
    result = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"],
        cwd=clone,
        check=True,
        capture_output=True,
        text=True,
        env=_env(),
    )
    return result.stdout.strip()


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ([], f"v{TODAY}"),
        (["v0.1.9", "v2026.12.3", "v2026.12.40.2"], f"v{TODAY}"),
        ([f"v{TODAY}"], f"v{TODAY}.1"),
        ([f"v{TODAY}", f"v{TODAY}.1", f"v{TODAY}.2"], f"v{TODAY}.3"),
        (
            [f"v{TODAY}", *(f"v{TODAY}.{n}" for n in range(1, 11))],
            f"v{TODAY}.11",
        ),
    ],
)
def test_dry_run_prints_next_tag(
    tmp_path: Path, tags: list[str], expected: str
) -> None:
    """The day's first tag has no N; later ones count up from .1."""
    assert _next_tag(tmp_path, tags) == expected


def test_rejects_unknown_argument(tmp_path: Path) -> None:
    """Anything but --dry-run is refused before touching git."""
    result = subprocess.run(
        ["bash", str(SCRIPT), "--publish"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        env=_env(),
    )
    assert result.returncode == USAGE_ERROR
