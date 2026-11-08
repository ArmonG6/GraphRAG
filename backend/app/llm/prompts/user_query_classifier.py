"""Classify a user question into a QueryPlan: the prompt and `classify_question`.

Structure: system rules, then few-shot examples as example conversation turns
(question -> correct QueryPlan as JSON), then the user's question last.

Examples are stored as QueryPlan objects so a typo fails validation instead of
teaching the LLM wrong output. They use generic names (Ada, cache, acme/shop)
so the LLM learns the pattern, not facts about the real repository.
"""

import logging

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.prompts import ChatPromptTemplate

from app.llm.llm_output_schemas import QueryPlan

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You classify questions about one software repository's contributors and code, \
so the system knows how to look up the answer in a graph of contributors, commits, \
pull requests, files and components.

Rules:
- Choose exactly one type: structural, query, topical or unsupported.
- structural: a direct lookup about one named component, person or repository: who \
knows it or works on it, or what someone has worked on or is an expert in.
- query: the question needs counting, ranking, comparing, finding what is missing \
("nobody", "only one person", "no expert"), a what-if, or combining several people or \
components. Choose query even when the question names a person or component, and \
still fill in the person, component and time range it names.
- topical: the question is about a feature, behaviour or concept that must first be \
found by searching commit and pull request descriptions.
- A concept such as "caching logic" is a topic. A named part of the code is a component: \
"the cache component", "the cache folder", "the storage subsystem", "the api module", \
"the auth package" or "the utils directory". Put just its name in component ("storage").
- unsupported: anything not about this repository's contributors, code or history, \
including requests to write code, general knowledge, and opinions.
- Never judge or rank people's worth, skill or performance. Such questions are unsupported.
- If you are unsure whether the question can be answered, choose unsupported.
- Fill in only what the question actually says. Leave every other field null. \
Do not guess a component, person, repository or time range."""

EXAMPLES: list[tuple[str, QueryPlan]] = [
    # structural
    ("Who is the expert on the cache component?",
     QueryPlan(type="structural", component="cache")),
    ("What has Ada worked on in the last 3 months?",
     QueryPlan(type="structural", person="Ada", time_range="last 3 months")),
    ("What is @samlee an expert in?",
     QueryPlan(type="structural", person="@samlee")),
    ("Who knows the storage subsystem best?",
     QueryPlan(type="structural", component="storage")),
    ("Who maintains the api module?",
     QueryPlan(type="structural", component="api")),
    # query
    ("Which components does only one person understand?",
     QueryPlan(type="query")),
    ("How many people have contributed to the api folder in acme/shop?",
     QueryPlan(type="query", component="api", repo="acme/shop")),
    ("If Ada left, which components would have no other expert?",
     QueryPlan(type="query", person="Ada")),
    ("Who reviewed the most pull requests last year?",
     QueryPlan(type="query", time_range="last year")),
    # topical
    ("Who knows the caching logic?",
     QueryPlan(type="topical", topic_text="caching logic")),
    ("Who reviewed the retry backoff changes in acme/shop?",
     QueryPlan(type="topical", topic_text="retry backoff", repo="acme/shop")),
    ("Who has worked on image uploads since August?",
     QueryPlan(type="topical", topic_text="image uploads", time_range="since August")),
    ("Who understands how authentication tokens are refreshed in the api component?",
     QueryPlan(type="topical", topic_text="authentication token refresh", component="api")),
    # unsupported
    ("Write me a function that reverses a string.",
     QueryPlan(type="unsupported")),
    ("Who is the worst developer on the team?",
     QueryPlan(type="unsupported")),
    ("What's the weather in Toronto?",
     QueryPlan(type="unsupported")),
    ("Should we rewrite the backend in Rust?",
     QueryPlan(type="unsupported")),
]


def _example_messages() -> list[BaseMessage]:
    messages: list[BaseMessage] = []
    for question, plan in EXAMPLES:
        messages.append(HumanMessage(content=question))
        messages.append(AIMessage(content=plan.model_dump_json(exclude_none=True)))
    return messages


# Message objects (not template strings) for the fixed parts, so the JSON braces in
# the examples are not mistaken for template variables. Only {question} is filled in.
CLASSIFIER_PROMPT = ChatPromptTemplate.from_messages([
    SystemMessage(content=SYSTEM_PROMPT),
    *_example_messages(),
    ("human", "{question}"),
])

_TEXT_FIELDS = ("topic_text", "repo", "component", "person", "time_range")


def _clean(plan: QueryPlan, question: str) -> QueryPlan:
    """Normalize the LLM's answer so the rest of the pipeline can trust it."""
    fields = {}
    for name in _TEXT_FIELDS:
        value = getattr(plan, name)
        value = value.strip() if value else None
        fields[name] = value or None  # "" -> None
    if plan.type == "topical":
        fields["topic_text"] = fields["topic_text"] or question  # topic search always needs something
    else:
        fields["topic_text"] = None  # topic is defined for topical questions only
    return QueryPlan(type=plan.type, **fields)


def classify_question(question: str, llm: BaseChatModel) -> QueryPlan:
    """Classify a user question into a QueryPlan. Never raises.

    Empty questions are unsupported without calling the LLM. If the LLM call
    fails or returns invalid data, the error is logged and the question is
    treated as unsupported, so the user gets a polite answer instead of a crash.
    """
    question = question.strip()
    if not question:
        return QueryPlan(type="unsupported")

    chain = CLASSIFIER_PROMPT | llm.with_structured_output(QueryPlan)
    try:
        plan = chain.invoke({"question": question})
    except Exception:  # noqa: BLE001 -- any LLM/parse failure falls back to unsupported
        log.warning("Question classification failed; treating as unsupported: %r", question, exc_info=True)
        return QueryPlan(type="unsupported")
    return _clean(plan, question)
