"""The one ingestion runner for this API process.

It lives in its own module so both the sources API (which starts a run) and the projects API
(which starts one when a repository is added) share it, without importing each other.
"""

from app.ingest_jobs import JobRunner, record_outcome

# record_outcome keeps each run's result on its source, so a failure after run.py (summaries,
# the graph, the scores) shows as failed rather than ingested.
ingestions = JobRunner(record=record_outcome)
