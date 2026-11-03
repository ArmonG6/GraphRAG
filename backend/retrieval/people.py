"""Who a commit's author is, as a ContributorRef: one rule, shared by the search and the expertise scores.

contributor_id is "github:<GitHub user id>" when the commit is linked to a GitHub account, and
"email:<address>" when it is not (the git author name is then shown). The same ids are on the
Contributor nodes the expertise job writes, so a person found either way is the same citation.
"""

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
