"""Local development settings.

`load_local_env()` copies settings from backend/.env into the environment
(API keys, database connections). Entry points call it once at startup: the
API server, scripts, the demo. Library code such as get_chat_model() and
get_embedder() only reads os.environ, so tests control settings directly.

Settings that are already in the environment always win over .env.
"""

from pathlib import Path

from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = BACKEND_DIR / ".env"


def load_local_env(path: Path = ENV_FILE) -> bool:
    """Load `path` (default backend/.env) if it exists. Returns True if any setting was loaded."""
    if not path.is_file():
        return False
    return load_dotenv(path, override=False)
