"""LLM setup: the single place where the chat model is chosen.

`get_chat_model()` reads LLM_PROVIDER from the environment. Only "fake" exists
until we have an API key; the real provider gets added here and nothing else in
the codebase changes, because callers only use the LangChain chat-model interface.
"""

import os
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from pydantic import BaseModel, Field, PrivateAttr

DEFAULT_PROVIDER = "fake"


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

    def with_structured_output(self, schema: type[BaseModel], **kwargs: Any) -> Runnable:
        """Parse the scripted answer as JSON into `schema`.

        Invalid JSON or wrong fields raise pydantic.ValidationError, like a real
        model's structured output failing, so error handling can be tested.
        """
        return self | RunnableLambda(lambda message: schema.model_validate_json(message.content))


def get_chat_model(provider: str | None = None, *, fake_responses: list[str] | None = None) -> BaseChatModel:
    """Return the chat model to use.

    Args:
        provider: "fake" for now. Defaults to the LLM_PROVIDER env var, then "fake".
        fake_responses: Scripted answers when the provider is "fake".
    """
    provider = (provider or os.environ.get("LLM_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if provider == "fake":
        return FakeChatModel(responses=list(fake_responses or []))
    raise ValueError(
        f"Unknown LLM provider {provider!r}. Only 'fake' exists so far; "
        "real providers are added in app/llm/llm_provider.py once we have an API key."
    )
