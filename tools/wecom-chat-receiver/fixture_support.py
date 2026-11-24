"""Access optional, intentionally untracked local UI captures in tests."""
import unittest


def native_fixture(path):
    if not path.is_file():
        raise unittest.SkipTest("Private native UI capture not included in this worktree")
    return path.read_text(encoding="utf-8")
