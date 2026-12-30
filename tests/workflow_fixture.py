"""Isolated workflow DB fixture for tests that used to depend on live assignment state.

Copies the live workflow.sqlite read-only with sqlite3's backup API, then sets assignment 2 to
'reported' on the disposable copy, so tests do not depend on the live assignment status.
The live database is only ever opened read-only.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import test_submit_review as _tsr

LIVE_DB = _tsr.LIVE_DB
FIXTURE_ASSIGNMENT_ID = 2
FIXTURE_STATUS = "reported"


def fixture_backup(src: Path, dst: Path) -> None:
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    d = sqlite3.connect(dst)
    try:
        d.execute(
            "UPDATE work_assignments SET status=? WHERE id=?",
            (FIXTURE_STATUS, FIXTURE_ASSIGNMENT_ID),
        )
        d.commit()
    finally:
        d.close()


def install() -> None:
    """Make test_submit_review.backup build the same normalized fixture.

    tests/test_submit_review.py is intentionally not edited (it carries another agent's
    uncommitted work). unittest discovery imports modules in sorted order and imports every
    module before running any test, and test_long_waits (imported before test_submit_review)
    calls install(), so the full-suite run sees the fixture. Running
    tests/test_submit_review.py on its own does not import test_long_waits, so it still uses
    the plain copy.
    """
    _tsr.backup = fixture_backup


install()

