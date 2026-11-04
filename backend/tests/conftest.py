import os

import pytest

from app.config import load_local_env


@pytest.fixture
def local_env():
    """Load backend/.env for an opt-in test, then put the environment back exactly as it was.

    Without the restore, settings such as RETRIEVAL_BACKEND from .env would leak into
    every test that runs afterwards.
    """
    saved = dict(os.environ)
    load_local_env()
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
