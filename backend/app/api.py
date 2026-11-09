"""HTTP API for the frontend: POST /chat runs one question through the pipeline.

The request and response shapes mirror frontend/src/api/types.ts (ChatRequest,
ChatResponse). Keep the two in sync: if a field changes here, change it there.

Run (from backend/):
    uvicorn app.api:app --reload --port 8000 --env-file .env

Then start the frontend with VITE_USE_MOCK=false in frontend/.env.local. Each question's
steps are logged to this terminal; LOG_LEVEL in backend/.env sets how much.
"""

import json
import logging
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import TextIO

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.llm.chain import PipelineState, answer_question, evidence_for
from app.llm.context_assembly import Citation, PathEdge, PathNode
from app.llm.evidence import Evidence
from app.llm.llm_provider import get_chat_model
from app.llm.progress import stream_question
from app.llm.prompts.followup_rewriter import Turn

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
        description="Earlier turns, oldest first. A follow-up question is rewritten from the last few to stand on its own.",
    )


class ChatResponse(BaseModel):
    answer: str
    citations: dict[str, Citation] = Field(default_factory=dict, description="Tag (without brackets) -> Citation.")
    nodes: list[PathNode] = Field(default_factory=list)
    edges: list[PathEdge] = Field(default_factory=list)
    omitted: dict[str, int] = Field(default_factory=dict, description="Items cut per section, e.g. {'commits': 4}.")
    evidence: Evidence = Field(description="Every lookup made for the question, so each citation can be traced to one.")
    understood_as: str | None = Field(
        default=None,
        description="A follow-up rewritten to stand on its own, as the answer read it; null when it was answered as asked.",
    )


STEP_LOG = "pipeline-steps"


def configure_step_log(level_name: str | None = None, stream: TextIO | None = None) -> logging.Handler:
    """Print the pipeline's step-by-step log (app.*, retrieval.*) to this terminal.

    LOG_LEVEL picks how much: INFO (default) shows each step, DEBUG adds the full text the
    LLM reads and writes, WARNING keeps only problems.
    """
    level = logging.getLevelName((level_name or os.environ.get("LOG_LEVEL") or "INFO").upper())
    if not isinstance(level, int):
        level = logging.INFO
    handler = logging.StreamHandler(stream)
    handler.set_name(STEP_LOG)
    handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    for name in ("app", "retrieval"):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        if not any(h.get_name() == STEP_LOG for h in logger.handlers):
            logger.addHandler(handler)
    return handler


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_step_log()
    yield


app = FastAPI(title="GraphRAG expertise API", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["POST"], allow_headers=["Content-Type"])


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


FAILED_DETAIL = "The answer could not be generated. Check the backend logs."


def to_response(state: PipelineState) -> ChatResponse:
    """The pipeline's final state, in the shape the frontend reads (frontend/src/api/types.ts)."""
    answer = state["answer"]
    context = state.get("context")  # absent when the question was refused before retrieval
    return ChatResponse(
        answer=answer.text,
        citations={c.label: c for c in answer.citations},
        nodes=answer.nodes,
        edges=answer.edges,
        omitted=context.omitted if context else {},
        evidence=evidence_for(state),
        understood_as=state["question"] if "asked" in state else None,
    )


@app.post("/chat")
def chat(request: ChatRequest) -> ChatResponse:
    try:
        history = [Turn(turn.role, turn.content) for turn in request.history]
        state = answer_question(request.question, get_chat_model(), history=history)
    except Exception:
        log.exception("Pipeline failed for question %r", request.question)
        raise HTTPException(status_code=502, detail=FAILED_DETAIL)
    return to_response(state)


def _progress_lines(question: str, history: list[Turn]) -> Iterator[str]:
    """NDJSON lines: step events as the pipeline runs, then the answer (or an error)."""
    try:
        for event in stream_question(question, get_chat_model(), history=history):
            if event["type"] == "done":
                event = {"type": "answer", "response": to_response(event["state"]).model_dump(mode="json")}
            yield json.dumps(event) + "\n"
    except Exception:
        log.exception("Pipeline failed for question %r", question)
        yield json.dumps({"type": "error", "message": FAILED_DETAIL}) + "\n"


@app.post("/chat/stream")
def chat_stream(request: ChatRequest) -> StreamingResponse:
    """Same answer as /chat, plus live progress: one JSON object per line (NDJSON).

    {"type": "start", "next": ...}, then {"type": "step", "label", "detail", "seconds", "next"}
    per finished step, then {"type": "answer", "response": <ChatResponse>} or
    {"type": "error", "message": ...}. See app/llm/progress.py.
    """
    history = [Turn(turn.role, turn.content) for turn in request.history]
    return StreamingResponse(_progress_lines(request.question, history), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
