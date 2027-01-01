"""Report which rsync the deploy rollback tests use."""
import sys
from pathlib import Path

import pytest


@pytest.hookimpl
def pytest_terminal_summary(terminalreporter):
    mod = None
    for m in list(sys.modules.values()):
        f = getattr(m, "__file__", None)
        if f and Path(f).resolve() == Path(__file__).with_name("test_deploy.py").resolve():
            mod = m
            break
    if mod is not None:
        terminalreporter.write_line(f"[test_deploy] rollback: {mod.RSYNC_DESC}")
