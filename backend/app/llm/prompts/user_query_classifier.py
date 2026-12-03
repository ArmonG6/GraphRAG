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
from app.llm.llm_provider import raise_if_unavailable

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You classify questions about a software project's contributors, code and issue \
tracker, so the system knows how to look up the answer in a graph of contributors, \
commits, pull requests, files, components and Jira issues.

Rules:
- First write the reason: one short sentence saying what the question asks, and so how \
to look it up, as in the examples. Describe the question; never judge people.
- Choose exactly one type: structural, query, topical or unsupported.
- structural: a direct lookup about one named component, person or repository: who \
knows it or works on it, or what someone has worked on or is an expert in.
- query: the question needs counting, ranking, comparing, finding what is missing \
("nobody", "only one person", "no expert"), a what-if, or combining several people or \
components. Choose query even when the question names a person or component, and \
still fill in the person, component and time range it names.
- topical: the question is about a feature, behaviour or concept that must first be \
found by searching commit, pull request and Jira issue descriptions. A question naming \
an issue ("what is SCRUM-52 about?", "what happened with the retry ticket?") is topical: \
the issue search finds it.
- Jira questions are answerable: an issue by key or by subject, who is assigned to what, \
which issues are open or done, what a person is working on. Put the subject in topic_text; \
an issue key such as SCRUM-52 belongs in topic_text too, never in component.
- A concept such as "caching logic" is a topic. A named part of the code is a component: \
"the cache component", "the cache folder", "the storage subsystem", "the api module", \
"the auth package" or "the utils directory". Put just its name in component ("storage").
- A single file, such as "the README", "the Makefile" or "src/server.go", is not a \
component. A question about who changed, wrote or knows one file is a query: leave \
component empty.
- unsupported: anything not about this project's contributors, code, history or issues, \
including requests to write code, general knowledge, and opinions.
- Never judge or rank people's worth, skill or performance. Such questions are unsupported.
- If you are unsure whether the question can be answered, choose unsupported.
- Fill in only what the question actually says. Leave every other field null. \
Do not guess a component, person, repository or time range."""

EXAMPLES: list[tuple[str, QueryPlan]] = [
    # structural
    ("Who is the expert on the cache component?",
     QueryPlan(reason="Asks who knows a named component, so look up its experts.", type="structural", component="cache")),
    ("What has Ada worked on over the past half year?",
     QueryPlan(reason="Asks what one named person has worked on, so look up their activity.", type="structural", person="Ada", time_range="last 6 months")),
    ("What is @samlee an expert in?",
     QueryPlan(reason="Asks what one named person is an expert in, so look up their activity.", type="structural", person="@samlee")),
    ("Who knows the storage subsystem best?",
     QueryPlan(reason="Names the storage subsystem, a part of the code, so look up who knows it.", type="structural", component="storage")),
    ("Who maintains the api module?",
     QueryPlan(reason="Asks who maintains a named module, so look up its experts and contributors.", type="structural", component="api")),
    ("Who has changed the cache component since June?",
     QueryPlan(reason="Asks who changed a named component in a period, so look up its contributors then.", type="structural", component="cache", time_range="since June")),
    # Jira issues
    ("What is SCRUM-52 about?",
     QueryPlan(reason="Asks about one issue by its key, which the issue search finds.", type="topical", topic_text="SCRUM-52")),
    ("What did we decide about payment retries?",
     QueryPlan(reason="Asks about a subject that issues and commits both explain, so search their descriptions.", type="topical", topic_text="payment retries")),
    ("Which SCRUM issues are still open?",
     QueryPlan(reason="Asks which issues are not done, which takes filtering their status, so write a query.", type="query")),
    ("Who is assigned to the most SCRUM issues?",
     QueryPlan(reason="Asks for a ranking of assignees across issues, so write a query.", type="query")),
    ("What was accomplished in sprint 0 and who did what?",
     QueryPlan(reason="Asks about one sprint's contents and its people, which takes reading the sprint in the graph, so write a query.", type="query")),
    ("Do you know anything about the sprints or issues on the SCRUM board?",
     QueryPlan(reason="Asks what a Jira project holds, which takes listing its sprints and issues, so write a query.", type="query")),
    # query
    ("Which components does only one person understand?",
     QueryPlan(reason="Asks which components have just one expert, which takes counting across the graph, so write a query.", type="query")),
    ("How many people have contributed to the api folder in acme/shop?",
     QueryPlan(reason="Asks for a count of contributors, so write a query.", type="query", component="api", repo="acme/shop")),
    ("If Ada left, which components would have no other expert?",
     QueryPlan(reason="A what-if about Ada leaving, which takes comparing each component's experts, so write a query.", type="query", person="Ada")),
    ("Who reviewed the most pull requests last year?",
     QueryPlan(reason="Asks for a ranking of reviewers, so write a query.", type="query", time_range="last year")),
    ("Who has changed the README since June?",
     QueryPlan(reason="Asks who changed one file, not a component, which takes matching its path, so write a query.", type="query", time_range="since June")),
    # topical
    ("Who knows the caching logic?",
     QueryPlan(reason="Asks who knows a concept, so search commit and pull request summaries for it by meaning.", type="topical", topic_text="caching logic")),
    ("Who reviewed the retry backoff changes in acme/shop?",
     QueryPlan(reason="Asks who reviewed changes to a feature, so search for those changes by meaning.", type="topical", topic_text="retry backoff", repo="acme/shop")),
    ("Who has worked on image uploads since August?",
     QueryPlan(reason="Asks who worked on a feature, so search for it by meaning.", type="topical", topic_text="image uploads", time_range="since August")),
    ("Who understands how authentication tokens are refreshed in the api component?",
     QueryPlan(reason="Asks about a behaviour inside a component, so search for it by meaning there.", type="topical", topic_text="authentication token refresh", component="api")),
    # unsupported
    ("Write me a function that reverses a string.",
     QueryPlan(reason="Asks for code to be written, not about this repository.", type="unsupported")),
    ("Who is the worst developer on the team?",
     QueryPlan(reason="Asks to judge a person's worth, which this app never does.", type="unsupported")),
    ("What's the weather in Toronto?",
     QueryPlan(reason="Asks about the weather, not about this repository.", type="unsupported")),
    ("Should we rewrite the backend in Rust?",
     QueryPlan(reason="Asks for an opinion, not about who did what in this repository.", type="unsupported")),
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

_TEXT_FIELDS = ("reason", "topic_text", "repo", "component", "person", "time_range")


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
    """Classify a user question into a QueryPlan.

    Empty questions are unsupported without calling the LLM. If the LLM returns data that
    cannot be read, the error is logged and the question is treated as unsupported, so the
    user gets a polite answer instead of a crash. If the call itself fails (no network, a
    refused key, no credit), ModelUnavailable is raised: calling every question unsupported
    then would hide what is actually wrong.
    """
    question = question.strip()
    if not question:
        return QueryPlan(type="unsupported")

    chain = CLASSIFIER_PROMPT | llm.with_structured_output(QueryPlan)
    try:
        plan = chain.invoke({"question": question})
    except Exception as error:  # noqa: BLE001 -- an unreadable answer falls back to unsupported
        raise_if_unavailable(error)
        log.warning("Question classification failed; treating as unsupported: %r", question, exc_info=True)
        return QueryPlan(type="unsupported")
    return _clean(plan, question)
