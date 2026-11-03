"""Which component a file belongs to: one rule, shared by the expertise scores and the search.

A component is a top-level folder of a repository, keyed "owner/repo:folder"
("presmihaylov/todocheck:checker"). Files at the top of the repository (README.md, main.go)
belong to the "(root)" component, so work on the entry point and build files still counts.
"""

from collections.abc import Iterable

ROOT = "(root)"

# Folder names that hold tests; their components are flagged, not weighted differently.
TEST_FOLDERS = frozenset({"test", "tests", "testing", "__tests__", "spec", "specs"})


def component_name(path: str) -> str:
    """'issuetracker/internal/jira/jira.go' -> 'issuetracker'; 'README.md' -> '(root)'."""
    path = path.replace("\\", "/").strip("/")
    return path.split("/", 1)[0] if "/" in path else ROOT


def component_key(repo: str, name: str) -> str:
    """'presmihaylov/todocheck', 'checker' -> 'presmihaylov/todocheck:checker'."""
    return f"{repo}:{name}"


def component_keys(repo: str, paths: Iterable[str]) -> list[str]:
    """The components a set of files belongs to, sorted, each once."""
    return sorted({component_key(repo, component_name(path)) for path in paths})


def is_test_component(name: str) -> bool:
    return name.lower() in TEST_FOLDERS
