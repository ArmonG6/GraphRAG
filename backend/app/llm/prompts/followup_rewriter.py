"""Rewrite a follow-up question so it makes sense without the conversation before it.

"What else have they worked on?" can't be looked up: the classifier and the lookups need
the name or topic "they" stands for. This step gives the LLM the last few turns of the
chat and the new question, and gets back a standalone question ("What else has Ada Park
worked on besides the cache component?"), which the rest of the pipeline then answers
like any first question. This is the usual "condense question" step of a RAG chatbot.

Structure: system rules, then example conversations with their rewritten question as
earlier chat turns, then the real conversation and question. The examples use generic
names (Ada, cache) so the LLM learns the pattern, not facts about the real repository.

Old answers are shown without their tags ([Contributor1] ...): tags are numbered afresh
for each question, so they mean nothing outside the answer they were written for.
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.llm.context_assembly import TAG_PATTERN
from app.llm.llm_provider import raise_if_unavailable

log = logging.getLogger(__name__)

MAX_TURNS = 6          # the last 3 questions and their answers
MAX_TURN_CHARS = 800   # a long answer is cut to its start, which is where the names are


@dataclass(frozen=True)
class Turn:
    """One earlier message in the chat: a question from the user or an answer."""

    role: Literal["user", "assistant"]
    content: str


class StandaloneQuestion(BaseModel):
    """The new question, rewritten to make sense on its own."""

    # Decided first, and enforced in code: asked only to rewrite, the model sometimes "helps" a
    # new question by adding the previous one's topic and time limit, when an earlier answer
    # happened to mention what it asks about. A yes/no judgement is much steadier than restraint.
    points_back: bool = Field(
        default=True,
        description="True if the new question has a word that only makes sense with the conversation "
                    '("they", "it", "those", "that component", "the same", "what else", "what about ...?", '
                    '"and last year?"). False if it names everything it asks about, even when an earlier '
                    'answer mentioned that subject. A "them" or "they" that means something the new question '
                    'itself names ("how many pull requests were merged, and who opened them?") does not point '
                    "back.",
    )
    question: str = Field(description="The question with every reference to the conversation spelled out.")


SYSTEM_PROMPT = """\
You help a chat assistant that answers questions about one software repository's \
contributors and code. Each question is looked up on its own, so a follow-up such as \
"What else have they worked on?" can't be answered until it says who "they" are.

You get the conversation so far and a new question. Rewrite the new question so it \
makes sense without the conversation.

Rules:
- First decide whether the new question points back to the conversation: does it use a \
word that only makes sense with it ("they", "it", "those", "that component", "the same", \
"what else", "what about ...?", "and last year?")? Naming a subject that an earlier answer \
happened to mention is not pointing back. Nor is a word that means something the new \
question names itself: in "How many pull requests were merged, and who opened them?", \
"them" is those pull requests, not anything in the conversation. Set points_back to match. \
If it doesn't point back, return it exactly as written.
- Replace every word that points back to the conversation ("they", "them", "that \
component", "those", "the same", "and last year?") with the person, component, topic \
or time it means. Name people as the conversation names them. Change nothing else: never \
add a topic, person or time limit the new question doesn't point back to.
- When the new question points to a list in an answer ("those", "which of them"), say \
what the list is, e.g. "the components that only one person understands", instead of \
copying its items.
- Use only names, topics and times from the conversation or the new question. Never \
add facts from the answers that the user did not ask about, and never answer the question.
- Keep the user's own wording and meaning where you can. Keep it one question.
- If the new question already makes sense on its own, or starts a new subject, return \
it exactly as written.
- Do not assume anyone's pronouns or gender. Use names."""

EXAMPLES: list[tuple[list[Turn], str, str]] = [
    (
        [Turn("user", "Who is the expert on the cache component?"),
         Turn("assistant", "Ada Park is the expert on the cache component, with an expertise score of 0.92 "
                           "from 3 commits.")],
        "What else have they worked on?",
        "What else has Ada Park worked on besides the cache component?",
    ),
    (
        [Turn("user", "Who reviewed the most pull requests?"),
         Turn("assistant", "Sam Lee reviewed the most pull requests (31), followed by Ada Park (12).")],
        "And in the last 6 months?",
        "Who reviewed the most pull requests in the last 6 months?",
    ),
    (
        [Turn("user", "Which components does only one person understand?"),
         Turn("assistant", "Four components have a single expert: cache (Ada Park), billing (Ada Park), "
                           "api (Sam Lee) and search (Sam Lee).")],
        "Which of those did Ada change most recently?",
        "Of the components that only one person understands, which did Ada Park change most recently?",
    ),
    (
        [Turn("user", "Who knows the caching logic?"),
         Turn("assistant", "Ada Park knows the caching logic best: they added the in-memory LRU cache.")],
        "What about the api component?",
        "Who knows the api component?",
    ),
    (
        [Turn("user", "Who is the expert on the cache component?"),
         Turn("assistant", "Ada Park is the expert on the cache component.")],
        "Who reviewed the most pull requests last year?",
        "Who reviewed the most pull requests last year?",
    ),
    (
        # named in passing in the answer, but asked about on its own: the earlier topic and
        # year must not be added
        [Turn("user", "Who worked on the caching logic in 2022?"),
         Turn("assistant", "In 2022, Ada Park added the in-memory LRU cache, and Sam Lee fixed the retry "
                           "backoff in the api client.")],
        "Who reviewed the retry backoff work?",
        "Who reviewed the retry backoff work?",
    ),
    (
        # "them" is the pull requests this question names, not the earlier conversation: its
        # topic and year must not be added (it happened in a real chat)
        [Turn("user", "Who worked on the caching logic in 2021?"),
         Turn("assistant", "In 2021, Ada Park added the in-memory LRU cache, and Sam Lee reviewed it.")],
        "How many pull requests were merged, and who opened them?",
        "How many pull requests were merged, and who opened them?",
    ),
]

# A tag, or several in one bracket: "[Contributor1]", "[Commit2, File3]". Also eats the
# space before it, so "Ada Park [Contributor1]." becomes "Ada Park.".
_TAGS_RE = re.compile(rf"\s*\[\s*{TAG_PATTERN}(?:\s*[,;]\s*{TAG_PATTERN})*\s*\]", re.IGNORECASE)
_SPACES_RE = re.compile(r"[ \t]{2,}")


def strip_tags(text: str) -> str:
    """An answer without its citation tags. Other brackets, like "dependabot[bot]", stay."""
    return _SPACES_RE.sub(" ", _TAGS_RE.sub("", text)).strip()


def _shorten(text: str) -> str:
    if len(text) <= MAX_TURN_CHARS:
        return text
    return text[:MAX_TURN_CHARS].rstrip() + " …"


def recent_turns(history: Sequence[Turn]) -> list[Turn]:
    """The turns the LLM sees: the last MAX_TURNS, without tags or empty messages, long ones cut."""
    turns = [Turn(t.role, _shorten(strip_tags(t.content))) for t in history[-MAX_TURNS:]]
    return [t for t in turns if t.content]


def render_conversation(turns: Sequence[Turn], question: str) -> str:
    """The text the LLM reads: the conversation so far, then the new question."""
    lines = [f"{'User' if t.role == 'user' else 'Assistant'}: {t.content}" for t in turns]
    return "Conversation so far:\n" + "\n".join(lines) + f"\n\nNew question: {question}"


def _example_messages() -> list[BaseMessage]:
    messages: list[BaseMessage] = []
    for turns, question, rewritten in EXAMPLES:
        messages.append(HumanMessage(content=render_conversation(turns, question)))
        reply = StandaloneQuestion(points_back=question != rewritten, question=rewritten)
        messages.append(AIMessage(content=reply.model_dump_json()))
    return messages


def build_messages(question: str, turns: Sequence[Turn]) -> list[BaseMessage]:
    """The prompt: rules, the examples, then this conversation and question."""
    return [SystemMessage(content=SYSTEM_PROMPT), *_example_messages(),
            HumanMessage(content=render_conversation(turns, question))]


def rewrite_followup(question: str, history: Sequence[Turn], llm: BaseChatModel) -> str:
    """`question` rewritten to stand on its own, using the chat so far.

    With no earlier turns (the first question of a chat) the LLM is not called and the
    question comes back as it is. So it does when the LLM judges that the question doesn't
    point back to the conversation, whatever rewrite it wrote. If the LLM's answer cannot be
    read, or is empty, the question also comes back as it is: the answer is then no worse
    than without the history. A call that fails outright raises ModelUnavailable.
    """
    question = question.strip()
    turns = recent_turns(history)
    if not question or not turns:
        return question

    try:
        result = llm.with_structured_output(StandaloneQuestion).invoke(build_messages(question, turns))
    except Exception as error:  # noqa: BLE001 -- an unreadable answer keeps the question as asked
        raise_if_unavailable(error)
        log.warning("Rewriting the follow-up failed; using it as asked: %r", question, exc_info=True)
        return question
    if not result.points_back:
        return question
    return result.question.strip() or question
