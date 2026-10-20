import math
import os

import pytest
import requests

from app.config import load_local_env
from app.llm.embedding_provider import (
    APP_TITLE,
    DEFAULT_DIMENSIONS,
    DEFAULT_MODEL,
    OPENROUTER_EMBEDDINGS_URL,
    EmbeddingError,
    FakeEmbedder,
    OpenRouterEmbedder,
    get_embedder,
)

SECRET = "sk-or-test-not-a-real-key"


# --- A pretend HTTP layer: records requests, replays scripted responses ---------------

class FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code, self._body, self.text = status_code, body, text

    def json(self):
        return self._body


def ok(texts, dims, reverse=False, cost=0.001):
    """A successful OpenRouter-style body: vector i is filled with float(i)."""
    data = [{"object": "embedding", "index": i, "embedding": [float(i)] * dims} for i in range(len(texts))]
    if reverse:
        data.reverse()
    return FakeResponse(200, {"object": "list", "data": data, "model": "m",
                              "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts), "cost": cost}})


class FakePost:
    def __init__(self, *scripted):
        self.scripted = list(scripted)  # FakeResponse, exception, or callable(payload) -> FakeResponse
        self.calls = []

    def __call__(self, url, json, headers, timeout):
        self.calls.append({"url": url, "json": json, "headers": headers})
        item = self.scripted.pop(0) if self.scripted else (lambda p: ok(p["input"], 4))
        if isinstance(item, Exception):
            raise item
        return item(json) if callable(item) else item


def embedder(post, **kwargs):
    sleeps = []
    e = OpenRouterEmbedder(SECRET, model="test/model", dimensions=4, post=post, sleep=sleeps.append, **kwargs)
    return e, sleeps


# --- FakeEmbedder ---------------------------------------------------------------------

def test_fake_embedder_is_deterministic_and_unit_length():
    fake = FakeEmbedder(dimensions=1536)
    a, b = fake.embed_query("caching"), fake.embed_query("caching")
    assert a == b and len(a) == 1536
    assert math.isclose(math.sqrt(sum(x * x for x in a)), 1.0, rel_tol=1e-9)
    assert fake.embed_query("retries") != a
    assert fake.embed_documents(["caching", "retries"])[0] == a


# --- get_embedder ---------------------------------------------------------------------

@pytest.fixture
def clean_env(monkeypatch):
    for var in ("EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_defaults_to_fake_with_default_dimensions(clean_env):
    e = get_embedder()
    assert isinstance(e, FakeEmbedder) and e.dimensions == DEFAULT_DIMENSIONS


def test_openrouter_settings_come_from_env(clean_env):
    clean_env.setenv("EMBEDDING_PROVIDER", " OpenRouter ")
    clean_env.setenv("OPENROUTER_API_KEY", SECRET)
    clean_env.setenv("EMBEDDING_MODEL", "qwen/qwen3-embedding-0.6b")
    clean_env.setenv("EMBEDDING_DIMENSIONS", "1024")
    e = get_embedder()
    assert isinstance(e, OpenRouterEmbedder)
    assert (e.model, e.dimensions) == ("qwen/qwen3-embedding-0.6b", 1024)


def test_openrouter_defaults_to_the_agreed_model(clean_env):
    clean_env.setenv("OPENROUTER_API_KEY", SECRET)
    assert get_embedder("openrouter").model == DEFAULT_MODEL


def test_missing_key_gives_clear_error(clean_env):
    with pytest.raises(EmbeddingError, match="OPENROUTER_API_KEY is not set"):
        get_embedder("openrouter")


def test_unknown_provider_and_bad_dimensions_are_rejected(clean_env):
    with pytest.raises(ValueError, match="Unknown embedding provider"):
        get_embedder("word2vec")
    clean_env.setenv("EMBEDDING_DIMENSIONS", "lots")
    with pytest.raises(ValueError, match="whole number"):
        get_embedder()


# --- OpenRouterEmbedder ---------------------------------------------------------------

def test_sends_model_input_and_headers():
    post = FakePost()
    e, _ = embedder(post)
    assert e.embed_query("retry logic") == [0.0] * 4
    [call] = post.calls
    assert call["url"] == OPENROUTER_EMBEDDINGS_URL
    assert call["json"] == {"model": "test/model", "input": ["retry logic"], "encoding_format": "float"}
    assert call["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert call["headers"]["X-OpenRouter-Title"] == APP_TITLE


def test_batches_large_inputs_and_keeps_order():
    post = FakePost()
    e, _ = embedder(post, batch_size=64)
    texts = [f"commit {i}" for i in range(130)]
    vectors = e.embed_documents(texts)
    assert [len(c["json"]["input"]) for c in post.calls] == [64, 64, 2]
    assert len(vectors) == 130
    assert vectors[63] == [63.0] * 4 and vectors[64] == [0.0] * 4  # each batch numbers from 0


def test_reorders_results_by_index():
    post = FakePost(lambda p: ok(p["input"], 4, reverse=True))
    e, _ = embedder(post)
    assert e.embed_documents(["a", "b", "c"]) == [[0.0] * 4, [1.0] * 4, [2.0] * 4]


def test_whole_numbers_in_the_response_become_floats():
    # Seen for real: OpenRouter's JSON can contain 0 instead of 0.0, which psycopg refuses in a float list
    body = {"data": [{"index": 0, "embedding": [0, 0.5, -1, 0.25]}], "usage": {}}
    e, _ = embedder(FakePost(FakeResponse(200, body)))
    vector = e.embed_query("x")
    assert vector == [0.0, 0.5, -1.0, 0.25]
    assert all(type(x) is float for x in vector)


def test_wrong_vector_length_is_an_error():
    post = FakePost(lambda p: ok(p["input"], 3))
    e, _ = embedder(post)
    with pytest.raises(EmbeddingError, match="3 numbers, but EMBEDDING_DIMENSIONS is 4"):
        e.embed_query("x")


def test_busy_server_is_retried_then_succeeds():
    post = FakePost(FakeResponse(429, text="rate limited"), FakeResponse(503), lambda p: ok(p["input"], 4))
    e, sleeps = embedder(post)
    assert e.embed_query("x") == [0.0] * 4
    assert len(post.calls) == 3 and sleeps == [2, 4]


def test_gives_up_after_three_busy_answers():
    post = FakePost(FakeResponse(503), FakeResponse(503), FakeResponse(503, text="still down"))
    e, _ = embedder(post)
    with pytest.raises(EmbeddingError, match="HTTP 503"):
        e.embed_query("x")
    assert len(post.calls) == 3


def test_network_errors_are_retried_then_reported():
    post = FakePost(*[requests.ConnectionError("down")] * 3)
    e, _ = embedder(post)
    with pytest.raises(EmbeddingError, match="Could not reach OpenRouter"):
        e.embed_query("x")
    assert len(post.calls) == 3


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_client_errors_fail_immediately_without_leaking_the_key(status):
    post = FakePost(FakeResponse(status, text="model not allowed for this key"))
    e, sleeps = embedder(post)
    with pytest.raises(EmbeddingError) as info:
        e.embed_query("x")
    assert f"HTTP {status}" in str(info.value) and "model not allowed" in str(info.value)
    assert SECRET not in str(info.value) and SECRET not in repr(e)
    assert len(post.calls) == 1 and sleeps == []


def test_error_inside_a_200_body_is_reported():
    post = FakePost(FakeResponse(200, {"error": {"message": "no provider available"}}))
    e, _ = embedder(post)
    with pytest.raises(EmbeddingError, match="no provider available"):
        e.embed_query("x")


def test_empty_text_is_rejected_before_any_request():
    post = FakePost()
    e, _ = embedder(post)
    with pytest.raises(EmbeddingError, match="empty text"):
        e.embed_documents(["fine", "   "])
    assert post.calls == []


def test_tracks_tokens_and_cost():
    post = FakePost(lambda p: ok(p["input"], 4, cost=0.002), lambda p: ok(p["input"], 4, cost=0.001))
    e, _ = embedder(post, batch_size=2)
    e.embed_documents(["a", "b", "c"])
    assert e.total_tokens == 3 and math.isclose(e.total_cost, 0.003)


# --- .env loading ---------------------------------------------------------------------

def test_load_local_env_fills_missing_settings_only(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("EMB_TEST_NEW=from-file\nEMB_TEST_EXISTING=from-file\n", encoding="utf-8")
    monkeypatch.delenv("EMB_TEST_NEW", raising=False)
    monkeypatch.setenv("EMB_TEST_EXISTING", "from-environment")
    assert load_local_env(env_file) is True
    assert os.environ["EMB_TEST_NEW"] == "from-file"
    assert os.environ["EMB_TEST_EXISTING"] == "from-environment"
    monkeypatch.delenv("EMB_TEST_NEW")


def test_load_local_env_without_a_file(tmp_path):
    assert load_local_env(tmp_path / "missing.env") is False


# --- Optional live check (spends a tiny amount; off unless RUN_LIVE_TESTS=1) ------------

@pytest.mark.skipif(os.environ.get("RUN_LIVE_TESTS") != "1", reason="live OpenRouter call; set RUN_LIVE_TESTS=1")
def test_live_openrouter_embedding():
    load_local_env()
    vector = get_embedder("openrouter").embed_query("Retry upstream calls with exponential backoff")
    assert len(vector) == int(os.environ.get("EMBEDDING_DIMENSIONS") or DEFAULT_DIMENSIONS)
