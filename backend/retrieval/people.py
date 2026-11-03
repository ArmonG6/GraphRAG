"""Who a commit's author is, as a ContributorRef: one rule, shared by the search and the expertise scores.

contributor_id is "github:<GitHub user id>" when the commit is linked to a GitHub account, and
"email:<address>" when it is not (the git author name is then shown). The same ids are on the
Contributor nodes the expertise job writes, so a person found either way is the same citation.
"""

import re
from collections.abc import Iterable
from typing import Any

from retrieval.models import ContributorRef


def contributor_for(row: dict[str, Any]) -> ContributorRef:
    """Linked GitHub user if there is one, otherwise the raw git author (identified by email).

    Reads user_id, login, user_name, user_type (the linked account, if any) and author_name,
    author_email (from git).
    """
    if row.get("user_id") is not None:
        login = row.get("login")
        return ContributorRef(
            contributor_id=f"github:{row['user_id']}",
            display_name=row.get("user_name") or login or row.get("author_name") or "Unknown author",
            github_login=login,
            is_bot=row.get("user_type") == "Bot" or (login or "").endswith("[bot]"),
        )
    email = (row.get("author_email") or "").strip().lower()
    name = (row.get("author_name") or "").strip()
    return ContributorRef(
        contributor_id=f"email:{email}" if email else f"name:{name or 'unknown'}",
        display_name=name or email or "Unknown author",
        github_login=None,
        is_bot=name.endswith("[bot]"),
    )


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def match_rank(query: str, names: Iterable[str | None], login: str | None, contributor_id: str) -> int | None:
    """How well `query` names this person, or None if it doesn't.

    `names` is every name they are known by: their GitHub name and the git author names on their
    commits, so "Preslav" finds the account named "Pres Mihaylov" through its commits.
      0  exactly one of their names, their login or their contributor_id
      1  whole words of one of their names ("preslav" in "Preslav Mihaylov", "ben" in "Jasper-Ben")
      2  part of a name or the login ("mihaylov" in "pmihaylov_bp")
    """
    q = query.strip().lstrip("@").lower()
    if not q:
        return None
    names = [name.lower() for name in names if name]
    login = (login or "").lower()
    if q in names or q == login or q == contributor_id.lower():
        return 0
    q_words = set(_words(q))
    if q_words and any(q_words <= set(_words(name)) for name in [*names, login]):
        return 1
    if any(q in name for name in names) or q in login:
        return 2
    return None
