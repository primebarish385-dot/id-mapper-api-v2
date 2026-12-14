import os
import re

from dataclasses import dataclass, field


# ==========================================
# APPLICATION CONFIGURATION
# ==========================================

APP_NAME = "ID Mapper API"

APP_ENVIRONMENT = os.getenv(
    "APP_ENVIRONMENT",
    "production",
).strip().lower()

LOG_LEVEL = os.getenv(
    "LOG_LEVEL",
    "INFO",
).strip().upper()

HOST = "0.0.0.0"

try:
    PORT = int(os.getenv("PORT", "10000"))

    if not 1 <= PORT <= 65535:
        PORT = 10000

except (TypeError, ValueError):
    PORT = 10000


# ==========================================
# API KEY CONFIGURATION
# ==========================================

TMDB_KEY_PREFIX = "TMDB_KEY_"

FLOWDA_KEY_PREFIX = "FLOWDA_KEY_"

# Maximum number of API key attempts per request.
MAX_API_KEY_ATTEMPTS = 10


@dataclass(frozen=True, slots=True)
class NumberedAPIKey:
    """
    Stores an API key with its environment variable name.

    The secret value is excluded from the object's repr
    to reduce accidental exposure in logs.
    """

    name: str
    value: str = field(repr=False)


def get_numbered_api_keys(
    prefix: str,
) -> list[NumberedAPIKey]:
    """
    Dynamically discover numbered API keys from environment variables.

    Examples:
        TMDB_KEY_1
        TMDB_KEY_2
        TMDB_KEY_10

        FLOWDA_KEY_1
        FLOWDA_KEY_2
        FLOWDA_KEY_11

    Returns keys in numeric order.

    Empty and duplicate keys are ignored.
    """

    if not prefix.endswith("_KEY_"):
        raise ValueError("Invalid API key prefix.")

    pattern = re.compile(
        rf"^{re.escape(prefix)}(\d+)$"
    )

    discovered = []
    seen_values = set()

    for name, value in os.environ.items():

        match = pattern.fullmatch(name)

        if not match:
            continue

        index = int(match.group(1))

        if index < 1:
            continue

        value = value.strip()

        if not value:
            continue

        # Avoid loading the same secret more than once.
        if value in seen_values:
            continue

        seen_values.add(value)

        discovered.append(
            (index, name, value)
        )

    # Sort numerically, not alphabetically.
    discovered.sort(
        key=lambda item: (item[0], item[1])
    )

    return [
        NumberedAPIKey(
            name=name,
            value=value,
        )
        for _, name, value in discovered
    ]


def _get_api_key_attempt_limit(
    prefix: str,
) -> int:
    """
    Calculate the retry limit according to the number
    of available unique API keys.

    The limit is capped at MAX_API_KEY_ATTEMPTS.

    Returns at least 1 so missing API keys do not cause
    configuration import errors.
    """

    available_keys = len(
        get_numbered_api_keys(prefix)
    )

    return min(
        max(available_keys, 1),
        MAX_API_KEY_ATTEMPTS,
    )


# ==========================================
# FLOWDA CONFIGURATION
# ==========================================

FLOWDA_API_URL = "https://openapi.flowda.ai/v1/extract"

FLOWDA_MAX_AGE_MS = 0

FLOWDA_TIMEOUT_SECONDS = 30.0

FLOWDA_CONNECT_TIMEOUT_SECONDS = 8.0

# Automatically adapts to the number of configured Flowda keys.
MAX_FLOWDA_ATTEMPTS = _get_api_key_attempt_limit(
    FLOWDA_KEY_PREFIX
)


# ==========================================
# TMDB CONFIGURATION
# ==========================================

# Automatically adapts to the number of configured TMDB keys.
MAX_TMDB_ATTEMPTS = _get_api_key_attempt_limit(
    TMDB_KEY_PREFIX
)


# ==========================================
# UPSTASH REDIS CONFIGURATION
# ==========================================

UPSTASH_REDIS_REST_URL = os.getenv(
    "UPSTASH_REDIS_REST_URL",
    "",
).strip().rstrip("/")

UPSTASH_REDIS_REST_TOKEN = os.getenv(
    "UPSTASH_REDIS_REST_TOKEN",
    "",
).strip()

UPSTASH_TIMEOUT_SECONDS = 3.0


def is_redis_configured() -> bool:
    """
    Returns True only when both Upstash credentials exist.
    """

    return bool(
        UPSTASH_REDIS_REST_URL
        and UPSTASH_REDIS_REST_TOKEN
    )
