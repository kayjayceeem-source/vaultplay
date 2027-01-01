#!/usr/bin/env python3
"""Stand-in for the subset of rsync used by scripts/deploy.py rollback:
    rsync -a [--delete] [--exclude=/REL]... SRC/ DST/
rsync is not installed on this box. Excludes are anchored at the transfer root.
Test use only.
"""
import fnmatch
import os
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
delete = "--delete" in args
excludes = [a.split("=", 1)[1].strip("/") for a in args if a.startswith("--exclude=")]
src = Path(args[-2].rstrip("/"))
dst = Path(args[-1].rstrip("/"))


def excluded(rel: str) -> bool:
    parts = rel.split("/")
    for e in excludes:
        if fnmatch.fnmatchcase(rel, e):
            return True
        for i in range(1, len(parts)):
            if fnmatch.fnmatchcase("/".join(parts[:i]), e):
                return True
    return False


def copy(s: Path, d: Path) -> None:
    if s.is_symlink():
        if d.is_symlink() or d.exists():
            d.unlink()
        os.symlink(os.readlink(s), d)
    elif s.is_dir():
        d.mkdir(exist_ok=True)
        for c in s.iterdir():
            copy(c, d / c.name)
        shutil.copystat(s, d)
    else:
        if d.is_symlink():
            d.unlink()
        elif d.is_dir():
            shutil.rmtree(d)
        shutil.copy2(s, d)


def walk(base: Path):
    for r, dirs, files in os.walk(base):
        for n in dirs + files:
            yield (Path(r) / n).relative_to(base).as_posix()


for c in sorted(src.iterdir()):
    if not excluded(c.name):
        copy(c, dst / c.name)
if delete:
    for rel in sorted(walk(dst), key=lambda x: -x.count("/")):
        if excluded(rel):
            continue
        s = src / rel
        if not s.exists() and not s.is_symlink():
            t = dst / rel
            if t.is_symlink() or t.is_file():
                t.unlink()
            elif t.is_dir():
                shutil.rmtree(t)
