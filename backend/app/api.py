"""HTTP API for the frontend: POST /chat runs one question through the pipeline.

The request and response shapes mirror frontend/src/api/types.ts (ChatRequest,
ChatResponse). Keep the two in sync: if a field changes here, change it there.

Run (from backend/):
    uvicorn app.api:app --reload --port 8000

Then start the frontend with VITE_USE_MOCK=false in frontend/.env.local.
"""

import logging
import os

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.llm.chain import answer_question
from app.llm.context_assembly import Citation, PathEdge, PathNode
from app.llm.llm_provider import get_chat_model

log = logging.getLogger(__name__)

# The Vite dev server. Override with a comma-separated list, e.g. for a deployed frontend.
CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")


class ChatTurn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class ChatRequest(BaseModel):
    question: str = Field(min_length=1)
    history: list[ChatTurn] = Field(
        default_factory=list,
        description="Earlier turns, oldest first. Accepted but not used yet: the pipeline answers each question on its own.",
    )


class ChatResponse(BaseModel):
    answer: str
    citations: dict[str, Citation] = Field(default_factory=dict, description="Tag (without brackets) -> Citation.")
    nodes: list[PathNode] = Field(default_factory=list)
    edges: list[PathEdge] = Field(default_factory=list)
    omitted: dict[str, int] = Field(default_factory=dict, description="Items cut per section, e.g. {'commits': 4}.")


app = FastAPI(title="GraphRAG expertise API")
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["POST"], allow_headers=["Content-Type"])


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/chat")
def chat(request: ChatRequest) -> ChatResponse:
    try:
        state = answer_question(request.question, get_chat_model())
    except Exception:
        log.exception("Pipeline failed for question %r", request.question)
        raise HTTPException(status_code=502, detail="The answer could not be generated. Check the backend logs.")

    answer = state["answer"]
    context = state.get("context")  # absent when the question was refused before retrieval
    return ChatResponse(
        answer=answer.text,
        citations={c.label: c for c in answer.citations},
        nodes=answer.nodes,
        edges=answer.edges,
        omitted=context.omitted if context else {},
    )
