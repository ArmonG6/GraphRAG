"""Outputs of the LLM steps.

QueryPlan is structured output the LLM returns directly: with
`llm.with_structured_output(QueryPlan)` its docstring and field descriptions
are sent to the LLM as instructions, so they are written for it.

AnswerResult is built by our code around the LLM's free-text answer; the LLM
never sees it.
"""

from typing import Literal

from pydantic import BaseModel, Field, computed_field, model_validator

from app.llm.context_assembly import Citation, PathEdge, PathNode

QueryType = Literal["structural", "query", "topical", "unsupported"]


class QueryPlan(BaseModel):
    """How to answer a question about a repository's contributors and code.

    Fill in only what the question actually says; leave every other field null.
    """

    reason: str | None = Field(default=None, description=(
        "One short sentence: what the question asks, and so how to look it up. E.g. 'Asks who knows a "
        "concept, so search commit and pull request summaries for it by meaning.' or 'Asks about the "
        "weather, not about this repository.' Describe the question; never judge people."
    ))
    type: QueryType = Field(description=(
        "structural: a direct lookup about one named component, person or repo: who knows it or works "
        "on it, or what someone has worked on or is an expert in. E.g. 'Who is the expert on the cache "
        "component?', 'What does Ada work on?'. "
        "query: needs counting, ranking, comparing, finding what is missing ('nobody', 'only one person'), "
        "a what-if, or combining several people or components, even when it names one. E.g. 'Which "
        "components does only one person understand?', 'Who reviewed the most pull requests?', "
        "'If Ada left, which components would have no other expert?'. "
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
        "Null if none is named. A concept like 'caching logic' is a topic, not a component, and a single file "
        "('the README', 'src/server.go') is not a component either."
    ))
    person: str | None = Field(default=None, description=(
        "Person named in the question, as written (name or GitHub login). Null if no person is named."
    ))
    time_range: str | None = Field(default=None, description=(
        "Time limit stated in the question, written in one of these forms: 'last N days/weeks/months/years', "
        "'this week/month/year', 'today', 'yesterday', 'since <point>', 'since last week/month/year', "
        "'after <point>', 'before <point>', 'in <point>' or 'between <point> and <point>'. A point is a "
        "year (2024), a month with or without a year (March 2024, August) or a date (2024-03-15). "
        "Rewrite other wordings into these forms: 'over the past half year' -> 'last 6 months', "
        "'the past quarter' -> 'last 3 months', 'Q3 2025' -> 'between July 2025 and September 2025', "
        "'so far this year' -> 'this year'. Never turn a relative limit into dates: 'last year' stays "
        "'last year'. Keep a vague limit as written ('recently', 'lately'). "
        "Null if the question has no time limit."
    ))


class PersonReason(BaseModel):
    """One line of an answer's "Why these people" note: a person it names, and the evidence for them."""

    name: str = Field(description="The person as the note names them.")
    contributor_id: str | None = Field(default=None, description="From the line's [Contributor] tag, if it has one.")
    reason: str = Field(description="The evidence, with its citation tags, e.g. '3 of the matching commits [Commit1].'")


class AnswerResult(BaseModel):
    """The final answer to a question, with its citations checked.

    `text` keeps the LLM's inline tags ([Contributor1], [Commit2], ...). Every
    tag found in the text ends up in exactly one of `citations` (it exists in
    the context's lookup table) or `invalid_tags` (it does not: the LLM made it up).
    """

    text: str = Field(description="The answer as written by the LLM, inline tags included.")
    citations: list[Citation] = Field(
        default_factory=list,
        description="Valid tags cited in the text, in order of first appearance, each mapped to its real ID.",
    )
    invalid_tags: list[str] = Field(
        default_factory=list,
        description="Tags cited in the text that were not in the context, in order of first appearance.",
    )
    people: list[PersonReason] = Field(
        default_factory=list,
        description='The "Why these people" note, split off the end of the answer. Its tags are checked with the rest.',
    )
    nodes: list[PathNode] = Field(default_factory=list, description="Graph-explorer path the LLM saw (from context assembly).")
    edges: list[PathEdge] = Field(default_factory=list)

    @computed_field
    @property
    def grounded(self) -> bool:
        """True when the answer cites at least one real source and invents none."""
        return bool(self.citations) and not self.invalid_tags

    @model_validator(mode="after")
    def _tags_are_unique_and_disjoint(self) -> "AnswerResult":
        labels = [c.label for c in self.citations]
        if len(labels) != len(set(labels)) or len(self.invalid_tags) != len(set(self.invalid_tags)):
            raise ValueError("citations and invalid_tags must not contain duplicates")
        if set(labels) & set(self.invalid_tags):
            raise ValueError("a tag cannot be both a valid citation and invalid")
        return self
