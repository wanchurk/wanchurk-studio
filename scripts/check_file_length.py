#!/usr/bin/env python3
"""Soft warning for oversized new or growing staged .py/.html files."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

NEW_LIMITS = {".py": 600, ".html": 500}
EXISTING_THRESHOLD, NET_GROWTH_LIMIT = 800, 20


def evaluate_entry(path: str, added: int, deleted: int, before_lines: int | None) -> str | None:
    limit = NEW_LIMITS.get(Path(path).suffix)
    if limit is None:
        return None
    if before_lines is None:
        return f"[WARN] {path}: new file has {added} lines (limit {limit})" if added > limit else None
    net = added - deleted
    if before_lines > EXISTING_THRESHOLD and net > NET_GROWTH_LIMIT:
        return f"[WARN] {path}: >{EXISTING_THRESHOLD}-line file grew by +{net} lines"
    return None


def _git(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], capture_output=True, check=False)


def check_staged() -> list[str]:
    diff = _git(["diff", "--cached", "--numstat", "--diff-filter=AM"])
    warnings: list[str] = []
    for line in diff.stdout.decode("utf-8", "replace").splitlines() if diff.returncode == 0 else ():
        parts = line.split("\t", 2)
        if len(parts) != 3 or parts[0] == "-" or parts[1] == "-" or Path(parts[2]).suffix not in NEW_LIMITS:
            continue
        prev = _git(["show", f"HEAD:{parts[2]}"])
        before = len(prev.stdout.splitlines()) if prev.returncode == 0 else None
        if msg := evaluate_entry(parts[2], int(parts[0]), int(parts[1]), before):
            warnings.append(msg)
    return warnings


if __name__ == "__main__":
    for warning in check_staged():
        print(warning, file=sys.stderr)
