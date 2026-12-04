"""Running an ingestion from the app: one background job per source.

The app can register a repository or a Jira project (`POST /sources`), and this runs the
command that actually fills the database with it:

    github  python ingestion/run.py --source github --repo owner/name [--skip-enrich]
    jira    python ingestion/run.py --source jira --project site/KEY

Each job is a subprocess, not a thread: ingestion is a long, self-contained run that
prints its progress, and keeping it out of the API process means a crash or a Ctrl-C in
one cannot take the server down. When the run finishes and Neo4j is configured, the
projection is refreshed too (sync_github_graph.py or sync_jira_graph.py), because a
source that is in Postgres but not the graph cannot be answered from.

Nothing here decides what to ingest: the API passes the registry row, and the command is
built from its kind and external_id. `JobRunner` keeps the status in memory; the lasting
record is `sources.last_synced_at` / `sources.last_error`. run.py writes it for its own step,
and the API's runner writes it again when the whole run ends (`record_outcome`), because the
steps after run.py (summaries, the graph, the scores) record nothing themselves.

Jobs do not survive a restart of the API: after a restart, ask /sources what was synced.
"""

from __future__ import annotations

import collections
import datetime as dt
import os
import subprocess
import sys
import threading
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
INGESTION_DIR = BACKEND_DIR / "ingestion"

# Lines of output kept per job for the app to show. A full log goes to the server's stdout.
LOG_LINES = 80

# How many ingestions may run at once. Two is enough for one person clicking around and
# keeps a burst of clicks from opening a dozen clones and API request streams.
MAX_RUNNING = 2

QUEUED, RUNNING, SUCCEEDED, FAILED = "queued", "running", "succeeded", "failed"


class Busy(ValueError):
    """MAX_RUNNING ingestions are running, so another cannot start yet."""


def command(kind: str, target: str, *, enrich: bool = False, since: str | None = None,
            enrich_only: bool = False) -> list[list[str]]:
    """
    The commands one ingestion runs, in order. `target` is "owner/name" for a repository
    and "<site>/<KEY>" for a Jira project.

    The graph projection is only included when Neo4j is configured: without NEO4J_URI
    there is nowhere to project it to, and failing the whole job over that would hide a
    successful Postgres ingestion. After the projection, expertise.py builds the components
    and scores the graph needs; `enrich=True` also summarizes and embeds pull requests,
    which `run.py` does not do on its own.
    """
    python = sys.executable
    if kind == "github" and enrich_only:
        # Everything the data is missing, without touching the ingest: summaries for commits
        # and pull requests, their vectors, then the projection and the scores.
        steps = [
            [python, "ingestion/enrich.py"],
            [python, "ingestion/summarize_prs.py"],
            [python, "-m", "ingestion.embed_summaries"],
        ]
        if os.environ.get("NEO4J_URI"):
            steps.append([python, "ingestion/sync_github_graph.py"])
            steps.append([python, "ingestion/expertise.py"])
        return steps
    if kind == "github":
        ingest = [python, "ingestion/run.py", "--source", "github", "--repo", target]
        # Enrichment is always its own step, even when it was asked for with the ingest: run.py
        # would otherwise summarise inside the same process, where it looks like "ingesting"
        # and its progress cannot be told apart from the commit walk.
        ingest.append("--skip-enrich")
        if since:
            # A big repository is not a demo target: bound the history up front.
            ingest += ["--since", since]
        steps = [ingest]
        if enrich:
            steps.append([python, "ingestion/enrich.py"])
            steps.append([python, "ingestion/summarize_prs.py"])
            steps.append([python, "-m", "ingestion.embed_summaries"])
        graph = [python, "ingestion/sync_github_graph.py"]
        # Components and expertise scores are not in Postgres: expertise.py writes them into
        # the graph, and without it every "who knows this component" question finds nothing.
        after_graph = [[python, "ingestion/expertise.py"]]
    elif kind == "jira":
        ingest = [python, "ingestion/run.py", "--source", "jira", "--project", target]
        steps = [ingest]
        graph = [python, "ingestion/sync_jira_graph.py"]
        after_graph = []
    else:
        raise ValueError(f"Unknown source kind {kind!r}")
    if os.environ.get("NEO4J_URI"):
        steps.append(graph)
        steps.extend(after_graph)
    return steps


class Job:
    """One ingestion run, as the app sees it."""

    def __init__(self, source_id: int, kind: str, target: str):
        self.source_id = source_id
        self.kind = kind
        self.target = target
        self.status = QUEUED
        # The step being run ("… ingestion/enrich.py"), so a caller can say what phase it is in.
        self.step: str | None = None
        self.started_at = dt.datetime.now(dt.timezone.utc).isoformat()
        self.finished_at: str | None = None
        self.error: str | None = None
        self.lines: collections.deque[str] = collections.deque(maxlen=LOG_LINES)

    def add_line(self, line: str) -> None:
        self.lines.append(line.rstrip())

    def as_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "log": list(self.lines),
        }


class JobRunner:
    """Starts ingestions and remembers how they went. One per API process."""

    def __init__(self, run=None, popen=None, record=None):
        # Tests inject `run` (a whole step at once, no process). Production leaves it None and
        # streams the step's output line by line, so a long clone or commit walk is visible.
        self._run = run
        self._popen = popen or subprocess.Popen
        # Called as record(source_id, error or None) when a run ends; the API's runner keeps
        # it on the source (record_outcome). None records nothing, as in most tests.
        self._record = record
        self._jobs: dict[int, Job] = {}
        self._lock = threading.Lock()

    # -- reading ------------------------------------------------------------------
    def get(self, source_id: int) -> Job | None:
        with self._lock:
            return self._jobs.get(source_id)

    def all(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda job: job.started_at, reverse=True)

    def running(self) -> int:
        with self._lock:
            return sum(1 for job in self._jobs.values() if job.status in (QUEUED, RUNNING))

    # -- writing ------------------------------------------------------------------
    def start(self, source_id: int, kind: str, target: str, *, enrich: bool = False,
              since: str | None = None, enrich_only: bool = False) -> Job:
        """
        Start one ingestion, or raise ValueError when it cannot start: the same source is
        already being ingested, or too many are running (Busy, a ValueError).
        """
        with self._lock:
            existing = self._jobs.get(source_id)
            if existing and existing.status in (QUEUED, RUNNING):
                raise ValueError(f"{target} is already being ingested.")
            if sum(1 for job in self._jobs.values() if job.status in (QUEUED, RUNNING)) >= MAX_RUNNING:
                raise Busy(f"{MAX_RUNNING} ingestions are already running; wait for one to finish.")
            job = Job(source_id, kind, target)
            self._jobs[source_id] = job

        thread = threading.Thread(
            target=self._work,
            args=(job, command(kind, target, enrich=enrich, since=since, enrich_only=enrich_only)),
            daemon=True,
            name=f"ingest-{source_id}",
        )
        thread.start()
        return job

    def _work(self, job: Job, steps: list[list[str]]) -> None:
        job.status = RUNNING
        # The ingestion scripts import app.* and retrieval.*, which live in backend/ — but a
        # script launched as "python ingestion/x.py" puts ingestion/ on sys.path, not backend/.
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(BACKEND_DIR), env.get("PYTHONPATH")) if part
        )
        # A pipe makes Python block-buffer its output: without this, the script's progress
        # sits in an 8 KB buffer and the stream arrives in bursts, or not at all until it ends.
        env["PYTHONUNBUFFERED"] = "1"
        status, error = SUCCEEDED, None
        try:
            for step in steps:
                job.step = " ".join(step)
                job.add_line("$ " + " ".join(step))
                print(f"[{job.target}] $ {' '.join(step)}", flush=True)
                returncode, output = self._execute(step, job, env)
                if returncode != 0:
                    status = FAILED
                    error = _last_error(output) or f"{' '.join(step[:3])} exited with {returncode}."
                    break
        except Exception as problem:  # noqa: BLE001 - a broken command must show up as a failed job
            status, error = FAILED, str(problem)
            job.add_line(f"Failed to run: {problem}")
        finally:
            # Recorded before the job says it has finished: the panel stops polling once it
            # has, and would otherwise read the source before the failure is on it.
            self._keep_outcome(job, error if status == FAILED else None, failed=status == FAILED)
            job.error = error
            job.finished_at = dt.datetime.now(dt.timezone.utc).isoformat()
            job.status = status

    def _keep_outcome(self, job: Job, error: str | None, *, failed: bool) -> None:
        """Record how the run ended. A failure to record is logged, never raised."""
        if self._record is None:
            return
        if failed:
            error = error or "The ingestion failed."
        try:
            self._record(job.source_id, error)
        except Exception as problem:  # noqa: BLE001 - the job's own outcome stands either way
            job.add_line(f"Could not record the outcome on the source: {problem}")
            print(f"[{job.target}] could not record the outcome: {problem}", flush=True)


    def _execute(self, step: list[str], job: Job, env: dict) -> tuple[int, str]:
        """Run one step, collecting its output. Returns (exit code, output)."""
        if self._run is not None:  # tests: no process
            result = self._run(step, cwd=str(BACKEND_DIR), capture_output=True, text=True, env=env)
            output = (result.stdout or "") + (result.stderr or "")
            for line in output.splitlines():
                job.add_line(line)
            return result.returncode, output

        process = self._popen(
            step, cwd=str(BACKEND_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, env=env,
        )
        collected = []
        for line in process.stdout or ():
            collected.append(line.rstrip())
            job.add_line(line)
            if line.strip():
                print(f"[{job.target}] {line.rstrip()}", flush=True)
        return process.wait(), "\n".join(collected)


def record_outcome(source_id: int, error: str | None) -> None:
    """
    Keep how a run ended on its source, where the projects panel and /sources read it.

    run.py records its own step, but a failure after it (the summaries, the graph, the scores)
    left the source looking ingested. A success clears an earlier failure, which matters for
    an enrichment-only run: it does not go through run.py at all.
    """
    from ingestion import sources

    conn = sources.connect()
    try:
        with conn, conn.cursor() as cur:
            sources.record_sync(cur, source_id, error=error)
    finally:
        conn.close()


def _last_error(output: str) -> str | None:
    """
    What to show when a run failed.

    Ingestion exits with `raise SystemExit(message)`, and the tail of the output is a block
    of plain lines: often "Some sources failed:", then one indented "target: reason" per
    failure, then a closing line ("Commits and the PRs done so far are saved; re-run to
    continue."). The reason is the longest of those lines, which is the one that says why;
    a closing line is kept with it when it adds something. A real traceback is skipped,
    frames and all, down to the exception that says what went wrong.
    """
    lines = [line.rstrip() for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return None
    if any(line.startswith("Traceback") for line in lines):
        last = max(i for i, line in enumerate(lines) if line.startswith("Traceback"))
        after = [line.strip() for line in lines[last + 1:]
                 if not line.strip().startswith(("File \"", "^"))]
        # The exception itself is the last line after the frames; the lines before it are
        # the source that raised, which says nothing to a person reading a toast.
        return _with_hint((after[-1] if after else lines[-1].strip())[:300])

    # The tail block: back to the last command echo ("$ ...") or a blank line.
    block = [lines[-1].strip()]
    for line in reversed(lines[:-1]):
        if line.startswith("$ "):
            break
        block.insert(0, line.strip())
    reason = max(block, key=len)
    if block[-1] != reason and len(block[-1]) <= 120:
        reason = f"{reason} {block[-1]}"
    return _with_hint(reason[:300])


# The failures people actually hit, and what to do about them. GitHub answers 404 for a
# private repository it cannot see, which otherwise reads as "the repository is gone".
HINTS = (
    ("404 Client Error: Not Found for url: https://api.github.com/",
     "GitHub cannot see that repository: it is private, or the owner/name is wrong. "
     "Add GITHUB_TOKEN to backend/.env, with read access to it."),
    ("403 Client Error: Forbidden for url: https://api.github.com/",
     "GitHub refused the request: the token may lack access to the repository, or the "
     "60-requests-an-hour anonymous limit is spent."),
    ('No Jira site is configured',
     "Add the site's settings to backend/.env: JIRA_SITES or JIRA_BASE_URL, with its email and token."),
)


def _with_hint(reason: str) -> str:
    for marker, hint in HINTS:
        if marker in reason:
            return f"{reason[:220]} — {hint}"
    return reason
