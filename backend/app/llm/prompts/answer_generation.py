"""Answer a question from the assembled context: the prompt and the citation check.

Structure: system rules ending with one worked example (made-up context, question
and ideal tagged answer), then the real context and question. An answer that names
people ends with a "Why these people" note, which is split off into AnswerResult.people;
its tags are checked with the rest of the answer. The example is part
of the system message, not earlier chat turns, so the model never takes it for an
answer it already gave. The context is filled in as a template value, so braces
inside it (e.g. JSON query rows) are passed through literally.
"""

import logging
import re

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import SystemMessage
from langchain_core.prompts import ChatPromptTemplate

from app.llm.context_assembly import TAG_PREFIX, AssembledContext, Citation
from app.llm.llm_output_schemas import AnswerResult, PersonReason
from app.llm.llm_provider import raise_if_unavailable

log = logging.getLogger(__name__)

NO_DATA_ANSWER = "I couldn't find anything in the repository data to answer that."
FAILED_ANSWER = "Sorry, I couldn't generate an answer right now. Please try again."

SYSTEM_PROMPT = """\
You answer questions about a software project's contributors, code and issues, \
using only the context you are given. The context lists facts from a graph of \
contributors, commits, pull requests, files, components and Jira issues. Every \
fact carries a tag in square brackets, such as [Contributor1], [Commit2], [PR1] \
or [Issue1].

Rules:
- Use only facts from the context. Do not use outside knowledge about the \
repository or its people.
- After each claim, cite the tag or tags that support it, copied exactly as \
written, e.g. [Contributor1]. Only cite tags that appear in the context.
- Never mention a person, commit, pull request, file, component or issue that is not \
in the context. A Jira issue may be on a different site from the repository, and nothing \
links an issue to a commit directly: only claim a link when a person in the context ties them.
- Jira issues say what was asked for; commits say what was done. When both are in the \
context, use the issue for the intent and the commits for what actually changed.
- If the facts don't answer the question, say so plainly, in terms of what was looked up \
("No commits about X were found"), not of "the context". Do not guess.
- If the context notes that a name matched several people, mention that.
- If the context notes that results were omitted, you may say more exist.
- Query results come with the database query that produced them, written for this \
question, and the rows are that query's complete answer. First say in plain words what \
the query looked for (never quote the query), then what the rows show, citing each \
row's tag, e.g. [Row1].
- If the query returned no rows, finding nothing is its answer: say what it looked for \
and that it found none, e.g. "No component lists mehdy as an expert." An empty result \
only rules out what the query looked for, so claim nothing more, and don't remark on \
having nothing to cite.
- Don't mention the query's LIMIT or how many rows it was allowed to return.
- Never mention internal IDs (contributor_id, component_key, "github:123") or graph \
terms such as relationship names (REVIEWED, EXPERT_IN). Say what they mean in words.
- The Notes section at the top of the context has no tags. Say what a note tells \
you in words, without mentioning the notes themselves ("Preslav is Pres Mihaylov", not \
"matched in the notes"); never write [Notes] or cite a section name.
- Answer as someone who looked the facts up. Never mention "the context", its sections \
or headings, or what they list ("Nobody changed checker in the last year", not "The \
context shows nobody changed checker").
- When a heading or note gives a time limit, say the period in the answer ("since 12 May \
2026", "in 2022") and answer for that period only: its commits, reviews and counts. \
Expertise scores and first and last active dates cover all history, so never present them \
as activity in the period; say they are overall when you use them.
- If nothing falls in the period, say so first. Then you may give the most recent activity \
shown from outside it, with its date, saying it is from before or after the period.
- Describe what people did and how their activity compares. Never judge or rank \
their worth, skill or performance. Saying someone has the highest expertise \
score is fine.
- People who reviewed a matching pull request know that work too. Name them with the \
pull request and how they reviewed it (approved it, asked for changes, commented), citing \
it, e.g. "Sam Lee reviewed it and asked for changes [PR1]".
- A pull request's line can name the commit it became ("merged ... as [Commit1] fc8091d"). \
They are one change: mention them together ("the pull request that added X and the commit \
it became [PR1] [Commit1]") and count it once. Other matching commits are separate work, \
often pushed without a pull request: mention them too, with who made them. Don't write a \
commit's hash in words; its tag shows it.
- Do not present bots as experts.
- Refer to people by name. Do not assume anyone's pronouns or gender.
- Be concise: a few sentences or a short list. Name people, components and files \
in words and add the tags, rather than writing tags alone.
- If the answer names any people, end it with a "Why these people:" line, then one \
line per person it names: "- Name [ContributorN]: " and the concrete evidence for them \
from the context, with tags: the matching pull requests and commits they made and how \
recent they are, the matching pull requests they reviewed, their expertise score. Use the \
person's [Contributor] tag when the context has one. Only cited facts; describe activity, never skill or worth. Leave \
the note out when the answer names no one.
- Tags are numbered afresh for each question: a tag means only what the context \
in the latest message says. Never mention the example below or compare tags with it."""

USER_TEMPLATE = "Context:\n{context}\n\nQuestion: {question}"

EXAMPLE_CONTEXT = """\
## Experts on [Component1] cache
- [Contributor1] Ada Park: score 0.92 · 3 commits · 359 lines · 0 reviews · last active 2026-09-02
- [Contributor2] Sam Lee: score 0.30 · 1 commit · 40 lines · 2 reviews · last active 2026-08-11

## Pull requests matching "caching logic"
- [PR1] #42 "Add an LRU cache for products" by [Contributor1] Ada Park, merged 2026-08-03 as [Commit1] fc8091d (similarity 0.91) → [Component1] cache
  reviews: [Contributor2] Sam Lee (CHANGES_REQUESTED, APPROVED)
  summary: Introduces an in-memory LRU cache in front of the product database.

## Commits matching "caching logic"
- [Commit2] 9a1c2e4 by [Contributor2] Sam Lee, 2026-08-11 (similarity 0.84) → [Component1] cache
  summary: Clears cached products when a product is updated, so stale prices are not served.
  files: [File1] cache/invalidate.py"""

EXAMPLE_QUESTION = "Who knows the caching logic?"

EXAMPLE_ANSWER = (
    "Ada Park [Contributor1] knows the caching logic best, with the highest expertise score "
    "on the cache component [Component1] (0.92) and the pull request that added the in-memory "
    "LRU cache and the commit it became [PR1] [Commit1]. Sam Lee [Contributor2] also knows it: "
    "they reviewed that pull request, asking for changes before approving it [PR1], and wrote the "
    "commit that clears cached products when one is updated [Commit2] [File1].\n\n"
    "Why these people:\n"
    "- Ada Park [Contributor1]: expertise score 0.92 on cache from 3 commits, last active "
    "2026-09-02 [Contributor1]; opened the matching pull request that added the LRU cache, "
    "and made the commit it became [PR1] [Commit1].\n"
    "- Sam Lee [Contributor2]: reviewed the matching pull request, asking for changes and then "
    "approving it [PR1]; wrote the matching commit that clears cached products [Commit2]; "
    "expertise score 0.30 on cache, last active 2026-08-11 [Contributor2]."
)

EXAMPLE_BLOCK = f"""\
Example of a good answer. The context and people in it are made up for illustration; \
they are not part of this conversation.

Example context:
{EXAMPLE_CONTEXT}

Example question: {EXAMPLE_QUESTION}

Example answer: {EXAMPLE_ANSWER}"""

ANSWER_PROMPT = ChatPromptTemplate.from_messages([
    SystemMessage(content=f"{SYSTEM_PROMPT}\n\n{EXAMPLE_BLOCK}"),
    ("human", USER_TEMPLATE),
])


# --- Citation check -------------------------------------------------------------------

_BRACKETS_RE = re.compile(r"\[([^\[\]]+)\]")       # text inside each [...]
_PART_SPLIT_RE = re.compile(r"[,;\s]+")            # "[Contributor1, Commit2]" -> two parts
_TAG_SHAPE_RE = re.compile(r"([A-Za-z]+)(\d+)")    # prefix + number
_PREFIX_BY_LOWER = {prefix.lower(): prefix for prefix in TAG_PREFIX.values()}


def _as_tag(part: str) -> str | None:
    """'contributor1' -> 'Contributor1'; 'bot' or 'cache/lru.py' -> None (not a tag)."""
    match = _TAG_SHAPE_RE.fullmatch(part)
    if match is None:
        return None
    prefix = _PREFIX_BY_LOWER.get(match.group(1).lower())
    return f"{prefix}{match.group(2)}" if prefix else None


def check_citations(text: str, citations: dict[str, Citation]) -> tuple[list[Citation], list[str]]:
    """Find the tags cited in `text` and sort them into real and made-up.

    `citations` is the lookup table built by context assembly for this question.
    Returns (valid citations, invalid tags), each without duplicates, in order of
    first appearance. Handles several tags in one bracket ("[Contributor1, Commit2]")
    and wrong capitalization ("[contributor1]"). Brackets that are not tag-shaped,
    like the "[bot]" in "dependabot[bot]", are ignored.
    """
    valid: dict[str, Citation] = {}
    invalid: dict[str, None] = {}  # dict as an ordered set
    for bracket in _BRACKETS_RE.findall(text):
        for part in _PART_SPLIT_RE.split(bracket.strip()):
            tag = _as_tag(part)
            if tag is None:
                continue
            if tag in citations:
                valid.setdefault(tag, citations[tag])
            else:
                invalid.setdefault(tag, None)
    return list(valid.values()), list(invalid)


# --- "Why these people" ----------------------------------------------------------------

# The note's heading, as the model may write it: "Why these people:", "**Why these people**",
# "### Why these people". Anything after it on the same line is the note's first line.
_PEOPLE_HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?[ \t]*why these people[ \t]*:?[ \t]*(?:\*\*|__)?[ \t]*:?[ \t]*",
    re.IGNORECASE | re.MULTILINE,
)
_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s+")
# "Ada Park [Contributor1]: evidence..." (tags and bold optional; a dash may stand for the colon).
_PERSON_LINE = re.compile(r"^\**(?P<name>[^\[\]:*]+?)\**\s*(?P<tags>(?:\[[^\]]+\]\s*)*)\s*(?::|\s[-\u2013\u2014]\s)\s*(?P<reason>.+)$")


def split_people_note(text: str, citations: dict[str, Citation]) -> tuple[str, list[PersonReason]]:
    """Split the "Why these people" note off the end of an answer.

    Returns (the answer without the note, one PersonReason per person line). A person's
    contributor_id comes from a valid [Contributor] tag in their line. Without a note, or
    with one that has no lines, the text comes back unchanged and the list is empty.
    """
    heading = _PEOPLE_HEADING.search(text)
    if heading is None:
        return text, []
    entries: list[str] = []
    for line in text[heading.end():].splitlines():
        if not line.strip():
            continue
        if _BULLET.match(line) or not entries:
            entries.append(_BULLET.sub("", line).strip())
        else:
            entries[-1] += " " + line.strip()  # a line wrapped onto the next
    people = [_person(entry, citations) for entry in entries]
    if not people:
        return text, []
    return text[:heading.start()].rstrip(), people


def _person(entry: str, citations: dict[str, Citation]) -> PersonReason:
    match = _PERSON_LINE.match(entry)
    if match is None:
        return PersonReason(name="", reason=entry)
    tagged, _ = check_citations(match.group("tags"), citations)
    contributor = next((c.ref_id for c in tagged if c.kind == "contributor"), None)
    reason = match.group("reason").strip()
    if contributor is None:  # keep tags that name no person (e.g. a query row), unless the reason has them
        missing = [tag for tag in re.findall(r"\[[^\]]+\]", match.group("tags")) if tag not in reason]
        reason = " ".join([reason, *missing])
    return PersonReason(name=match.group("name").strip(), contributor_id=contributor, reason=reason)


# --- Answer generation ----------------------------------------------------------------

# "[Notes]" (or "[Note]") written as if the Notes section were a fact to cite. It is no tag, so
# check_citations() would leave it in the answer, and the UI would show the brackets.
_SECTION_CITATION = re.compile(r" ?\[notes?\](?!\()", re.IGNORECASE)  # not "[notes](url)", a link


def generate_answer(question: str, context: AssembledContext, llm: BaseChatModel, *,
                    empty_is_answer: bool = False) -> AnswerResult:
    """Answer `question` from `context` and check the answer's citations.

    - Context with nothing to cite (no data, everything cut, failed query): the LLM is
      not called; returns NO_DATA_ANSWER. Except with `empty_is_answer`, for a query that
      ran and found no rows: finding nothing is then the answer ("no component lists
      mehdy as an expert"), and the LLM says so from the query it can read in the context.
    - A call that fails outright (no network, a refused key, no credit): raises
      ModelUnavailable, so the reason is reported rather than an apology.
    - Any other failure, or an empty reply: logged; returns FAILED_ANSWER.
    - Otherwise: the LLM's answer with valid citations and any invalid (made-up) tags,
      its "Why these people" note split off into `people`. The citation check covers the
      note too, so a tag the note makes up is flagged like one in the answer.
    The graph-explorer path from context assembly is always passed through.
    """
    path = {"nodes": context.nodes, "edges": context.edges}
    if not context.citations and not empty_is_answer:
        return AnswerResult(text=NO_DATA_ANSWER, **path)

    try:
        reply = (ANSWER_PROMPT | llm).invoke({"context": context.text, "question": question.strip()})
        text = str(reply.content).strip()
        if not text:
            raise ValueError("LLM returned an empty answer")
    except Exception as error:  # noqa: BLE001 -- any other failure becomes a polite apology
        raise_if_unavailable(error)
        log.warning("Answer generation failed for question %r", question, exc_info=True)
        return AnswerResult(text=FAILED_ANSWER, **path)

    text = _SECTION_CITATION.sub("", text)  # a safety net for the rule above: notes have no tag
    valid, invalid = check_citations(text, context.citations)  # answer and note together
    if invalid:
        log.warning("Answer cited tags that are not in the context: %s", ", ".join(invalid))
    text, people = split_people_note(text, context.citations)
    return AnswerResult(text=text, citations=valid, invalid_tags=invalid, people=people, **path)
