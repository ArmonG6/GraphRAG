"""Structured outputs the LLM must return.

With `llm.with_structured_output(Model)`, the class docstring and every field
description are sent to the LLM as instructions, so they are written for it.
"""

from typing import Literal

from pydantic import BaseModel, Field

QueryType = Literal["structural", "topical", "unsupported"]


class QueryPlan(BaseModel):
    """How to answer a question about a repository's contributors and code.

    Fill in only what the question actually says; leave every other field null.
    """

    type: QueryType = Field(description=(
        "structural: answerable by following graph relationships from a named component, person or repo, "
        "or by counting/aggregating them. E.g. 'Who is the expert on the cache component?', "
        "'What does Ada work on?', 'Which components does only one person understand?'. "
        "topical: about a feature, behaviour or concept that must be found by searching commit and PR "
        "descriptions first. E.g. 'Who knows the caching logic?', 'Who worked on retries?'. "
        "unsupported: not about this repository's contributors, code or history, or asks for opinions "
        "or judgments of people. E.g. 'What is the weather?', 'Write me a function', "
        "'Who is the worst developer?'. If unsure whether a question can be answered, choose unsupported."
    ))
    topic_text: str | None = Field(default=None, description=(
        "For topical questions only: the concept to search for, as a short phrase without filler words, "
        "e.g. 'caching logic' or 'retry backoff'. Null for other types."
    ))
    repo: str | None = Field(default=None, description=(
        "Repository named in the question, as 'owner/repo' if given that way, otherwise as written. "
        "Null if no repository is named."
    ))
    component: str | None = Field(default=None, description=(
        "Component (top-level folder) named in the question, e.g. 'cache' or 'api'. "
        "Null if none is named. A concept like 'caching logic' is a topic, not a component."
    ))
    person: str | None = Field(default=None, description=(
        "Person named in the question, as written (name or GitHub login). Null if no person is named."
    ))
    time_range: str | None = Field(default=None, description=(
        "Time limit stated in the question, as written, e.g. 'last 6 months' or 'since August'. "
        "Null if the question has no time limit."
    ))
