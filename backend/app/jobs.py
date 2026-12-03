"""The one ingestion runner for this API process.

It lives in its own module so both the sources API (which starts a run) and the projects API
(which starts one when a repository is added) share it, without importing each other.
"""

from app.ingest_jobs import JobRunner

ingestions = JobRunner()
