"""A model call that gets no answer is reported, not answered around.

An expired key, an account out of credit or a dropped network used to look like a question
the app could not handle: the classifier called it "unsupported", the answer step apologised.
"""

from datetime import date

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from app import api
from app.llm.context_assembly import AssembledContext, Citation
from app.llm.llm_output_schemas import QueryPlan
from app.llm.llm_provider import FakeChatModel, ModelUnavailable, raise_if_unavailable
from app.llm.prompts.answer_generation import generate_answer
from app.llm.prompts.cypher_writer import write_cypher
from app.llm.prompts.followup_rewriter import Turn, rewrite_followup
from app.llm.prompts.user_query_classifier import classify_question

REQUEST = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")


def status_error(code: int) -> openai.APIStatusError:
    """The error the OpenAI client raises when the provider answers with this HTTP status."""
    kind = {401: openai.AuthenticationError, 403: openai.PermissionDeniedError,
            404: openai.NotFoundError, 429: openai.RateLimitError}.get(code)
    kind = kind or (openai.InternalServerError if code >= 500 else openai.APIStatusError)
    return kind(f"HTTP {code}", response=httpx.Response(code, request=REQUEST), body=None)


def failing(error: Exception) -> FakeChatModel:
    """A model whose every call fails with `error`, the way the real client would."""
    class Failing(FakeChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.received.append(list(messages))
            raise error

    return Failing(responses=["never used"])


# --- What each failure says ---------------------------------------------------------------

@pytest.mark.parametrize("error, says", [
    (openai.APIConnectionError(request=REQUEST), "could not be reached"),
    (openai.APITimeoutError(request=REQUEST), "could not be reached"),
    (status_error(401), "refused the API key (401). Check LLM_API_KEY"),
    (status_error(402), "out of credit (402)"),
    (status_error(403), "refused the request (403)"),
    (status_error(404), "not found (404). Check CHAT_MODEL"),
    (status_error(429), "limiting requests (429)"),
    (status_error(503), "provider failed (503)"),
    (status_error(400), "rejected the request (400)"),
])
def test_each_failed_call_says_what_happened_and_what_to_do(error, says):
    with pytest.raises(ModelUnavailable, match=says.replace("(", r"\(").replace(")", r"\)")):
        raise_if_unavailable(error)


@pytest.mark.parametrize("error", [ValueError("not json"), RuntimeError("no scripted responses left")])
def test_an_answer_that_could_not_be_read_is_not_a_failed_call(error):
    assert raise_if_unavailable(error) is None  # the step's own fallback still applies


# --- Every model step reports it --------------------------------------------------------

def test_the_classifier_reports_a_failed_call_instead_of_calling_it_unsupported():
    with pytest.raises(ModelUnavailable, match="401"):
        classify_question("Who knows the caching logic?", failing(status_error(401)))


def test_an_unreadable_classification_is_still_unsupported():
    assert classify_question("Who knows caching?", FakeChatModel(responses=["not json"])) \
        == QueryPlan(type="unsupported")


def test_the_follow_up_rewrite_reports_a_failed_call():
    history = [Turn("user", "Who knows caching?"), Turn("assistant", "Ada does.")]
    with pytest.raises(ModelUnavailable, match="could not be reached"):
        rewrite_followup("What about in 2021?", history, failing(openai.APIConnectionError(request=REQUEST)))


def test_the_query_writer_reports_a_failed_call():
    with pytest.raises(ModelUnavailable, match="402"):
        write_cypher("Who reviewed the most?", failing(status_error(402)), today=date(2026, 12, 3))


def test_the_answer_step_reports_a_failed_call_instead_of_apologising():
    ada = Citation(label="Contributor1", kind="contributor", ref_id="c-ada", title="Ada Park")
    context = AssembledContext(text="[Contributor1] Ada Park: 12 commits to cache.",
                               citations={"Contributor1": ada})

    with pytest.raises(ModelUnavailable, match="429"):
        generate_answer("Who knows cache?", context, failing(status_error(429)))


# --- What the app shows -------------------------------------------------------------------

def test_the_chat_says_why_the_model_failed(monkeypatch):
    monkeypatch.setattr(api, "chat_model", lambda: failing(status_error(402)))

    res = TestClient(api.app).post("/chat", json={"question": "Who knows caching?", "history": []})

    assert res.status_code == 503
    assert "out of credit (402)" in res.json()["detail"]


def test_the_streamed_chat_says_why_the_model_failed(monkeypatch):
    monkeypatch.setattr(api, "chat_model", lambda: failing(status_error(401)))

    res = TestClient(api.app).post("/chat/stream", json={"question": "Who knows caching?", "history": []})

    last = res.text.strip().splitlines()[-1]
    assert '"type": "error"' in last
    assert "refused the API key (401)" in last
