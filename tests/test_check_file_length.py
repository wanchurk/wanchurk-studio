"""Boundary and real git-backed tests for scripts/check_file_length.py."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_file_length.py"
_SPEC = importlib.util.spec_from_file_location("check_file_length", SCRIPT)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
evaluate_entry = _MOD.evaluate_entry

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git binary not installed")


def _lines(prefix: str, count: int) -> str:
    return "\n".join(f"{prefix}_{i}" for i in range(count)) + "\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _run_hook(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT)], cwd=repo, capture_output=True, text=True, check=False)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / "large.py").write_text(_lines("x = 1 #", 805), encoding="utf-8")
    (repo / "large.html").write_text(_lines("<p>row</p> <!--", 805), encoding="utf-8")
    (repo / "small.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


def test_evaluate_entry_boundaries() -> None:
    assert evaluate_entry("apps/foo.py", 601, 0, None) is not None
    assert evaluate_entry("apps/foo.py", 600, 0, None) is None
    assert evaluate_entry("templates/foo.html", 501, 0, None) is not None
    assert evaluate_entry("templates/foo.html", 500, 0, None) is None
    assert evaluate_entry("apps/exact800.py", 30, 0, 800) is None
    assert evaluate_entry("apps/over800.py", 21, 0, 801) is not None
    assert evaluate_entry("apps/big.py", 30, 5, 805) is not None
    assert evaluate_entry("apps/big.py", 5, 30, 805) is None
    assert evaluate_entry("templates/big.html", 20, 0, 805) is None
    assert evaluate_entry("apps/small.py", 50, 0, 100) is None
    assert evaluate_entry("README.md", 900, 0, None) is None


@requires_git
def test_warns_on_oversized_new_and_grown_large_files(git_repo: Path) -> None:
    (git_repo / "big_new.py").write_text(_lines("v = 0 #", 601), encoding="utf-8")
    (git_repo / "big_new.html").write_text(_lines("<div>x</div> <!--", 501), encoding="utf-8")
    # Delete 5 lines and add 30 lines => net +25 (> 20) on an existing >800-line file
    existing = (git_repo / "large.py").read_text(encoding="utf-8").splitlines()
    grown = existing[5:] + [f"extra_{i} = {i}" for i in range(30)]
    (git_repo / "large.py").write_text("\n".join(grown) + "\n", encoding="utf-8")
    _git(git_repo, "add", "big_new.py", "big_new.html", "large.py")

    res = _run_hook(git_repo)
    assert res.returncode == 0
    assert res.stdout == ""
    assert "[WARN] big_new.py:" in res.stderr
    assert "[WARN] big_new.html:" in res.stderr
    assert "[WARN] large.py:" in res.stderr
    assert "+25" in res.stderr


@requires_git
def test_no_warning_for_shrink_boundary_and_small_files(git_repo: Path) -> None:
    py_lines = (git_repo / "large.py").read_text(encoding="utf-8").splitlines()
    (git_repo / "large.py").write_text("\n".join(py_lines[:-25]) + "\n", encoding="utf-8")
    html_lines = (git_repo / "large.html").read_text(encoding="utf-8").splitlines()
    grown_html = html_lines + [f"<span>{i}</span>" for i in range(20)]
    (git_repo / "large.html").write_text("\n".join(grown_html) + "\n", encoding="utf-8")
    (git_repo / "ok_new.py").write_text(_lines("x = 0 #", 600), encoding="utf-8")
    (git_repo / "ok_new.html").write_text(_lines("<p>ok</p> <!--", 500), encoding="utf-8")
    (git_repo / "small.py").write_text(_lines("y = 0 #", 50), encoding="utf-8")
    _git(git_repo, "add", "large.py", "large.html", "ok_new.py", "ok_new.html", "small.py")

    res = _run_hook(git_repo)
    assert res.returncode == 0
    assert res.stderr == ""


@requires_git
def test_staged_edge_cases_never_crash_and_exit_zero(tmp_path: Path, git_repo: Path) -> None:
    # 1. Unborn HEAD (initial commit): oversized .py warns, small .html stays silent
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init")
    (unborn / "first_big.py").write_text(_lines("a = 0 #", 601), encoding="utf-8")
    (unborn / "first_ok.html").write_text("<p>hi</p>\n", encoding="utf-8")
    _git(unborn, "add", "first_big.py", "first_ok.html")
    res_unborn = _run_hook(unborn)
    assert res_unborn.returncode == 0
    assert "[WARN] first_big.py:" in res_unborn.stderr
    assert "first_ok.html" not in res_unborn.stderr

    # 2. Empty staging area
    res_empty = _run_hook(git_repo)
    assert res_empty.returncode == 0
    assert res_empty.stderr == ""

    # 3. Binary file (git numstat -\t-) and 4. git mv rename
    (git_repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03binary\x00data")
    _git(git_repo, "add", "blob.bin")
    _git(git_repo, "mv", "small.py", "renamed.py")
    res_edge = _run_hook(git_repo)
    assert res_edge.returncode == 0
    assert res_edge.stderr == ""
