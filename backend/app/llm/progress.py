"""Live progress for one question: the pipeline's steps as they finish, in words for the client.

stream_question() runs the same LangGraph pipeline as answer_question(), one node at a time
(LangGraph's "updates" stream), and yields an event after each step:

  {"type": "step", "step": "classify", "label": "Understood your question",
   "detail": 'looking for work on "shallow clone"', "seconds": 1.3,
   "next": "Searching commits and pull requests"}

While the answer is written, its text arrives as it is generated, a few words at a time
(LangGraph's "messages" stream, from the answer step only):

  {"type": "citations", "citations": {"Contributor1": {...}, ...}}   once, after the evidence is gathered
  {"type": "token", "text": "Ada Park [Contrib"}                       many, in order

so the frontend can show the answer as it is written, with the tags it may cite. The text is
a draft: the final answer (checked citations, cleaned up) is in the done event, which
replaces it.

Then a final {"type": "done", "state": <PipelineState>} that the API turns into its normal
ChatResponse. `next` names the step that is now running (None after the last one), so the
frontend can show it as in progress. Labels and details are written for the person asking:
no node names, scores or IDs. The terminal step log (chain.py) is unchanged and still runs.
"""

import logging
import time
from collections.abc import Iterator, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from app.llm.chain import PipelineState, build_pipeline, route_after_classify, route_after_query
from app.llm.llm_provider import get_chat_model
from app.llm.prompts.followup_rewriter import Turn

log = logging.getLogger(__name__)

FIRST_STEP = "Understanding your question"
FOLLOW_UP_STEP = "Reading the chat so far"  # runs first when the question comes with a chat history

# The pipeline step whose LLM output is the answer; other steps' LLM output (the classifier's
# JSON, a written query) is never sent.
ANSWER_STEP = "generate"

# What runs next, shown as in progress until its event arrives.
NEXT_LABEL = {
    "retrieve_topical": "Searching commits and pull requests",
    "retrieve_structural": "Looking up the contribution graph",
    "retrieve_by_query": "Writing and running a query on the contribution graph",
    "assemble": "Gathering the evidence",
    "generate": "Writing the answer",
    "unsupported": "Preparing a reply",
    "query_failed": "Preparing a reply",
}


def _count(n: int, word: str, plural: str | None = None) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {plural or word + 's'}"


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _describe_plan(state: PipelineState) -> str:
    plan = state["plan"]
    if plan.type == "unsupported":
        return "this isn't a question about the repository's contributors or code"
    if plan.type == "topical":
        detail = f'looking for work on "{plan.topic_text}"'
    elif plan.person or plan.component:
        named = [f"{plan.person}" if plan.person else "", f'the "{plan.component}" component' if plan.component else ""]
        detail = "looking up " + _join([n for n in named if n])
    else:
        detail = "looking at the whole repository"
    if plan.time_range:
        detail += f" ({plan.time_range})"
    return detail


def _describe_found(update: PipelineState) -> str:
    found = []
    for key, word, plural in (("commit_hits", "commit", None), ("pr_hits", "pull request", None),
                              ("experts", "expert", None), ("contributors", "contributor", None)):
        if key in update:
            found.append(_count(len(update[key]), word, plural))
    if "profile" in update:
        profile = update["profile"]
        found.append(f"{profile.contributor.display_name}'s activity" if profile else "no matching person")
    text = "found " + _join(found) if found else "nothing to look up"
    if update.get("period"):  # a time limit: "from 2026-05-12 to today: found 2 commits, ..."
        text = f"from {update['period']}: {text}"
    if update.get("earlier_commit_hits"):
        text += f", plus {_count(len(update['earlier_commit_hits']), 'earlier match', 'earlier matches')}"
    return text


def describe_step(node: str, update: PipelineState, state: PipelineState) -> tuple[str, str]:
    """(label, detail) for a finished node. `state` already includes `update`."""
    if node == "understand":
        if "asked" in update:
            return "Understood your follow-up", f'read as "{update["question"]}"'
        return "Read the chat so far", "the question stands on its own"
    if node == "classify":
        return "Understood your question", _describe_plan(state)
    if node == "retrieve_topical":
        return "Searched commits and pull requests by meaning", _describe_found(update)
    if node == "retrieve_structural":
        return "Looked up the contribution graph", _describe_found(update)
    if node == "retrieve_by_query":
        result = update.get("cypher")
        if result is None or not result.ok:
            return "Queried the contribution graph", "the query couldn't be run"
        found = f"found {_count(len(result.rows), 'row')}" if result.rows else "found no rows"
        return "Queried the contribution graph", found
    if node == "assemble":
        context = update["context"]
        detail = f"{_count(len(context.citations), 'fact')}, each with a source"
        if context.omitted:
            detail += " (some results left out for length)"
        return "Gathered the evidence", detail
    if node == "generate":
        answer = update["answer"]
        if not state["context"].citations:
            query = state.get("cypher")
            if query is not None and query.ok:  # a query that found nothing has still answered
                return "Wrote the answer", "explains what the query looked for"
            return "Prepared the answer", "nothing was found to cite"
        return "Wrote the answer", f"cites {_count(len(answer.citations), 'source')}"
    if node in ("unsupported", "query_failed"):
        return "Prepared a reply", ""
    return node, ""


def next_step(node: str, state: PipelineState) -> str | None:
    """Label of the node that runs after `node`, or None when the pipeline is finished."""
    if node == "understand":
        return FIRST_STEP
    if node == "classify":
        return NEXT_LABEL[route_after_classify(state)]
    if node in ("retrieve_topical", "retrieve_structural"):
        return NEXT_LABEL["assemble"]
    if node == "retrieve_by_query":
        return NEXT_LABEL[route_after_query(state)]
    if node == "assemble":
        return NEXT_LABEL["generate"]
    return None


def _text(content: Any) -> str:
    """A streamed chunk's text: a string, or a list of content blocks from some providers."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return ""


def stream_question(question: str, llm: BaseChatModel | None = None, *,
                    history: Sequence[Turn] = (), scope=None) -> Iterator[dict[str, Any]]:
    """Answer `question`, yielding a step event as each pipeline step finishes, then a done event.

    `history` is the chat before this question, as for answer_question(). Without it, the
    follow-up step does nothing and reports no event.
    """
    llm = llm or get_chat_model()
    after = f", after {_count(len(history), 'earlier message')}" if history else ""
    log.info('=== Question: "%s" (model: %s, streamed%s)', question,
             getattr(llm, "model_name", None) or type(llm).__name__, after)
    yield {"type": "start", "next": FOLLOW_UP_STEP if history else FIRST_STEP}

    state: PipelineState = {"question": question, "history": list(history)}
    started = last = time.perf_counter()
    for mode, data in build_pipeline(llm, scope).stream(dict(state), stream_mode=["updates", "messages"]):
        if mode == "messages":
            message, meta = data
            text = _text(message.content)
            if text and meta.get("langgraph_node") == ANSWER_STEP:
                yield {"type": "token", "text": text}
            continue
        for node, update in data.items():
            update = update or {}
            for key, value in update.items():
                # Each step returns only its own lookups; the pipeline adds them up, and so must we.
                state[key] = state.get(key, []) + value if key == "tool_calls" else value
            if node == "understand" and not history:
                continue  # a first question: nothing was done
            now = time.perf_counter()
            label, detail = describe_step(node, update, state)
            # The step's own lookups, and for classify why the question took its route, so the chat
            # can show them while the answer streams in, before the evidence pack arrives with it.
            event = {"type": "step", "step": node, "label": label, "detail": detail,
                     "seconds": round(now - last, 1), "next": next_step(node, state),
                     "lookups": [call.model_dump(mode="json") for call in update.get("tool_calls", [])]}
            plan = update.get("plan") if node == "classify" else None
            if plan is not None and plan.reason:
                event["reason"] = plan.reason
            yield event
            last = now
            if node == "understand" and "asked" in update:
                # How the follow-up was read, so the chat can show it while the answer streams in.
                yield {"type": "understood", "question": update["question"]}
            if node == "assemble":
                citations = update["context"].citations
                yield {"type": "citations",
                       "citations": {tag: c.model_dump(mode="json") for tag, c in citations.items()}}
    log.info("=== Done in %.1fs", time.perf_counter() - started)
    yield {"type": "done", "state": state}
