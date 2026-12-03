"""LLM setup: the single place where the chat model is chosen.

`get_chat_model()` reads LLM_PROVIDER from the environment:
  fake        scripted answers, for tests and running without a key (default)
  openrouter  any model OpenRouter offers. Needs LLM_API_KEY (an OpenRouter key,
              sk-or-...); CHAT_MODEL picks the model (default below).
Nothing else in the codebase changes with the provider, because callers only use
the LangChain chat-model interface.
"""

import os
import re
from collections.abc import Iterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, Field, PrivateAttr

DEFAULT_PROVIDER = "fake"
DEFAULT_OPENROUTER_MODEL = "anthropic/claude-haiku-5.5"
OPENROUTER_URL = "https://openrouter.ai/api/v1"


class ModelUnavailable(RuntimeError):
    """
    The call to the model failed: no network, a key it refused, no credit left, a rate limit,
    or the provider failing. That says nothing about the question, so the pipeline stops and
    the API reports it, instead of answering around it ("unsupported", an apology).
    """


# What a failed call's HTTP status means for whoever runs the app.
_STATUS = {
    401: "The AI model refused the API key (401). Check LLM_API_KEY in backend/.env.",
    402: "The AI model's account is out of credit (402). Add credit to the OpenRouter key, "
         "or put another key in backend/.env.",
    403: "The AI model refused the request (403): the key may not be allowed to use this model.",
    404: "The AI model was not found (404). Check CHAT_MODEL in backend/.env.",
    429: "The AI model is limiting requests (429). Wait a moment, then ask again.",
}


def raise_if_unavailable(error: BaseException) -> None:
    """
    Raise ModelUnavailable when `error` is a model call that got no answer; return otherwise.

    The model steps catch everything, so that an answer they cannot read degrades gracefully
    (a question left as asked, "unsupported", no query). They call this first, so a call that
    never got an answer is reported instead of being mistaken for one of those.
    """
    try:
        import openai  # OpenRouter's client; absent only where the fake model is all there is
    except ImportError:
        return
    if isinstance(error, openai.APIConnectionError):  # timeouts included
        raise ModelUnavailable(
            "The AI model could not be reached. Check the network connection, then ask again."
        ) from error
    if isinstance(error, openai.APIStatusError):
        code = error.status_code
        message = _STATUS.get(code) or (
            f"The AI model's provider failed ({code}). Try again in a moment." if code >= 500
            else f"The AI model rejected the request ({code})."
        )
        raise ModelUnavailable(message) from error


class FakeChatModel(BaseChatModel):
    """A chat model that returns scripted answers instead of thinking.

    Used for tests and for running the pipeline without an API key. It never
    reads the prompt; it returns `responses` in order and records every prompt
    it was sent in `received`, so tests can check what the model would have seen.

        fake = FakeChatModel(responses=['{"type": "topical", "topic_text": "caching"}'])
        plan = fake.with_structured_output(QueryPlan).invoke("Who knows caching?")
    """

    responses: list[str] = Field(default_factory=list, description="Scripted answers, returned in order.")
    received: list[list[BaseMessage]] = Field(default_factory=list, description="Prompt of every call, in order.")
    _next: int = PrivateAttr(default=0)

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: Any = None,
                  **kwargs: Any) -> ChatResult:
        self.received.append(list(messages))
        if self._next >= len(self.responses):
            raise RuntimeError(
                f"FakeChatModel has no scripted responses left (it was given {len(self.responses)}). "
                "Add another response for this call."
            )
        content = self.responses[self._next]
        self._next += 1
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=content))])

    def _stream(self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: Any = None,
                **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        """The same scripted answer, a word at a time, like a real model streaming its reply.

        Only used when something asks for a stream (the live answer in app/llm/progress.py).
        """
        content = self._generate(messages).generations[0].message.content
        for piece in re.findall(r"\S+\s*|\s+", content):
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=piece))
            if run_manager:
                run_manager.on_llm_new_token(piece, chunk=chunk)
            yield chunk

    def with_structured_output(self, schema: type[BaseModel], **kwargs: Any) -> Runnable:
        """Parse the scripted answer as JSON into `schema`.

        Invalid JSON or wrong fields raise pydantic.ValidationError, like a real
        model's structured output failing, so error handling can be tested.
        """
        return self | RunnableLambda(lambda message: schema.model_validate_json(message.content))


def get_chat_model(provider: str | None = None, *, fake_responses: list[str] | None = None) -> BaseChatModel:
    """Return the chat model to use.

    Args:
        provider: "fake" or "openrouter". Defaults to the LLM_PROVIDER env var, then "fake".
        fake_responses: Scripted answers when the provider is "fake".
    """
    provider = (provider or os.environ.get("LLM_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if provider == "fake":
        return FakeChatModel(responses=list(fake_responses or []))
    if provider == "openrouter":
        return _openrouter_model()
    raise ValueError(f"Unknown LLM provider {provider!r}. Use 'fake' or 'openrouter'.")


def _openrouter_model() -> BaseChatModel:
    key = os.environ.get("LLM_API_KEY")
    if not key:
        raise ValueError("LLM_PROVIDER=openrouter needs LLM_API_KEY set to an OpenRouter key (sk-or-...).")

    # OpenRouter speaks the OpenAI API. Imported here so tests and the fake provider
    # do not need langchain-openai installed.
    from langchain_openai import ChatOpenAI

    class OpenRouterChat(ChatOpenAI):
        # Structured output through tool calling works on most OpenRouter models;
        # the OpenAI default (json_schema) does not.
        def with_structured_output(self, schema: Any, *, method: str = "function_calling", **kwargs: Any) -> Runnable:
            return super().with_structured_output(schema, method=method, **kwargs)

    return OpenRouterChat(
        model=os.environ.get("CHAT_MODEL", DEFAULT_OPENROUTER_MODEL),
        api_key=key,
        base_url=OPENROUTER_URL,
        temperature=0,
    )
