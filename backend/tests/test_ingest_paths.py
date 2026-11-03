"""Ingestion stores file paths with "/" whichever operating system runs it."""

import itertools
import shutil
import subprocess

import pytest
from pydriller import Repository

from ingestion import ingest


class FakeCursor:
    """Records what ingest_commits writes, and hands out ids for its RETURNING id queries."""

    def __init__(self):
        self.calls = []
        self._ids = itertools.count(1)

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchone(self):
        return (next(self._ids),)

    def rows(self, table):
        return [params for sql, params in self.calls if f"INSERT INTO {table} " in sql]


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    """Three commits: add checker/checker.go and README.md, move the file a folder down, delete it."""
    git(tmp_path, "init", "-q")
    (tmp_path / "checker").mkdir()
    (tmp_path / "checker" / "checker.go").write_text("package checker\n" * 20)
    (tmp_path / "README.md").write_text("# demo\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "add checker")
    (tmp_path / "checker" / "rules").mkdir()
    git(tmp_path, "mv", "checker/checker.go", "checker/rules/checker.go")
    git(tmp_path, "commit", "-q", "-m", "move checker")
    git(tmp_path, "rm", "-q", "checker/rules/checker.go")
    git(tmp_path, "commit", "-q", "-m", "delete checker")
    return tmp_path


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_paths_are_stored_with_forward_slashes(repo, monkeypatch):
    # ingest_commits reads the repo from GitHub; read the local one instead.
    monkeypatch.setattr(ingest, "Repository", lambda _url, **kwargs: Repository(str(repo), **kwargs))
    cur = FakeCursor()

    n_commits, _ = ingest.ingest_commits(cur, 1, "https://github.com/acme/demo", {})

    assert n_commits == 3
    assert {params[1] for params in cur.rows("files")} == {
        "README.md", "checker/checker.go", "checker/rules/checker.go"}
    changes = sorted((params[2], params[5]) for params in cur.rows("commit_files"))  # status, previous_filename
    assert changes == [("added", None), ("added", None), ("removed", None), ("renamed", "checker/checker.go")]


@pytest.mark.parametrize("path, sep, expected", [
    ("checker\\checker.go", "\\", "checker/checker.go"),  # Windows
    ("checker/checker.go", "/", "checker/checker.go"),    # Linux and macOS: nothing to change
    ("odd\\name.go", "/", "odd\\name.go"),                # where "/" is the separator, a backslash is part of a name
    (None, "\\", None),
])
def test_git_path(path, sep, expected):
    assert ingest.git_path(path, sep) == expected
