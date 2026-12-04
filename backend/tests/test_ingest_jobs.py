"""Ingestion started from the app: the commands, the job states, and the endpoints."""

import os
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from app import api
from app.ingest_jobs import FAILED, QUEUED, RUNNING, SUCCEEDED, Busy, JobRunner


def result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def wait_for(job, timeout=5.0):
    """The job runs on its own thread; give it a moment, but fail rather than hang."""
    deadline = time.monotonic() + timeout
    while job.status in (QUEUED, RUNNING) and time.monotonic() < deadline:
        time.sleep(0.01)
    return job


# --- The commands --------------------------------------------------------------------

def test_a_repository_ingest_skips_the_llm_unless_asked(monkeypatch):
    from app import ingest_jobs

    monkeypatch.delenv("NEO4J_URI", raising=False)
    plain = ingest_jobs.command("github", "acme/shop")
    enriched = ingest_jobs.command("github", "acme/shop", enrich=True)

    # The ingest never summarises; enrichment is a step of its own (see the phase in the UI).
    assert plain[0][1:] == ["ingestion/run.py", "--source", "github", "--repo", "acme/shop", "--skip-enrich"]
    assert enriched[0][1:] == plain[0][1:]
    assert [step[1] for step in enriched[1:3]] == ["ingestion/enrich.py", "ingestion/summarize_prs.py"]
    # No Neo4j configured: nothing to project to, and no graph step to fail on.
    assert len(plain) == 1


def test_a_repository_can_be_bounded_to_a_date(monkeypatch):
    from app import ingest_jobs

    monkeypatch.delenv("NEO4J_URI", raising=False)
    steps = ingest_jobs.command("github", "smogon/pokemon-showdown", since="2023-12-02")

    assert steps[0][-2:] == ["--since", "2023-12-02"]
    assert "--since" not in ingest_jobs.command("github", "a/b")[0]


def test_a_jira_project_ingest_names_the_site_and_the_project(monkeypatch):
    from app import ingest_jobs

    monkeypatch.delenv("NEO4J_URI", raising=False)

    assert ingest_jobs.command("jira", "acme.atlassian.net/SCRUM")[0][1:] == [
        "ingestion/run.py", "--source", "jira", "--project", "acme.atlassian.net/SCRUM",
    ]


@pytest.mark.parametrize("kind, script", [("github", "sync_github_graph.py"), ("jira", "sync_jira_graph.py")])
def test_the_graph_is_refreshed_after_a_successful_ingest(monkeypatch, kind, script):
    from app import ingest_jobs

    monkeypatch.setenv("NEO4J_URI", "neo4j://example")
    steps = ingest_jobs.command(kind, "a/b")

    assert steps[1][1] == f"ingestion/{script}"


def test_a_repository_ingest_also_scores_expertise(monkeypatch):
    """Without expertise.py there are no components or scores, so every expert question fails."""
    from app import ingest_jobs

    monkeypatch.setenv("NEO4J_URI", "neo4j://example")
    steps = ingest_jobs.command("github", "a/b")

    assert [step[1] for step in steps] == ["ingestion/run.py", "ingestion/sync_github_graph.py",
                                           "ingestion/expertise.py"]


def test_a_jira_ingest_needs_no_expertise(monkeypatch):
    from app import ingest_jobs

    monkeypatch.setenv("NEO4J_URI", "neo4j://example")
    steps = ingest_jobs.command("jira", "s/ABC")

    assert all("expertise" not in step[1] for step in steps)


def test_enriching_also_summarizes_and_embeds_pull_requests(monkeypatch):
    from app import ingest_jobs

    monkeypatch.setenv("NEO4J_URI", "neo4j://example")
    steps = ingest_jobs.command("github", "a/b", enrich=True)

    assert [step[1] for step in steps] == [
        "ingestion/run.py", "ingestion/enrich.py", "ingestion/summarize_prs.py", "-m",
        "ingestion/sync_github_graph.py", "ingestion/expertise.py",
    ]
    assert steps[3][2] == "ingestion.embed_summaries"


def test_without_neo4j_nothing_is_projected(monkeypatch):
    from app import ingest_jobs

    monkeypatch.delenv("NEO4J_URI", raising=False)
    steps = ingest_jobs.command("github", "a/b", enrich=True)

    assert [step[1] for step in steps] == [
        "ingestion/run.py", "ingestion/enrich.py", "ingestion/summarize_prs.py", "-m",
    ]


def test_an_unknown_kind_is_refused():
    from app import ingest_jobs

    with pytest.raises(ValueError):
        ingest_jobs.command("bitbucket", "a/b")


# --- The job -------------------------------------------------------------------------

def test_a_job_records_what_the_ingestion_printed():
    seen = []

    def run(argv, **kwargs):
        seen.append((argv, kwargs["cwd"]))
        return result(stdout="Repository id 7 stored\n184 commits stored\n")

    job = wait_for(JobRunner(run=run).start(1, "github", "acme/shop"))

    assert job.status == SUCCEEDED and job.error is None
    assert job.finished_at is not None
    assert any("184 commits stored" in line for line in job.lines)
    assert seen and seen[0][1].endswith("backend")  # run from backend/, like the scripts expect


def test_the_ingestion_can_import_app_and_retrieval():
    """summarize_prs/embed_summaries/expertise import app.*; a script run from ingestion/ cannot."""
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs)
        return result()

    wait_for(JobRunner(run=run).start(11, "github", "acme/shop"))

    assert seen["cwd"].endswith("backend")
    # os.pathsep, not ":": Windows separates the entries with ";" and its paths contain ":".
    assert seen["env"]["PYTHONPATH"].split(os.pathsep)[0].endswith("backend")


def test_a_failed_step_stops_the_job_and_keeps_the_reason():
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return result(returncode=1, stderr=(
            'Traceback (most recent call last):\n  File "ingestion/run.py", line 10, in main\n'
            "RuntimeError: no GITHUB_TOKEN and the rate limit is gone\n"
        ))

    job = wait_for(JobRunner(run=run).start(2, "github", "acme/shop"))

    assert job.status == FAILED
    # The reason, not a traceback frame.
    assert job.error == "RuntimeError: no GITHUB_TOKEN and the rate limit is gone"
    assert len(calls) == 1  # the graph step never ran


def test_a_two_line_systemexit_message_is_kept_whole():
    """run.py stops with "Stopped during pull requests: <why>" and "re-run to continue"."""
    message = (
        "Stopped during pull requests: GitHub API rate limit reached; it resets at 18:40. "
        "Set GITHUB_TOKEN to a personal access token for 5000 requests/hour.\n"
        "Commits and the PRs done so far are saved; re-run to continue.\n"
    )
    job = wait_for(JobRunner(run=lambda argv, **kw: result(returncode=1, stderr=message)).start(7, "github", "a/b"))

    assert job.error.startswith("Stopped during pull requests: GitHub API rate limit reached")
    assert job.error.endswith("re-run to continue.")


def test_the_reason_wins_over_the_closing_line_of_a_failed_source():
    """run.py ends with "Some sources failed:", an indented "target: reason", then a closing line."""
    output = (
        "Skipping LLM enrichment (--skip-enrich)\n"
        "Some sources failed:\n"
        "  presmihaylov/todocheck: Stopped during pull requests: GitHub API rate limit reached; "
        "it resets at 14:26.\n"
        "Commits and the PRs done so far are saved; re-run to continue.\n"
    )
    job = wait_for(JobRunner(run=lambda argv, **kw: result(returncode=1, stdout=output)).start(8, "github", "a/b"))

    assert job.error.startswith("presmihaylov/todocheck: Stopped during pull requests")
    assert job.error.endswith("re-run to continue.")


def test_a_private_repository_says_what_to_do_about_it():
    """GitHub answers 404 for a private repository it cannot see: the traceback hides that."""
    stderr = (
        "Traceback (most recent call last):\n"
        '  File "/repo/backend/ingestion/run.py", line 92, in main\n'
        "    ingest.run(repo, args.since, limit, args.skip_prs)\n"
        '  File "/repo/backend/ingestion/ingest.py", line 152, in gh_get\n'
        "    r.raise_for_status()\n"
        "requests.exceptions.HTTPError: 404 Client Error: Not Found for url: "
        "https://api.github.com/repos/ArmonG6/GraphRAG\n"
    )
    job = wait_for(JobRunner(run=lambda argv, **kw: result(returncode=1, stderr=stderr)).start(9, "github", "a/b"))

    # The exception, not the source lines of the traceback, and what to do next.
    assert job.error.startswith("requests.exceptions.HTTPError: 404 Client Error")
    assert "private" in job.error and "GITHUB_TOKEN" in job.error
    assert "ingest.run(repo" not in job.error


def test_a_step_with_no_message_says_what_exited():
    job = wait_for(JobRunner(run=lambda argv, **kw: result(returncode=3)).start(3, "jira", "s/ABC"))

    assert job.status == FAILED and "exited with 3" in job.error


def test_one_source_is_not_ingested_twice_at_once():
    gate = []

    def run(argv, **kwargs):
        gate.append(argv)
        time.sleep(0.2)  # keep the job running while we try again
        return result()

    runner = JobRunner(run=run)
    job = runner.start(4, "github", "acme/shop")
    with pytest.raises(ValueError, match="already being ingested"):
        runner.start(4, "github", "acme/shop")
    wait_for(job)


def test_only_so_many_ingestions_run_at_once():
    def run(argv, **kwargs):
        time.sleep(0.2)
        return result()

    runner = JobRunner(run=run)
    jobs = [runner.start(n, "github", f"acme/repo{n}") for n in range(2)]

    with pytest.raises(ValueError, match="already running"):
        runner.start(9, "github", "acme/third")

    for job in jobs:
        wait_for(job)


def test_being_at_the_limit_is_told_apart_from_already_running():
    """The projects API refuses an add at the limit, but not a repeat of a running one."""
    def run(argv, **kwargs):
        time.sleep(0.2)
        return result()

    runner = JobRunner(run=run)
    jobs = [runner.start(n, "github", f"acme/repo{n}") for n in range(2)]

    with pytest.raises(Busy):
        runner.start(9, "github", "acme/third")
    with pytest.raises(ValueError) as again:
        runner.start(0, "github", "acme/repo0")
    assert not isinstance(again.value, Busy)

    for job in jobs:
        wait_for(job)


# --- How a run ended, kept on its source ---------------------------------------------

def test_a_failure_after_the_ingest_is_kept_on_the_source():
    """run.py stamps the source itself; a failure in the summaries used to leave it "ingested"."""
    recorded = []

    def run(argv, **kwargs):
        if argv[1] == "ingestion/enrich.py":
            return result(returncode=1, stderr="RuntimeError: OpenRouter answered 402: no credits left\n")
        return result()

    runner = JobRunner(run=run, record=lambda source_id, error: recorded.append((source_id, error)))
    job = wait_for(runner.start(5, "github", "acme/shop", enrich=True))

    assert job.status == FAILED
    assert recorded == [(5, "RuntimeError: OpenRouter answered 402: no credits left")]


def test_a_run_that_succeeds_clears_an_earlier_failure():
    # An enrichment-only run never goes through run.py, so nothing else would clear it.
    recorded = []
    runner = JobRunner(run=lambda argv, **kw: result(),
                       record=lambda source_id, error: recorded.append((source_id, error)))

    job = wait_for(runner.start(6, "github", "acme/shop", enrich_only=True))

    assert job.status == SUCCEEDED
    assert recorded == [(6, None)]


def test_the_outcome_is_recorded_before_the_job_says_it_has_finished():
    """The panel stops polling once the job has finished, so the source must be right by then."""
    seen = []
    runner = JobRunner(run=lambda argv, **kw: result(returncode=1, stderr="boom\n"),
                       record=lambda source_id, error: seen.append(runner.get(source_id).status))

    wait_for(runner.start(7, "github", "acme/shop"))

    assert seen == [RUNNING]


def test_a_failure_to_record_leaves_the_job_as_it_was():
    def database_down(source_id, error):
        raise RuntimeError("connection refused")

    job = wait_for(JobRunner(run=lambda argv, **kw: result(), record=database_down)
                   .start(8, "github", "acme/shop"))

    assert job.status == SUCCEEDED
    assert any("Could not record the outcome" in line for line in job.lines)


def test_the_api_s_runner_keeps_outcomes_on_the_source():
    from app import ingest_jobs, jobs

    assert jobs.ingestions._record is ingest_jobs.record_outcome


def test_recording_an_outcome_writes_the_source_row(monkeypatch):
    from app import ingest_jobs
    from ingestion import sources

    written, closed = [], []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self):
            return self

        def close(self):
            closed.append(True)

    monkeypatch.setattr(sources, "connect", lambda: Conn())
    monkeypatch.setattr(sources, "record_sync",
                        lambda cur, source_id, error=None: written.append((source_id, error)))

    ingest_jobs.record_outcome(5, "the summaries failed")

    assert written == [(5, "the summaries failed")]
    assert closed == [True]


# --- The endpoints -------------------------------------------------------------------

class FakeCursor:
    def execute(self, sql, params=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def cursor(self):
        return FakeCursor()

    def close(self):
        pass


class FakeRegistry:
    """The parts of ingestion.sources the endpoints use."""

    GITHUB, JIRA = "github", "jira"

    def __init__(self, rows):
        self.rows = rows

    def list_sources(self, cur, kind=None, selected=None):
        return list(self.rows)

    def jira_id(self, site, project):
        return f"{site}/{project}"

    def github_id(self, name):
        return name

    def site_host(self, site):
        return site


@pytest.fixture
def source_row():
    return {"id": 5, "kind": "github", "external_id": "acme/shop", "label": "acme/shop",
            "site": None, "project_key": None, "selected": True, "last_synced_at": None,
            "last_error": None}


@pytest.fixture
def stub(monkeypatch, source_row):
    """A registry with one source, and a runner that starts no process."""
    monkeypatch.setattr(api, "_registry", lambda: (FakeConn(), FakeRegistry([source_row])))
    monkeypatch.setattr(api, "ingestions", JobRunner(run=lambda argv, **kw: result(stdout="done")))
    return TestClient(api.app)


def test_starting_an_ingest_returns_the_job(stub):
    response = stub.post("/sources/5/ingest")

    assert response.status_code == 202
    body = response.json()
    assert (body["source_id"], body["kind"], body["target"]) == (5, "github", "acme/shop")
    assert body["status"] in ("queued", "running", "succeeded")


def test_an_unknown_source_cannot_be_ingested(stub):
    assert stub.post("/sources/99/ingest").status_code == 404


def test_enrich_is_opt_in(stub, monkeypatch):
    asked = {}
    original = api.ingestions.start

    def start(source_id, kind, target, *, enrich=False):
        asked["enrich"] = enrich
        return original(source_id, kind, target, enrich=enrich)

    monkeypatch.setattr(api.ingestions, "start", start)

    stub.post("/sources/5/ingest")
    assert asked["enrich"] is False
    stub.post("/sources/5/ingest?enrich=true")
    assert asked["enrich"] is True


def test_a_source_can_be_removed(stub, monkeypatch):
    calls = []

    class DeletingCursor(FakeCursor):
        def execute(self, sql, params=None):
            calls.append((" ".join(sql.split()), params))

        def fetchone(self):
            return (5,)  # RETURNING id: the row existed

    class DeletingConn(FakeConn):
        def cursor(self):
            return DeletingCursor()

        def commit(self):
            pass

    monkeypatch.setattr(api, "_registry", lambda: (DeletingConn(), FakeRegistry([])))

    assert stub.delete("/sources/5").status_code == 204
    assert calls and calls[-1][1] == (5,)


def test_removing_a_source_that_is_not_there_is_a_404(stub, monkeypatch):
    class EmptyCursor(FakeCursor):
        def fetchone(self):
            return None

    class EmptyConn(FakeConn):
        def cursor(self):
            return EmptyCursor()

        def commit(self):
            pass

    monkeypatch.setattr(api, "_registry", lambda: (EmptyConn(), FakeRegistry([])))
    assert stub.delete("/sources/99").status_code == 404


def test_the_jobs_endpoint_lists_what_is_running(stub):
    stub.post("/sources/5/ingest")
    body = stub.get("/ingest").json()

    assert body["available"] is True
    assert [job["target"] for job in body["jobs"]] == ["acme/shop"]


class FakeProcess:
    """A streamed process: what Popen gives the runner, line by line."""

    def __init__(self, lines, code=0):
        self.stdout = iter(lines)
        self._code = code
        self.kwargs = {}

    def wait(self):
        return self._code


def test_a_step_s_output_appears_as_it_is_printed(capsys):
    """A clone or a commit walk prints nothing for minutes: each line must land immediately."""
    seen = []

    def popen(argv, **kwargs):
        seen.append(kwargs)
        return FakeProcess(["Repository id 7 stored\n", "  ...25 commits\n", "Done\n"])

    job = wait_for(JobRunner(popen=popen).start(1, "github", "smogon/pokemon-showdown"))

    assert job.status == SUCCEEDED
    lines = [line for line in job.lines if line.strip()]
    assert lines[-1] == "Done"
    assert any("25 commits" in line for line in lines)
    # and the person watching the API terminal sees them too
    assert "Repository id 7 stored" in capsys.readouterr().out
    assert seen[0]["stderr"] is subprocess.STDOUT  # stderr folded into the stream
    assert seen[0]["text"] is True


def test_a_streamed_step_that_fails_keeps_its_last_words():
    def popen(argv, **kwargs):
        return FakeProcess(["Ingesting a/b\n", "FATAL: repository not found\n"], code=1)

    job = wait_for(JobRunner(popen=popen).start(2, "github", "a/b"))

    assert job.status == FAILED
    assert job.error == "FATAL: repository not found"


def test_enriching_alone_does_not_re_ingest(monkeypatch):
    from app import ingest_jobs

    monkeypatch.setenv("NEO4J_URI", "neo4j://example")
    steps = ingest_jobs.command("github", "a/b", enrich_only=True)

    assert [step[1] for step in steps] == [
        "ingestion/enrich.py", "ingestion/summarize_prs.py", "-m",
        "ingestion/sync_github_graph.py", "ingestion/expertise.py",
    ]
    assert not any("run.py" in step for step in steps)       # no clone, no walk
