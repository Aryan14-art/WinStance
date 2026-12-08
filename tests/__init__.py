"""Ensure test runs always use an isolated temporary directory rather than real user data."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

if "LAPTOP_MANAGER_DATA_DIR" not in os.environ:
    _TEST_DATA_DIR = tempfile.mkdtemp(prefix="laptop_mgr_test_data_")
    os.environ["LAPTOP_MANAGER_DATA_DIR"] = _TEST_DATA_DIR
    atexit.register(lambda: shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True))
