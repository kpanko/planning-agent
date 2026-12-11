"""Settings and API keys for the planning agent."""

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

TODOIST_API_KEY = os.environ.get("TODOIST_API_KEY", "")

# Nudge (kpanko/nudge) replaces Todoist. Setting NUDGE_API_TOKEN
# switches every task read and write to Nudge; without it,
# planning-agent keeps using Todoist.
NUDGE_URL = os.environ.get(
    "NUDGE_URL", "https://nudge-gtd.fly.dev"
).rstrip("/")
NUDGE_API_TOKEN = os.environ.get("NUDGE_API_TOKEN", "")
USER_TZ = os.environ.get("USER_TZ", "America/New_York")

# Web auth
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get(
    "GOOGLE_CLIENT_SECRET", ""
)
ALLOWED_GOOGLE_EMAIL = os.environ.get(
    "ALLOWED_GOOGLE_EMAIL", ""
)
WEB_SECRET = os.environ.get("WEB_SECRET", "")
DEBUG_MODE = bool(os.environ.get("DEBUG_MODE", ""))
LOGFIRE_TOKEN = os.environ.get("LOGFIRE_TOKEN", "")
NIGHTLY_REPLAN_TOKEN = os.environ.get(
    "NIGHTLY_REPLAN_TOKEN", ""
)
GOOGLE_CALENDAR_ID = os.environ.get(
    "GOOGLE_CALENDAR_ID", ""
)
NIGHTLY_DEFAULT_CAPACITY_HOURS = float(
    os.environ.get(
        "NIGHTLY_DEFAULT_CAPACITY_HOURS", "50",
    )
)
NIGHTLY_DEFAULT_TASK_HOURS = float(
    os.environ.get(
        "NIGHTLY_DEFAULT_TASK_HOURS", "1",
    )
)
BASE_URL = os.environ.get(
    "BASE_URL", "http://localhost:8080"
).rstrip("/")

_data_dir = Path(
    os.environ.get(
        "PLANNING_AGENT_DATA_DIR",
        Path.home() / ".planning-agent",
    )
)

GOOGLE_CALENDAR_CREDENTIALS = Path(
    os.environ.get(
        "GOOGLE_CALENDAR_CREDENTIALS",
        _data_dir / "google_credentials.json",
    )
)


def _default_models() -> tuple[str, str]:
    """Pick default models based on available API keys.

    Explicit LLM_MODEL / EXTRACTION_MODEL env vars
    always win. Otherwise, use Anthropic if
    ANTHROPIC_API_KEY is set, then OpenAI if
    OPENAI_API_KEY is set.
    """
    has_anthropic = bool(
        os.environ.get("ANTHROPIC_API_KEY")
    )
    has_openai = bool(
        os.environ.get("OPENAI_API_KEY")
    )

    if has_anthropic:
        main = "anthropic:claude-opus-5-5"
        extraction = "anthropic:claude-opus-5-5"
    elif has_openai:
        main = "openai:gpt-5.4"
        extraction = "openai:gpt-5.4"
    else:
        # Fall back to Anthropic; will error at
        # runtime if no key is provided.
        main = "anthropic:claude-opus-5-5"
        extraction = "anthropic:claude-opus-5-5"

    return main, extraction


_default_main, _default_extraction = _default_models()

LLM_MODEL = os.environ.get("LLM_MODEL", _default_main)
EXTRACTION_MODEL = os.environ.get(
    "EXTRACTION_MODEL", _default_extraction
)

# Output cap for the chat agents, thinking included. Above about
# 21,000 the Anthropic SDK refuses a request that does not stream.
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "16000"))
