"""Embedding setup: the single place where the embedding model is chosen.

`get_embedder()` reads EMBEDDING_PROVIDER ("fake" by default, or "openrouter"),
EMBEDDING_MODEL and EMBEDDING_DIMENSIONS from the environment. Ingestion and
query time must use the same model and dimensions, or vector search compares
numbers that mean different things, so both get their embedder from here.

Both embedders follow LangChain's `Embeddings` interface:
  embed_documents(texts) -> one vector per text (ingestion: commit summaries)
  embed_query(text)      -> one vector (query time: the question's topic)
"""

import hashlib
import math
import os
import time
from collections.abc import Callable
from typing import Any

import requests
from langchain_core.embeddings import Embeddings

DEFAULT_PROVIDER = "fake"
DEFAULT_MODEL = "openai/text-embedding-3-small"
DEFAULT_DIMENSIONS = 1536

OPENROUTER_EMBEDDINGS_URL = "https://openrouter.ai/api/v1/embeddings"
APP_TITLE = "GraphRAG Contribution Intelligence"  # how this usage shows up in OpenRouter's activity page
BATCH_SIZE = 64
MAX_ATTEMPTS = 3
RETRY_STATUSES = {429, 500, 502, 503, 504}  # busy or temporarily failing: worth retrying


class EmbeddingError(RuntimeError):
    """The embedding provider failed, or returned something unusable."""


class FakeEmbedder(Embeddings):
    """Deterministic vectors with no network, for tests: the same text always gives the same vector.

    Vectors have the configured length and length 1 (like real embeddings), but
    similar texts are NOT close to each other; only the plumbing is realistic.
    """

    model = "fake"

    def __init__(self, dimensions: int = DEFAULT_DIMENSIONS) -> None:
        self.dimensions = dimensions

    def _vector(self, text: str) -> list[float]:
        values: list[float] = []
        block = 0
        while len(values) < self.dimensions:  # stretch a hash of the text to the needed length
            digest = hashlib.sha256(f"{block}:{text}".encode()).digest()
            values.extend((byte - 127.5) / 127.5 for byte in digest)
            block += 1
        values = values[: self.dimensions]
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class OpenRouterEmbedder(Embeddings):
    """Embeddings from OpenRouter's /embeddings endpoint, sent in batches.

    Checks that every vector has `dimensions` numbers, retries briefly when
    OpenRouter is busy, and keeps a running total of tokens and cost.
    `post` and `sleep` can be replaced in tests so no real request is made.
    """

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        dimensions: int = DEFAULT_DIMENSIONS,
        batch_size: int = BATCH_SIZE,
        *,
        post: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 60.0,
    ) -> None:
        if not api_key:
            raise EmbeddingError("OPENROUTER_API_KEY is not set. Add it to backend/.env.")
        self._api_key = api_key  # private: never shown in errors or repr
        self.model = model
        self.dimensions = dimensions
        self.batch_size = batch_size
        self._post = post or requests.post
        self._sleep = sleep
        self._timeout_s = timeout_s
        self.total_tokens = 0
        self.total_cost = 0.0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            vectors.extend(self._embed_batch(texts[start:start + self.batch_size]))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        if any(not text.strip() for text in batch):
            raise EmbeddingError("Cannot embed empty text; skip it or use a fallback text.")
        payload = {"model": self.model, "input": batch, "encoding_format": "float"}
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-OpenRouter-Title": APP_TITLE,
        }
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self._post(OPENROUTER_EMBEDDINGS_URL, json=payload, headers=headers,
                                      timeout=self._timeout_s)
            except requests.RequestException as exc:
                if attempt == MAX_ATTEMPTS:
                    raise EmbeddingError(f"Could not reach OpenRouter: {type(exc).__name__}") from exc
                self._sleep(2 ** attempt)
                continue
            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS:
                self._sleep(2 ** attempt)
                continue
            if response.status_code != 200:
                raise EmbeddingError(
                    f"OpenRouter returned HTTP {response.status_code} for model {self.model}: "
                    f"{response.text[:300]}"
                )
            return self._parse(response.json(), expected=len(batch))
        raise EmbeddingError("OpenRouter kept failing")  # not reached: the loop returns or raises

    def _parse(self, body: dict, expected: int) -> list[list[float]]:
        if "error" in body:
            raise EmbeddingError(f"OpenRouter error for model {self.model}: {str(body['error'])[:300]}")
        data = body.get("data")
        if not isinstance(data, list) or len(data) != expected:
            got = len(data) if isinstance(data, list) else "no"
            raise EmbeddingError(f"Expected {expected} embeddings from OpenRouter, got {got}.")
        # float() each value: the JSON can contain whole numbers (0 instead of 0.0), and a database
        # driver may refuse a list that mixes ints and floats
        vectors = [[float(x) for x in item["embedding"]]
                   for item in sorted(data, key=lambda item: item.get("index", 0))]
        for vector in vectors:
            if len(vector) != self.dimensions:
                raise EmbeddingError(
                    f"Model {self.model} returned vectors of {len(vector)} numbers, but "
                    f"EMBEDDING_DIMENSIONS is {self.dimensions}. Make them match (and re-embed "
                    "everything stored with the old setting)."
                )
        usage = body.get("usage") or {}
        self.total_tokens += int(usage.get("total_tokens") or usage.get("prompt_tokens") or 0)
        self.total_cost += float(usage.get("cost") or 0.0)
        return vectors


def get_embedder(provider: str | None = None) -> Embeddings:
    """Return the configured embedder.

    Args:
        provider: "fake" or "openrouter". Defaults to the EMBEDDING_PROVIDER env var, then "fake".
    """
    provider = (provider or os.environ.get("EMBEDDING_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    raw_dimensions = os.environ.get("EMBEDDING_DIMENSIONS") or str(DEFAULT_DIMENSIONS)
    try:
        dimensions = int(raw_dimensions)
    except ValueError:
        raise ValueError(f"EMBEDDING_DIMENSIONS must be a whole number, got {raw_dimensions!r}.") from None
    if provider == "fake":
        return FakeEmbedder(dimensions=dimensions)
    if provider == "openrouter":
        return OpenRouterEmbedder(
            api_key=os.environ.get("OPENROUTER_API_KEY", ""),
            model=os.environ.get("EMBEDDING_MODEL") or DEFAULT_MODEL,
            dimensions=dimensions,
        )
    raise ValueError(f"Unknown embedding provider {provider!r}. Use 'openrouter' or 'fake'.")
