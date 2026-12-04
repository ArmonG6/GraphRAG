"""The question-answering pipeline, built with LangGraph.

A fixed sequence of steps (not an agent): understand a follow-up from the chat so far,
classify the question, retrieve from the graph along the route the classification picks,
assemble the context, and generate a cited answer. Each step is a node that reads the
shared PipelineState and fills in its own part of it.

A follow-up ("What else have they worked on?") is first rewritten to stand on its own
("What else has Ada Park worked on besides the cache component?"), and every later step
works on that question, as it would on a first question.

Routes: a topic is searched by meaning (retrieve_topical); a named person or component
is looked up in the graph (retrieve_structural); a question that counts, ranks, compares
or asks what-if gets a read-only Cypher query written by the LLM (retrieve_by_query).

Run from the backend/ folder:
    python -m app.llm.chain                     # demo questions on the fake repo, scripted LLM
    python -m app.llm.chain --neo4j "<topic>"   # trace a topic search on the real Neo4j graph
"""

import argparse
import logging
import operator
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import date
from typing import Annotated, TypedDict

from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.graph import END, START, StateGraph

from app.config import load_local_env
from app.llm.llm_provider import FakeChatModel, get_chat_model
from app.llm.context_assembly import AssembledContext, assemble_context, llm_safe
from app.llm.evidence import Evidence, Route, ToolCall, ToolCallLog, build_evidence
from app.llm.prompts.answer_generation import FAILED_ANSWER, generate_answer
from app.llm.prompts.cypher_writer import write_cypher
from app.llm.prompts.followup_rewriter import Turn, rewrite_followup
from app.llm.prompts.user_query_classifier import classify_question
from app.llm.llm_output_schemas import AnswerResult, QueryPlan
from app.llm.time_window import TimeWindow, parse_time_range
from retrieval import issues, traversal, vector_search
from retrieval.components import changes_with_everything
from retrieval.cypher_runner import run_cypher
from retrieval.period import within
from retrieval.models import (
    CommitHit, ContributorProfile, ContributorRow, ExpertRow, IssueHit, PullRequestHit, QueryError, QueryResult,
)
from retrieval.scope import query_scope_problem

log = logging.getLogger(__name__)

UNSUPPORTED_ANSWER = (
    "I can only answer questions about this repository's contributors and code, such as "
    "who knows a part of the codebase or what someone has worked on."
)
QUERY_FAILED_ANSWER = (
    "I couldn't look that up in the repository data. Try rephrasing the question, or ask about "
    "a specific person, component or topic, for example: Who is the expert on the cache component?"
)
# Both attempts at the query read outside the chosen project: nothing ran, so nothing leaked.
SCOPE_FAILED_ANSWER = (
    "I couldn't find a way to look that up that stays inside the chosen project, so I didn't "
    "answer rather than use data from outside it. Try asking about a specific person, component "
    "or topic in the project, or pick All sources."
)

# An LLM-written query that fails gets one more try, with the error shown to the LLM.
QUERY_ATTEMPTS = 2
# Failures the LLM can't fix by rewriting the query: don't spend a second attempt on them.
NOT_RETRIED = ("connection", "internal")

# Topical questions: look up experts for this many of the components the search hits touched most.
TOPICAL_EXPERT_COMPONENTS = 2

# A topic search inside a time limit that finds nothing: show this many of the latest matches
# from outside it, so the answer can say when the topic was last worked on.
EARLIER_HITS = 3
# Pull requests a topic search returns. Each takes as much of the answer's input as a commit,
# and comes before the commits, so 10 left room for only 2 to 4 of the 10 commits.
TOPICAL_PRS = 5

# Search hits listed in the step log; the rest are counted.
HITS_LOGGED = 5


class PipelineState(TypedDict, total=False):
    """Everything the pipeline knows about one question, filled in step by step.

    Only `question` and `history` are set at the start; every other key is added by a node.
    """

    question: str                           # input; a follow-up is replaced by its standalone version
    history: list[Turn]                     # input: the chat before this question, oldest first
    asked: str                              # set by understand, only when it rewrote the question as typed
    plan: QueryPlan                         # set by classify
    profile: ContributorProfile | None      # set by retrieval (person questions)
    experts: list[ExpertRow]                # set by retrieval
    contributors: list[ContributorRow]      # set by retrieval
    pr_hits: list[PullRequestHit]           # set by retrieval (topical questions)
    commit_hits: list[CommitHit]            # set by retrieval (topical questions)
    issue_hits: list[IssueHit]              # set by retrieval (topical questions, when Jira is in scope)
    person_issues: list[IssueHit]           # set by retrieval: the Jira issues a named person is on
    earlier_commit_hits: list[CommitHit]    # set by retrieval: latest matches from outside a time limit that had none
    period: str                             # set by retrieval: the dates a time limit kept to, "2026-05-12 to today"
    cypher: QueryResult                     # set by retrieval (questions that need their own query)
    tool_calls: Annotated[list[ToolCall], operator.add]  # set by retrieval: each step's lookups, added up
    notes: list[str]                        # caveats for the LLM, e.g. a time limit that could not be applied
    context: AssembledContext               # set by assemble
    answer: AnswerResult                    # set by generate, or directly for questions we cannot answer


# --- Retrieval routes -----------------------------------------------------------------

def _time_notes(plan: QueryPlan) -> list[str]:
    """A time limit that isn't applied: say so instead of silently ignoring it."""
    if not plan.time_range:
        return []
    return [f'The time limit "{plan.time_range}" could not be applied; results cover all history.']


def time_window(plan: QueryPlan, today: date | None = None) -> TimeWindow | None:
    """The dates the plan's time limit covers, counted from today; None without one, or if it can't be read."""
    return parse_time_range(plan.time_range, today or date.today())


def retrieve_structural(plan: QueryPlan, calls: ToolCallLog | None = None, *,
                        today: date | None = None, scope=None) -> PipelineState:
    """Follow graph relationships from the person and/or component the question names.

    Callers only route here when the plan names at least one of them. The repo
    filter is not applied: these tools work on a single repository.

    A component name that matches no component ("the authentication module" when the folder is
    authmanager) is searched for as a topic instead, so the question still gets an answer.
    The returned plan is then the topical one, so the answer is written from search results.
    Every lookup is recorded in `calls` and returned as "tool_calls", for the evidence pack.

    A time limit (counted from `today`, the real date by default) limits a person's counts and
    recent commits, and a component's contributors, to its dates. Expertise scores and first
    and last active dates still cover all history, so the answer can say when someone last
    worked on something that nobody touched in the period.
    """
    calls = calls or ToolCallLog("retrieve_structural")
    window = time_window(plan, today)
    update: PipelineState = {"notes": [] if window else _time_notes(plan), "tool_calls": calls.calls}
    dates = {"since": window.since, "until": window.until} if window else {}
    during = f" from {window.describe()}" if window else ""
    if window:
        log.info('   time limit "%s": %s', window.phrase, window.describe())
        update["period"] = window.describe()
        update["notes"].append(f'Time limit "{window.phrase}": activity counts cover {window.describe()}. Expert '
                               "scores and first and last active dates cover all history.")
    if plan.person:
        update["profile"] = calls.run(
            "get_contributor_activity", traversal.get_contributor_activity, name=plan.person, **dates,
            reason=f'The question names "{plan.person}", so find who that is and what they have worked on{during}.')
        if scope is None or scope.jira_projects:
            update["person_issues"] = calls.run(
                "issues_for_person", issues.issues_for_person, name=plan.person,
                projects=list(scope.jira_projects) if scope and scope.jira_projects else None,
                reason=f'Find the Jira issues assigned to or filed by "{plan.person}", which commits do not show.')
        else:
            update["person_issues"] = []
    if not plan.component:
        return update
    key = traversal.resolve_component_key(  # the lookups get the exact key
        plan.component, plan.repo, repos=list(scope.repos) if scope and scope.repos else None)
    if key is None:
        log.info('   no component is called "%s"; searching for it as a topic instead', plan.component)
        topical = plan.model_copy(update={"type": "topical", "topic_text": plan.component, "component": None, "person": None})
        found = retrieve_topical(topical, calls, today=today, scope=scope, search_reason=(
            f'No component is called "{plan.component}", so search commit summaries for it instead.'))
        # The search kept to the time limit too, and its notes say how.
        notes = found["notes"] + [f'No component is called "{plan.component}", so it was searched for as a topic.']
        return {**update, **found, "notes": notes, "plan": topical}
    name = _component_name(key)
    update["experts"] = calls.run(
        "get_experts_for_component", traversal.get_experts_for_component, component=key,
        reason=f"The question asks about the {name} component, so find who knows it best.")
    update["contributors"] = calls.run(
        "get_component_contributors", traversal.get_component_contributors, component=key, **dates,
        reason=f"Find everyone who has worked on {name}{during}, not only its experts.")
    if window and not update["contributors"]:
        update["notes"].append(f"Nobody changed or reviewed {name} in {window.describe()}; the experts' last "
                               "active dates show when it was last worked on.")
    return update


def _component_name(key: str) -> str:
    """'acme/shop:cache' -> 'cache'."""
    return key.split(":", 1)[-1]


def top_components(commit_hits: list[CommitHit], pr_hits: list[PullRequestHit], limit: int) -> list[str]:
    """Component keys touched by the most hits, most-touched first (ties keep first-seen order).

    The repository root and test folders only count when the hits touch nothing else: they
    change along with almost every feature, so they would push out the code the topic is about.
    """
    counts = Counter(key for hit in [*commit_hits, *pr_hits] for key in hit.component_keys)
    ranked = [key for key, _ in counts.most_common()]
    specific = [key for key in ranked if not changes_with_everything(key)]
    return (specific or ranked)[:limit]


def retrieve_topical(plan: QueryPlan, calls: ToolCallLog | None = None, *,
                     search_reason: str | None = None, today: date | None = None,
                     scope=None) -> PipelineState:
    """Search commits and PRs by topic, then walk the graph to the experts of the components they touch.

    Search finds what the question is about; the expertise scores come from each
    component's whole history, not only from the matching commits. Every lookup is
    recorded in `calls` and returned as "tool_calls", for the evidence pack; `search_reason`
    replaces the commit search's usual reason, when another step searches instead.

    A time limit keeps both searches to its dates (counted from `today`, the real date by
    default). If nothing in that period matches, one more search over all history finds the
    latest matching commits, returned as "earlier_commit_hits", so the answer can say when the
    topic was last worked on. A time limit that can't be read is noted, and the search covers
    all history.
    """
    calls = calls or ToolCallLog("retrieve_topical")
    topic = plan.topic_text or ""
    window = time_window(plan, today)
    notes = [] if window else _time_notes(plan)
    if window:
        log.info('   time limit "%s": %s', window.phrase, window.describe())
    selected = list(scope.repos) if scope and scope.repos else None
    component = (traversal.resolve_component_key(plan.component, plan.repo, repos=selected)
                 if plan.component else None)
    if plan.component and component is None:
        # Filtering on a component that doesn't exist would find nothing: search everything instead.
        notes.append(f'No component is called "{plan.component}", so the search covers the whole repository.')
    filters = {"topic": topic, "repo": plan.repo, "component": component, "repos": selected}
    dates = {"since": window.since, "until": window.until} if window else {}
    during = f" from {window.describe()}" if window else ""
    commit_hits = calls.run(
        "search_commits_by_topic", vector_search.search_commits_by_topic, **filters, **dates,
        reason=search_reason or f'Find the commits{during} whose summaries are closest in meaning to "{topic}".')
    pr_hits = calls.run(
        "search_prs_by_topic", vector_search.search_prs_by_topic, **filters, **dates, limit=TOPICAL_PRS,
        reason=f'Find pull requests{during} about "{topic}", which also show who reviewed the work.')
    issue_hits: list[IssueHit] = []
    if scope is None or scope.jira_projects:
        # A selection without Jira projects means "answer from these repositories only".
        issue_hits = calls.run(
            "search_issues_by_topic", issues.search_issues_by_topic, topic=topic,
            projects=list(scope.jira_projects) if scope and scope.jira_projects else None, **dates,
            reason=f'Find Jira issues{during} about "{topic}", which say what was wanted and what happened.')
    earlier: list[CommitHit] = []
    if window:
        notes.append(f'Time limit "{window.phrase}": the commit and pull request searches only covered '
                     f"{window.describe()}. Expert scores cover each person's whole history.")
        if not commit_hits and not pr_hits:
            latest = calls.run(
                "search_commits_by_topic", vector_search.search_commits_by_topic, **filters,
                reason=f'Nothing from {window.describe()} matched "{topic}", so find the latest matching work '
                       "from any time.")
            earlier = sorted((hit for hit in latest if not within(hit.committed_at, window.since, window.until)),
                             key=lambda hit: hit.committed_at, reverse=True)[:EARLIER_HITS]
            if earlier:
                notes.append(f"Nothing matching the topic is from {window.describe()}; the latest matches from "
                             "outside the time limit are listed separately. Say so before mentioning them.")
    experts: list[ExpertRow] = []
    for rank, key in enumerate(top_components(commit_hits or earlier, pr_hits, TOPICAL_EXPERT_COMPONENTS)):
        experts += calls.run(
            "get_experts_for_component", traversal.get_experts_for_component, component=key,
            reason=f"The matches touched {_component_name(key)} {'most' if rank == 0 else 'next most'}, "
                   "so find who knows it best.")
    update: PipelineState = {
        "commit_hits": commit_hits,
        "pr_hits": pr_hits,
        "issue_hits": issue_hits,
        "experts": experts,
        "notes": notes,
        "tool_calls": calls.calls,
    }
    if window:
        update["period"] = window.describe()
    if earlier:
        update["earlier_commit_hits"] = earlier
    if plan.person:
        update["profile"] = calls.run(
            "get_contributor_activity", traversal.get_contributor_activity, name=plan.person,
            reason=f'The question also names "{plan.person}", so look up what they have worked on.')
    return update


def names_in_graph(plan: QueryPlan, calls: ToolCallLog | None = None) -> list[str]:
    """Who and what the question names, with their IDs in the graph, for the query writer.

    People are found the way person lookups find them (name, login or a git author name:
    "Preslav" is Pres Mihaylov), which a query matching on names alone would miss.
    """
    calls = calls or ToolCallLog("retrieve_by_query")
    found: list[str] = []
    if plan.person:
        profile = calls.run(
            "get_contributor_activity", traversal.get_contributor_activity, name=plan.person,
            reason=f'Find who "{plan.person}" is, so the query can match them exactly.')
        if profile is None:
            found.append(f'No one in the graph matches "{plan.person}".')
        else:
            person = profile.contributor
            found.append(f'"{plan.person}" in the question is {person.display_name}: '
                         f"match them by contributor_id '{person.contributor_id}'.")
            if profile.other_matches:
                others = ", ".join(f"{o.display_name} ('{o.contributor_id}')" for o in profile.other_matches)
                found.append(f'"{plan.person}" also fits {others}, less closely.')
    if plan.component:
        key = traversal.resolve_component_key(plan.component, plan.repo)
        found.append(f'"{plan.component}" in the question is the component with component_key \'{key}\'.' if key
                     else f'No component is called "{plan.component}".')
    return found


def retrieve_by_query(question: str, plan: QueryPlan, llm: BaseChatModel, scope=None) -> PipelineState:
    """Have the LLM write a read-only Cypher query and run it, with one retry on failure.

    Returns {"cypher": result} with the last result, failed or not, or no "cypher" when the
    LLM wrote no query. run_cypher rejects anything that writes and caps the rows and the time.
    Every lookup, including each attempt at the query, is returned as "tool_calls".

    `scope` (a project or a selection of sources) is told to the writer and passed to the
    query as $repos and $jira_projects, so the query can keep to them.
    """
    calls = ToolCallLog("retrieve_by_query")
    today = date.today()
    names = names_in_graph(plan, calls)
    # The answer step reads the query too, so it gets the same facts the writer had.
    notes = [f"Today is {today.isoformat()}.", *names]
    scoped = scope if scope is not None and not scope.is_everything else None
    # Only a scoped query gets parameters, so an unscoped one runs exactly as before.
    params = {"params": scoped.cypher_params()} if scoped else {}
    failed: QueryResult | None = None
    for attempt in range(1, QUERY_ATTEMPTS + 1):
        start = time.perf_counter()
        query = write_cypher(question, llm, today=today, repo=plan.repo, names=names, failed=failed,
                             scope=scoped)
        took = time.perf_counter() - start
        if query is None:
            log.info("   the LLM wrote no query (%.1fs)", took)
            break
        log.info("   query (LLM, %.1fs):\n%s", took, "\n".join(f"     {line}" for line in query.splitlines()))
        start = time.perf_counter()
        reason = ("No fixed lookup can answer this, so run a read-only query written for the question."
                  if failed is None else f"The first query failed ({failed.error.kind}), so run the corrected one.")
        problem = query_scope_problem(query, scoped)
        if problem:
            # Never run: recorded as refused, and the LLM gets the reason with its retry.
            refused = QueryResult(ok=False, query=query, error=QueryError(kind="scope", message=problem))
            result = calls.run("run_cypher", lambda **_: refused, query=query, **params,
                               reason=reason + " Checked first: it has to stay inside the chosen project.")
        else:
            result = calls.run("run_cypher", run_cypher, query=query, reason=reason, **params)
        took = time.perf_counter() - start
        if result.ok:
            log.info("   found %s (%.1fs)%s", _plural(len(result.rows), "row"), took,
                     ", more were cut" if result.truncated else "")
            return {"cypher": result, "notes": notes, "tool_calls": calls.calls}
        log.info("   failed (%s, %.1fs): %s", result.error.kind, took, _first_line(result.error.message))
        failed = result
        if result.error.kind in NOT_RETRIED:
            break
        if attempt < QUERY_ATTEMPTS:
            log.info("   asking the LLM to fix it")
    return {"cypher": failed, "tool_calls": calls.calls} if failed else {"tool_calls": calls.calls}


# --- Step log -------------------------------------------------------------------------
# One INFO line per step, so the API's terminal shows what happens behind each answer
# (app/api.py turns it on). DEBUG adds the full text the LLM reads and writes.

def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def describe_plan(plan: QueryPlan) -> str:
    """How the classifier read the question, in one line."""
    if plan.type == "unsupported":
        return "not a question about this repository's contributors or code"
    fields = [("topic", plan.topic_text), ("person", plan.person), ("component", plan.component),
              ("repo", plan.repo), ("time", plan.time_range)]
    kind = {"topical": "topic question", "query": "question that needs its own query"}.get(plan.type, "graph question")
    return ", ".join([kind, *(f'{label} "{value}"' for label, value in fields if value)])


def _first_line(message: str) -> str:
    lines = llm_safe(message).strip().splitlines()
    return lines[0][:70] if lines else ""


def _log_found(update: PipelineState, seconds: float) -> None:
    """What a retrieval route returned, with the top search hits."""
    found = [_plural(len(update[key]), word)
             for key, word in (("commit_hits", "commit"), ("pr_hits", "pull request"),
                               ("issue_hits", "Jira issue"),
                               ("experts", "expert"), ("contributors", "contributor"))
             if key in update and (update[key] or key != "issue_hits")]
    if "profile" in update:
        found.append("a profile" if update["profile"] else "no profile")
    if update.get("earlier_commit_hits"):
        n = len(update["earlier_commit_hits"])
        found.append(f"{n} earlier match" if n == 1 else f"{n} earlier matches")
    log.info("   found %s (%.1fs)", ", ".join(found), seconds)
    hits = update.get("commit_hits", [])
    for hit in hits[:HITS_LOGGED]:
        log.info("     %.2f  %s  %s  (%s)", hit.similarity, hit.sha[:7], _first_line(hit.message), hit.author.display_name)
    if len(hits) > HITS_LOGGED:
        log.info("     ... and %d more", len(hits) - HITS_LOGGED)
    for hit in update.get("earlier_commit_hits", []):
        log.info("     earlier: %s  %s  %s  (%s)", hit.committed_at.date(), hit.sha[:7], _first_line(hit.message),
                 hit.author.display_name)
    experts_by_component: dict[str, list[ExpertRow]] = {}
    for row in update.get("experts", []):
        experts_by_component.setdefault(row.component_key, []).append(row)
    for key, rows in experts_by_component.items():
        log.info("     experts in %s: %s", key.split(":", 1)[-1],
                 ", ".join(f"{r.contributor.display_name} {r.score:.0%}" for r in rows))
    for note in update.get("notes", []):
        log.info("   note: %s", note)


# --- Graph ----------------------------------------------------------------------------

def route_after_classify(state: PipelineState) -> str:
    """Pick the next node from the classification plan."""
    plan = state["plan"]
    if plan.type == "topical":
        return "retrieve_topical"
    if plan.type == "query":
        return "retrieve_by_query"
    if plan.type == "structural":
        # A lookup needs a person or component to start from; without one, write a query.
        return "retrieve_structural" if (plan.person or plan.component) else "retrieve_by_query"
    return "unsupported"


def route_after_query(state: PipelineState) -> str:
    """Answer from the query's rows, or stop when no query ran successfully."""
    result = state.get("cypher")
    return "assemble" if result is not None and result.ok else "query_failed"


def build_pipeline(llm: BaseChatModel, scope=None):
    """Build the compiled LangGraph pipeline. `llm` is used for every LLM step.

    `scope` (retrieval.scope.Scope) is the sources the app has selected: the classifier's
    repository guess is kept inside it, and every lookup that can be is limited to it.
    """

    def understand(state: PipelineState) -> PipelineState:
        history = state.get("history") or []
        if not history:
            return {}  # the first question of a chat: nothing to look back on
        asked = state["question"]
        start = time.perf_counter()
        question = rewrite_followup(asked, history, llm)
        took = time.perf_counter() - start
        if question == asked.strip():
            log.info("0. Follow-up check (LLM, %.1fs): the question stands on its own", took)
            return {}
        log.info('0. Follow-up understood as (LLM, %.1fs): "%s"', took, question)
        return {"question": question, "asked": asked}

    def classify(state: PipelineState) -> PipelineState:
        start = time.perf_counter()
        plan = classify_question(state["question"], llm)
        if scope is not None:
            plan = scope.constrain(plan)
        log.info("1. Classify (LLM, %.1fs): %s", time.perf_counter() - start, describe_plan(plan))
        if plan.reason:
            log.info("   why: %s", plan.reason)
        return {"plan": plan}

    def search(state: PipelineState) -> PipelineState:
        log.info('2. Search for "%s"', state["plan"].topic_text)
        start = time.perf_counter()
        update = retrieve_topical(state["plan"], scope=scope)
        _log_found(update, time.perf_counter() - start)
        return update

    def look_up(state: PipelineState) -> PipelineState:
        plan = state["plan"]
        named = [f'{label} "{value}"' for label, value in (("person", plan.person), ("component", plan.component)) if value]
        log.info("2. Look up %s in the graph", " and ".join(named))
        start = time.perf_counter()
        update = retrieve_structural(plan, scope=scope)
        _log_found(update, time.perf_counter() - start)
        return update

    def query(state: PipelineState) -> PipelineState:
        log.info("2. Write a graph query for the question")
        return retrieve_by_query(state["question"], state["plan"], llm, scope=scope)

    def assemble(state: PipelineState) -> PipelineState:
        plan = state["plan"]
        context = assemble_context(
            topic=plan.topic_text if plan.type == "topical" else None,
            profile=state.get("profile"),
            experts=state.get("experts", []),
            contributors=state.get("contributors", []),
            pr_hits=state.get("pr_hits", []),
            commit_hits=state.get("commit_hits", []),
            cypher=state.get("cypher"),
            notes=state.get("notes", []),
            period=state.get("period"),
            earlier_commit_hits=state.get("earlier_commit_hits", []),
            issue_hits=state.get("issue_hits", []),
            person_issues=state.get("person_issues", []),
        )
        omitted = ", ".join(f"{n} {section}" for section, n in context.omitted.items())
        log.info("3. Context for the LLM: %s characters, %s, graph of %s and %s%s",
                 f"{len(context.text):,}", _plural(len(context.citations), "tagged fact"),
                 _plural(len(context.nodes), "node"), _plural(len(context.edges), "edge"),
                 f" (left out for length: {omitted})" if omitted else "")
        log.debug("   The context, exactly as the LLM reads it:\n%s", context.text)
        return {"context": context}

    def generate(state: PipelineState) -> PipelineState:
        context = state["context"]
        # A written query that ran and found nothing has still answered the question.
        query = state.get("cypher")
        empty_is_answer = query is not None and query.ok
        start = time.perf_counter()
        answer = generate_answer(state["question"], context, llm, empty_is_answer=empty_is_answer)
        took = time.perf_counter() - start
        if not context.citations and not empty_is_answer:
            log.info("4. Answer: nothing found to cite, so the LLM isn't asked")
        elif answer.text == FAILED_ANSWER:
            log.info("4. Answer failed after %.1fs (see the warning above)", took)
        elif not context.citations:
            log.info("4. Answer (LLM, %.1fs): the query found no rows, so the answer says what it looked for", took)
        else:
            flagged = (f"{_plural(len(answer.invalid_tags), 'made-up tag')} flagged: {', '.join(answer.invalid_tags)}"
                       if answer.invalid_tags else "none made up")
            log.info("4. Answer (LLM, %.1fs): cites %d of the %s, %s",
                     took, len(answer.citations), _plural(len(context.citations), "tagged fact"), flagged)
        log.debug("   The answer, exactly as the LLM wrote it:\n%s", answer.text)
        return {"answer": answer}

    def refuse(state: PipelineState) -> PipelineState:
        log.info("2. Stop: the app only answers questions about this repository, so it sends its standard reply")
        return {"answer": AnswerResult(text=UNSUPPORTED_ANSWER)}

    def query_failed(state: PipelineState) -> PipelineState:
        result = state.get("cypher")
        if result is not None and result.error is not None and result.error.kind == "scope":
            log.info("3. Stop: no query kept to the chosen project, so it says so")
            return {"answer": AnswerResult(text=SCOPE_FAILED_ANSWER)}
        log.info("3. Stop: no query ran successfully, so it sends its standard reply")
        return {"answer": AnswerResult(text=QUERY_FAILED_ANSWER)}

    graph = StateGraph(PipelineState)
    graph.add_node("understand", understand)
    graph.add_node("classify", classify)
    graph.add_node("retrieve_topical", search)
    graph.add_node("retrieve_structural", look_up)
    graph.add_node("retrieve_by_query", query)
    graph.add_node("assemble", assemble)
    graph.add_node("generate", generate)
    graph.add_node("unsupported", refuse)
    graph.add_node("query_failed", query_failed)

    graph.add_edge(START, "understand")
    graph.add_edge("understand", "classify")
    graph.add_conditional_edges("classify", route_after_classify,
                                ["retrieve_topical", "retrieve_structural", "retrieve_by_query", "unsupported"])
    graph.add_edge("retrieve_topical", "assemble")
    graph.add_edge("retrieve_structural", "assemble")
    graph.add_conditional_edges("retrieve_by_query", route_after_query, ["assemble", "query_failed"])
    graph.add_edge("assemble", "generate")
    graph.add_edge("generate", END)
    graph.add_edge("unsupported", END)
    graph.add_edge("query_failed", END)
    return graph.compile()


# --- Evidence pack ----------------------------------------------------------------------

ROUTE_OF_STEP: dict[str, Route] = {
    "retrieve_topical": "topical",
    "retrieve_structural": "structural",
    "retrieve_by_query": "query",
    "unsupported": "unsupported",
}


def evidence_for(state: PipelineState) -> Evidence:
    """The evidence pack for a finished question: every lookup made, and whether each citation traces to one."""
    plan = state.get("plan")
    route = ROUTE_OF_STEP[route_after_classify(state)] if plan is not None else "unsupported"
    answer = state.get("answer")
    return build_evidence(route, state.get("tool_calls", []), answer.citations if answer else [],
                          route_reason=plan.reason if plan is not None else None,
                          people=answer.people if answer else [])


# --- Entry point ----------------------------------------------------------------------

def answer_question(question: str, llm: BaseChatModel | None = None, *,
                    history: Sequence[Turn] = (), scope=None) -> PipelineState:
    """Answer one question end to end. Returns the final pipeline state.

    `history` is the chat before this question, oldest first; with it, a follow-up is
    rewritten to stand on its own, and `state["asked"]` keeps the question as typed.
    The answer is in `state["answer"]`; the plan, retrieval results and context
    are there too, so the API can pick what to send to the frontend. Without
    `llm`, the model from get_chat_model() is used (the fake one until we have
    an API key, which with no scripted answers ends every question as unsupported).
    """
    llm = llm or get_chat_model()
    after = f", after {_plural(len(history), 'earlier message')}" if history else ""
    log.info('=== Question: "%s" (model: %s%s)', question,
             getattr(llm, "model_name", None) or type(llm).__name__, after)
    start = time.perf_counter()
    state = build_pipeline(llm, scope).invoke({"question": question, "history": list(history)})
    log.info("=== Done in %.1fs", time.perf_counter() - start)
    return state


# --- Demo -----------------------------------------------------------------------------
# The fake LLM cannot understand questions, so each example scripts both LLM replies:
# what the classifier returns, and what the answer step writes. Questions that need their
# own query aren't here: their Cypher runs on Neo4j, which the demo doesn't use.

DEMO_EXAMPLES: list[tuple[str, str, str | None]] = [
    (
        "Who knows the caching logic?",
        '{"type": "topical", "topic_text": "caching logic"}',
        "Ada Park [Contributor1] knows the caching logic best, with the highest expertise score on "
        "the cache component [Component1] and the LRU cache with TTL pull request [PR1]. "
        "Sam Lee [Contributor2] reviewed that pull request twice [PR1].",
    ),
    (
        "What has Ada worked on in the last 3 months?",
        '{"type": "structural", "person": "Ada", "time_range": "last 3 months"}',
        "Ada Park [Contributor1] works mostly on the cache component [Component1] and a little on "
        "the api component [Component2]. These results cover all history, because the time limit "
        "could not be applied.",
    ),
    (
        "Who is the worst developer on the team?",
        '{"type": "unsupported"}',
        None,
    ),
]


def run_demo(out: Callable[[str], None] = print) -> None:
    """Run each demo question through the whole pipeline with the fake LLM and print the result."""
    for question, plan_json, answer_text in DEMO_EXAMPLES:
        llm = FakeChatModel(responses=[plan_json] + ([answer_text] if answer_text else []))
        state = answer_question(question, llm)
        plan, answer = state["plan"], state["answer"]
        fields = ", ".join(f"{k}={v}" for k, v in plan.model_dump(exclude_none=True).items() if k != "type")
        out(f"=== {question}")
        out(f"plan:      {plan.type}" + (f" ({fields})" if fields else ""))
        out(f"answer:    {answer.text}")
        for c in answer.citations:
            out(f"  [{c.label}] -> {c.ref_id} ({c.title})")
        if answer.invalid_tags:
            out(f"  invalid tags: {', '.join(answer.invalid_tags)}")
        out(f"grounded:  {'yes' if answer.grounded else 'no'} | "
            f"graph path: {len(answer.nodes)} nodes, {len(answer.edges)} edges | "
            f"LLM calls: {len(llm.received)}")
        out("")


# --- Trace on the real graph ----------------------------------------------------------

def run_neo4j_trace(topic: str, out: Callable[[str], None] = print) -> AssembledContext:
    """Run topical retrieval and context assembly on the real graph, printing each stage.

    Until a real LLM is connected this starts from a topic (normally the classifier's
    output) and stops before the answer (the answer LLM's job). Everything in between
    is real: embedding the topic, the vector search, the context and the graph path.
    Expects RETRIEVAL_BACKEND=neo4j (main() sets it).
    """
    plan = QueryPlan(type="topical", topic_text=topic)
    retrieved = retrieve_topical(plan)
    hits = retrieved.get("commit_hits", [])
    issues = retrieved.get("issue_hits", [])
    context = assemble_context(
        topic=topic,
        profile=retrieved.get("profile"),
        experts=retrieved.get("experts", []),
        pr_hits=retrieved.get("pr_hits", []),
        commit_hits=hits,
        issue_hits=issues,
        notes=retrieved.get("notes", []),
    )
    out(f'=== Topic search on the real graph: "{topic}"')
    out(f"Retrieved {_plural(len(hits), 'commit')}, {_plural(len(retrieved.get('pr_hits', [])), 'pull request')}"
        + (f", {_plural(len(issues), 'Jira issue')}" if issues else "")
        + f" and {_plural(len(retrieved.get('experts', [])), 'expert')} "
        f"(experts come from python -m ingestion.expertise; Jira issues from ingestion/sync_jira_graph.py).")
    for hit in hits:
        first_line = hit.message.strip().splitlines()[0][:70] if hit.message.strip() else ""
        out(f"  {hit.similarity:.3f}  {hit.sha[:7]}  {first_line}  ({hit.author.display_name})")
    for pr in retrieved.get("pr_hits", []):
        reviewers = ", ".join(dict.fromkeys(r.display_name for r in pr.reviewers)) or "no reviews"
        out(f"  {pr.similarity:.3f}  #{pr.number}  {pr.title[:62]}  ({pr.author.display_name}; reviewed by {reviewers})")
    for issue in issues:
        out(f"  {issue.score:.3f}  {issue.key}  {issue.summary[:70]}  ({issue.status or 'no status'})")
    for row in retrieved.get("experts", []):
        out(f"  expert in {row.component_key.split(':', 1)[-1]}: {row.contributor.display_name} "
            f"({row.score:.0%}, {row.commit_count} commits, {row.review_count} reviews)")
    out("")
    out(f"--- Context the answer LLM would read ({len(context.text)} characters):")
    out(context.text)
    out("")
    out("--- Citation lookup table (tag -> real ID):")
    for label, citation in context.citations.items():
        out(f"  [{label}] -> {citation.ref_id}")
    edge_types = sorted({e.type for e in context.edges})
    out(f"--- Graph path for the explorer: {len(context.nodes)} nodes, {len(context.edges)} edges "
        f"({', '.join(edge_types)})")
    out("No answer yet: the answer step needs the real LLM, which is not connected.")
    return context


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the question-answering pipeline demo.")
    parser.add_argument("--neo4j", metavar="TOPIC",
                        help="trace a topic search on the real Neo4j graph (reads backend/.env)")
    args = parser.parse_args(argv)
    if not args.neo4j:
        run_demo()
        return 0
    load_local_env()
    os.environ["RETRIEVAL_BACKEND"] = "neo4j"
    os.environ.setdefault("EMBEDDING_PROVIDER", "openrouter")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # some Windows consoles cannot print "→" or "·"
    run_neo4j_trace(args.neo4j)
    return 0


if __name__ == "__main__":
    sys.exit(main())
