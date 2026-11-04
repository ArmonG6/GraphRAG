"""Which component a file belongs to: one rule, shared by the expertise scores and the search.

A component is a top-level folder of a repository, keyed "owner/repo:folder"
("presmihaylov/todocheck:checker"). Files at the top of the repository (README.md, main.go)
belong to the "(root)" component, so work on the entry point and build files still counts.
"""

import re
from collections.abc import Iterable

ROOT = "(root)"

# Words people put around a component's name ("the issue tracker subsystem"), dropped when matching.
FILLER_WORDS = frozenset({
    "the", "a", "an", "of", "component", "components", "subsystem", "subsystems", "module", "modules",
    "folder", "folders", "directory", "directories", "dir", "package", "packages", "area", "part",
    "code", "file", "files", "repo", "repository",
})
ROOT_ALIASES = frozenset({"root", "toplevel"})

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


def changes_with_everything(component_key: str) -> bool:
    """The repository root (README, build files) and test folders change along with most features,
    so lists of "where someone worked" or "what a topic is about" put them last."""
    name = component_key.split(":", 1)[-1]
    return name == ROOT or is_test_component(name)


def _squash(text: str) -> str:
    """Lowercase letters and digits only: 'Issue-Tracker' -> 'issuetracker', '(root)' -> 'root'."""
    return "".join(re.findall(r"[a-z0-9]+", text.lower()))


def _singular(word: str) -> str:
    return word[:-1] if word.endswith("s") and len(word) > 3 else word


def match_component(query: str, names: Iterable[str]) -> str | None:
    """The component name `query` refers to, the way people say it, or None.

    'the issue tracker subsystem' -> 'issuetracker', 'matcher' -> 'matchers', 'root files' -> '(root)'.
    An exact name wins. Otherwise case, spaces, dashes, plurals and words such as "component" or
    "module" don't matter. There is no guessing beyond that: a name that matches no component
    returns None.
    """
    names = list(names)
    if query.strip() in names:
        return query.strip()
    words = re.findall(r"[a-z0-9]+", query.lower())
    kept = [w for w in words if w not in FILLER_WORDS]
    # When every word is one we normally drop ("the packages folder"), the folder may really be
    # called one of them, so each is tried on its own.
    for wanted in (["".join(kept)] if kept else words):
        if wanted in ROOT_ALIASES:
            wanted = _squash(ROOT)
        for same in (lambda name: _squash(name) == wanted,
                     lambda name: _singular(_squash(name)) == _singular(wanted)):
            for name in names:
                if same(name):
                    return name
    return None
