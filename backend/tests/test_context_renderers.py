import re

from app.llm import context_assembly as ctx
from app.llm.context_assembly import TAG_PATTERN, TagRegistry, clip
from retrieval.models import QueryError, QueryResult
from retrieval.traversal import get_component_contributors, get_contributor_activity, get_experts_for_component
from retrieval.vector_search import search_commits_by_topic, search_prs_by_topic


def _tags(lines):
    return re.findall(rf"\[({TAG_PATTERN})\]", "\n".join(lines))


def _hit(sha_prefix_label, topic="cache"):
    return next(h for h in search_commits_by_topic(topic) if h.message.startswith(sha_prefix_label))


# --- clip -------------------------------------------------------------------------

def test_clip_leaves_short_text_and_collapses_whitespace():
    assert clip("Add  LRU\ncache", 50) == "Add LRU cache"


def test_clip_cuts_at_word_boundary_within_limit():
    text = "Introduces an in-memory LRU cache in front of the product database"
    out = clip(text, 30)
    assert len(out) <= 30 and out.endswith("…")
    assert text.startswith(out[:-1])
    assert not out[:-1].endswith(" ")


def test_clip_hard_cuts_a_single_long_word():
    assert clip("a" * 50, 10) == "a" * 9 + "…"


# --- Renderers --------------------------------------------------------------------

def test_every_tag_written_is_in_the_registry_and_vice_versa():
    reg = TagRegistry()
    lines = []
    lines += ctx.render_profile(get_contributor_activity("sam"), reg)
    for row in get_experts_for_component("cache"):
        lines += ctx.render_expert(row, reg)
    for hit in search_prs_by_topic("cache"):
        lines += ctx.render_pr(hit, reg)
    for hit in search_commits_by_topic("cache"):
        lines += ctx.render_commit(hit, reg)
    assert set(_tags(lines)) == set(reg.citations)


def test_same_person_keeps_one_tag_across_sections():
    reg = TagRegistry()
    expert_line = ctx.render_expert(get_experts_for_component("cache")[0], reg)[0]
    commit_line = ctx.render_commit(_hit("Add LRU"), reg)[0]
    assert "[Contributor1] Ada Park" in expert_line
    assert "[Contributor1] Ada Park" in commit_line


def test_expert_line_shows_score_and_counts():
    reg = TagRegistry()
    sam = get_experts_for_component("cache")[1]
    [line] = ctx.render_expert(sam, reg)
    assert line == "- [Contributor1] Sam Lee: score 0.30 · 0 commits · 0 lines · 2 PR reviews · last active 2026-08-11"


def test_commit_shows_short_sha_summary_components_and_files():
    reg = TagRegistry()
    lines = ctx.render_commit(_hit("Add LRU"), reg)
    assert re.match(r"- \[Commit1\] [0-9a-f]{7} by \[Contributor1\] Ada Park, 2026-08-03 \(similarity \d\.\d\d\) → \[Component1\] cache$", lines[0])
    assert lines[1].startswith("  summary: Introduces an in-memory LRU cache")
    assert lines[2] == "  files: [File1] cache/lru.py, [File2] cache/__init__.py"
    assert reg.citations["Commit1"].ref_id == _hit("Add LRU").sha  # full SHA kept in the lookup table


def test_commit_without_summary_falls_back_to_message():
    hit = _hit("Add LRU").model_copy(update={"summary": None})
    assert ctx.render_commit(hit, TagRegistry())[1] == "  message: Add LRU cache for product lookups"


def test_commit_title_is_only_the_subject_line():
    reg = TagRegistry()
    message = "Add LRU cache (#12)\n\n* test\n* fix lint\n\nCo-authored-by: Sam Lee <sam@example.com>"
    ctx.render_commit(_hit("Add LRU").model_copy(update={"message": message}), reg)
    assert reg.citations["Commit1"].title == "Add LRU cache (#12)"


def test_files_are_capped_per_commit():
    keys = [f"acme/shop:cache/f{i}.py" for i in range(5)]
    hit = _hit("Add LRU").model_copy(update={"file_keys": keys})
    reg = TagRegistry()
    files_line = ctx.render_commit(hit, reg)[2]
    assert files_line.endswith(", +2 more files")
    assert len([c for c in reg.citations.values() if c.kind == "file"]) == ctx.FILES_PER_COMMIT


def test_pr_groups_reviews_per_person():
    reg = TagRegistry()
    lines = ctx.render_pr(search_prs_by_topic("cache")[0], reg)
    assert lines[0].startswith('- [PR1] #12 "LRU cache with TTL for product lookups" by [Contributor1] Ada Park, merged 2026-08-12')
    assert lines[1] == "  reviews: [Contributor2] Sam Lee (CHANGES_REQUESTED, APPROVED)"


def test_pr_without_reviews_says_so():
    lines = ctx.render_pr(search_prs_by_topic("uploads")[0], TagRegistry())
    assert lines[1] == "  reviews: none"


def test_bots_are_marked():
    reg = TagRegistry()
    bot_row = next(r for r in get_component_contributors("api") if r.contributor.is_bot)
    assert "dependabot[bot] (bot):" in ctx.render_contributor(bot_row, reg)[0]


def test_profile_mentions_ambiguous_name():
    lines = ctx.render_profile(get_contributor_activity("sam"), TagRegistry())
    assert lines[0].startswith("[Contributor1] Sam Lee (@samlee) · active")
    assert "also matched [Contributor2] Samantha Ortiz" in lines[-1]


def test_profile_shows_other_names_and_separates_expertise_from_other_work():
    profile = get_contributor_activity("ada").model_copy(update={"other_names": ["Ada P. <ada@example.com>"]})
    lines = ctx.render_profile(profile, TagRegistry())
    names = next(line for line in lines if line.startswith("  also appears in git as: "))
    assert "Ada P." in names and "@example.com" not in names  # emails never reach the LLM
    expert = next(line for line in lines if line.startswith("  expert in: "))
    assert "(score " in expert and " commit" in expert


def test_a_profile_with_no_expertise_says_so():
    ada = get_contributor_activity("ada")
    worked_on = [row.model_copy(update={"contributor": ada.contributor}) for row in get_component_contributors("api")[:1]]
    profile = ada.model_copy(update={"top_components": [], "other_components": worked_on})
    lines = ctx.render_profile(profile, TagRegistry())
    assert "  expert in: no component" in lines
    also = next(line for line in lines if line.startswith("  also worked on: "))
    assert "] api (" in also and " review" in also


def test_headers_tag_the_component():
    reg = TagRegistry()
    assert ctx.render_experts_header(reg, "acme/shop:cache") == "## Experts on [Component1] cache"
    assert ctx.render_commits_header("caching logic") == '## Commits matching "caching logic"'
    assert ctx.render_prs_header(None) == "## Pull requests matching the topic"


def test_cypher_rows_and_failures():
    reg = TagRegistry()
    assert ctx.render_row({"name": "Ada Park", "commits": 3}, 1, reg) == ['- [Row1] {"name":"Ada Park","commits":3}']
    failed = QueryResult(ok=False, query="MATCH", error=QueryError(kind="timeout", message="took too long"))
    assert ctx.render_query_failure(failed) == ["Query failed (timeout): took too long"]


def test_rendering_is_deterministic():
    def render():
        reg = TagRegistry()
        return [line for h in search_commits_by_topic("cache") for line in ctx.render_commit(h, reg)]
    assert render() == render()


# --- Text sent to the LLM never carries git trailers or email addresses ---------------

def test_llm_safe_drops_trailers_and_hides_emails():
    text = ("Add docs about auto detection (#64)\n\nSigned-off-by: Mehdy <mehdy@example.com>\n"
            "Co-Authored-By: Sam Lee <sam@example.com>\nQuestions to first.last@corp.example.org")
    safe = ctx.llm_safe(text)
    assert "@" not in safe and "Signed-off-by" not in safe and "Co-Authored-By" not in safe
    assert "Questions to [email]" in safe and "Add docs about auto detection (#64)" in safe


def test_commit_and_pr_lines_are_llm_safe():
    reg = TagRegistry()
    hit = _hit("Add LRU").model_copy(update={"summary": None,
                                             "message": "Fix cache\n\nSigned-off-by: Ada <ada@example.com>"})
    lines = ctx.render_commit(hit, reg)
    assert all("@" not in line for line in lines)
    assert lines[1] == "  message: Fix cache"
    pr = search_prs_by_topic("cache")[0].model_copy(update={"summary": "Ping ops@example.com for access"})
    assert all("@" not in line for line in ctx.render_pr(pr, TagRegistry()))
