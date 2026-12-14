import hashlib
import json
import logging
import math
import secrets
import time

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from config import (
    TMDB_KEY_PREFIX,
    FLOWDA_KEY_PREFIX,
    NumberedAPIKey,
    get_numbered_api_keys,
    UPSTASH_REDIS_REST_URL,
    UPSTASH_REDIS_REST_TOKEN,
    UPSTASH_TIMEOUT_SECONDS,
    is_redis_configured,
)


logger = logging.getLogger(__name__)


# ==========================================
# KEY MANAGER CONFIGURATION
# ==========================================

KEY_STATE_VERSION = "v1"

DEFAULT_RATE_LIMIT_COOLDOWN = 60

DEFAULT_TRANSIENT_COOLDOWN = 5

MAX_COOLDOWN_SECONDS = 300

KEY_STATE_PREFIX = (
    f"idmapper:key-state:{KEY_STATE_VERSION}:"
)


# ==========================================
# EXCEPTIONS
# ==========================================

class KeyManagerError(Exception):
    """Base exception for key manager errors."""


class NoAPIKeysConfigured(KeyManagerError):
    """Raised when no API keys are configured."""


class NoAvailableAPIKey(KeyManagerError):
    """Raised when no healthy API key is currently available."""

    def __init__(
        self,
        provider: str,
        retry_after_seconds: int | None = None,
    ):
        self.provider = provider
        self.retry_after_seconds = retry_after_seconds

        super().__init__(
            f"No available API key for {provider}."
        )


# ==========================================
# KEY STATE MODEL
# ==========================================

@dataclass
class KeyState:
    fingerprint: str
    disabled: bool = False
    cooldown_until: float = 0.0
    failures: int = 0
    last_status: int | None = None
    updated_at: float = 0.0


def _fingerprint(value: str) -> str:
    """
    Generate a safe fingerprint for an API key.

    The actual API key is never stored in Redis
    as part of its health state.
    """

    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()[:16]


def _default_state(key: NumberedAPIKey) -> KeyState:
    """Create a fresh state for an API key."""

    return KeyState(
        fingerprint=_fingerprint(key.value)
    )


def _safe_float(
    value: object,
    default: float = 0.0,
) -> float:
    """
    Convert a value into a finite non-negative float.
    """

    if isinstance(value, bool):
        return default

    if not isinstance(value, (int, float)):
        return default

    try:
        result = float(value)

    except (TypeError, ValueError, OverflowError):
        return default

    if not math.isfinite(result) or result < 0:
        return default

    return result


def _parse_state(
    raw_value: str,
    key: NumberedAPIKey,
) -> KeyState:
    """
    Parse a stored key state.

    If the API key value has changed, its old
    disabled/cooldown state is ignored.

    Malformed state values are safely replaced
    with a fresh state.
    """

    try:

        data = json.loads(raw_value)

        if not isinstance(data, dict):
            return _default_state(key)

        expected_fingerprint = _fingerprint(key.value)

        if data.get("fingerprint") != expected_fingerprint:
            return _default_state(key)

        raw_failures = data.get("failures", 0)

        if (
            isinstance(raw_failures, bool)
            or not isinstance(raw_failures, int)
        ):
            raw_failures = 0

        failures = max(
            0,
            raw_failures,
        )

        raw_status = data.get("last_status")

        if (
            isinstance(raw_status, bool)
            or not isinstance(raw_status, int)
            or not 100 <= raw_status <= 599
        ):
            raw_status = None

        return KeyState(
            fingerprint=expected_fingerprint,
            disabled=data.get("disabled") is True,
            cooldown_until=_safe_float(
                data.get("cooldown_until", 0)
            ),
            failures=failures,
            last_status=raw_status,
            updated_at=_safe_float(
                data.get("updated_at", 0)
            ),
        )

    except (
        TypeError,
        ValueError,
        json.JSONDecodeError,
        OverflowError,
    ):

        return _default_state(key)


# ==========================================
# REDIS CLIENT
# ==========================================

_redis_client: httpx.AsyncClient | None = None


def _get_redis_client() -> httpx.AsyncClient:
    """
    Return a reusable Upstash HTTP client.
    """

    global _redis_client

    if (
        _redis_client is None
        or _redis_client.is_closed
    ):

        _redis_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                UPSTASH_TIMEOUT_SECONDS,
                connect=UPSTASH_TIMEOUT_SECONDS,
            ),
            limits=httpx.Limits(
                max_connections=5,
                max_keepalive_connections=3,
                keepalive_expiry=30,
            ),
        )

    return _redis_client


async def close_key_manager() -> None:
    """
    Close the key manager Redis connection.
    """

    global _redis_client

    client = _redis_client
    _redis_client = None

    if client is not None and not client.is_closed:
        await client.aclose()


# ==========================================
# REDIS COMMAND EXECUTOR
# ==========================================

async def _redis_command(command: list) -> object:
    """
    Execute an Upstash Redis REST command.

    Redis failures are handled by the caller.
    """

    if not is_redis_configured():
        raise RuntimeError("Redis is not configured.")

    client = _get_redis_client()

    response = await client.post(
        UPSTASH_REDIS_REST_URL,
        headers={
            "Authorization": (
                f"Bearer {UPSTASH_REDIS_REST_TOKEN}"
            ),
            "Content-Type": "application/json",
        },
        json=command,
    )

    response.raise_for_status()

    payload = response.json()

    if not isinstance(payload, dict):
        raise ValueError("Invalid Redis response.")

    if "error" in payload:
        raise RuntimeError("Redis command failed.")

    return payload.get("result")


def _redis_state_key(provider: str) -> str:
    """Generate the Redis hash key for a provider."""

    if provider not in {"tmdb", "flowda"}:
        raise ValueError("Unsupported provider.")

    return f"{KEY_STATE_PREFIX}{provider}"


# ==========================================
# LOCAL STATE
# ==========================================

# Local fallback and short-lived state storage.
# Redis remains the shared state source when available.

_local_states: dict[
    tuple[str, str],
    KeyState
] = {}


# ==========================================
# LOAD REMOTE KEY STATES
# ==========================================

async def _load_remote_states(
    provider: str,
) -> dict[str, str]:
    """
    Load all key states for a provider with one
    Redis HGETALL command.

    Returns an empty dictionary if Redis is unavailable.
    """

    if not is_redis_configured():
        return {}

    try:

        result = await _redis_command([
            "HGETALL",
            _redis_state_key(provider),
        ])

        if not isinstance(result, list):
            return {}

        if len(result) % 2 != 0:

            logger.warning(
                "Invalid Redis key state response."
            )

            return {}

        states = {}

        for index in range(0, len(result), 2):

            name = result[index]
            value = result[index + 1]

            if (
                isinstance(name, str)
                and isinstance(value, str)
            ):

                states[name] = value

        return states

    except Exception as exc:

        logger.warning(
            "Could not load shared key states (%s). "
            "Using local state.",
            type(exc).__name__,
        )

        return {}


# ==========================================
# SAVE KEY STATE
# ==========================================

async def _save_state(
    provider: str,
    key: NumberedAPIKey,
    state: KeyState,
) -> bool:
    """
    Save one key's health state to Redis.

    Local state is updated even if Redis is unavailable.
    """

    state.updated_at = time.time()

    _local_states[(provider, key.name)] = state

    if not is_redis_configured():
        return False

    try:

        serialized = json.dumps(
            {
                "fingerprint": state.fingerprint,
                "disabled": state.disabled,
                "cooldown_until": state.cooldown_until,
                "failures": state.failures,
                "last_status": state.last_status,
                "updated_at": state.updated_at,
            },
            separators=(",", ":"),
            allow_nan=False,
        )

        await _redis_command([
            "HSET",
            _redis_state_key(provider),
            key.name,
            serialized,
        ])

        return True

    except Exception as exc:

        logger.warning(
            "Could not save shared key state (%s). "
            "Local state retained.",
            type(exc).__name__,
        )

        return False


# ==========================================
# GET CURRENT KEY STATE
# ==========================================

def _get_current_state(
    provider: str,
    key: NumberedAPIKey,
    remote_states: dict[str, str],
) -> KeyState:
    """
    Merge remote and local state.

    If the environment variable contains a different
    API key, the previous state is automatically ignored.
    """

    fingerprint = _fingerprint(key.value)

    remote_state = _default_state(key)

    raw_remote = remote_states.get(key.name)

    if raw_remote is not None:

        remote_state = _parse_state(
            raw_remote,
            key,
        )

    local_state = _local_states.get(
        (provider, key.name)
    )

    if (
        local_state is not None
        and local_state.fingerprint != fingerprint
    ):

        local_state = None

    if (
        local_state is not None
        and local_state.updated_at > remote_state.updated_at
    ):

        current_state = local_state

    else:

        current_state = remote_state

    _local_states[(provider, key.name)] = current_state

    return current_state


async def _get_state_for_update(
    provider: str,
    key: NumberedAPIKey,
) -> KeyState:
    """
    Load the latest available state before updating it.

    This prevents a process restart from accidentally
    overwriting a remotely stored disabled state.
    """

    remote_states = await _load_remote_states(
        provider
    )

    return _get_current_state(
        provider,
        key,
        remote_states,
    )


# ==========================================
# DYNAMIC KEY DISCOVERY
# ==========================================

def get_tmdb_keys() -> list[NumberedAPIKey]:
    """
    Discover all currently configured TMDB keys.
    """

    return get_numbered_api_keys(
        TMDB_KEY_PREFIX
    )


def get_flowda_keys() -> list[NumberedAPIKey]:
    """
    Discover all currently configured Flowda keys.
    """

    return get_numbered_api_keys(
        FLOWDA_KEY_PREFIX
    )


# ==========================================
# RANDOM KEY SELECTION
# ==========================================

async def _select_key(
    provider: str,
    exclude: set[str] | None = None,
) -> NumberedAPIKey:
    """
    Select a random healthy API key.

    Excluded key names are never selected again
    during the same retry cycle.

    Disabled and cooldown keys are skipped.
    """

    if provider == "tmdb":

        keys = get_tmdb_keys()

    elif provider == "flowda":

        keys = get_flowda_keys()

    else:

        raise ValueError("Unsupported provider.")

    if not keys:

        raise NoAPIKeysConfigured(
            f"No {provider.upper()} API keys configured."
        )

    excluded = (
        exclude
        if exclude is not None
        else set()
    )

    remote_states = await _load_remote_states(
        provider
    )

    now = time.time()

    available = []
    next_cooldown = None

    for key in keys:

        if key.name in excluded:
            continue

        state = _get_current_state(
            provider,
            key,
            remote_states,
        )

        if state.disabled:
            continue

        if state.cooldown_until > now:

            if (
                next_cooldown is None
                or state.cooldown_until < next_cooldown
            ):

                next_cooldown = state.cooldown_until

            continue

        available.append(key)

    if not available:

        retry_after = None

        if next_cooldown is not None:

            retry_after = max(
                1,
                math.ceil(next_cooldown - now),
            )

        raise NoAvailableAPIKey(
            provider,
            retry_after_seconds=retry_after,
        )

    return secrets.choice(available)


async def get_tmdb_key(
    exclude: set[str] | None = None,
) -> NumberedAPIKey:
    """
    Select a random available TMDB key.
    """

    return await _select_key(
        "tmdb",
        exclude,
    )


async def get_flowda_key(
    exclude: set[str] | None = None,
) -> NumberedAPIKey:
    """
    Select a random available Flowda key.
    """

    return await _select_key(
        "flowda",
        exclude,
    )


# ==========================================
# RETRY-AFTER PARSER
# ==========================================

def _parse_retry_after(
    retry_after: str | int | float | None,
) -> int:
    """
    Parse Retry-After header.

    Supports both:

        Retry-After: 60
        Retry-After: HTTP-date
    """

    if retry_after is None:
        return DEFAULT_RATE_LIMIT_COOLDOWN

    try:

        seconds = float(retry_after)

        if math.isfinite(seconds):

            return max(
                1,
                min(
                    math.ceil(seconds),
                    MAX_COOLDOWN_SECONDS,
                ),
            )

    except (TypeError, ValueError, OverflowError):

        pass

    try:

        parsed_date = parsedate_to_datetime(
            str(retry_after)
        )

        if parsed_date.tzinfo is None:

            parsed_date = parsed_date.replace(
                tzinfo=timezone.utc
            )

        seconds = (
            parsed_date - datetime.now(timezone.utc)
        ).total_seconds()

        return max(
            1,
            min(
                math.ceil(seconds),
                MAX_COOLDOWN_SECONDS,
            ),
        )

    except (
        TypeError,
        ValueError,
        OverflowError,
    ):

        return DEFAULT_RATE_LIMIT_COOLDOWN


def parse_retry_after_seconds(
    retry_after: str | int | float | None,
) -> int:
    """Return the normalized cooldown used by the key manager.

    Keeps API response headers consistent with the cooldown
    stored for a rate-limited key.
    """

    return _parse_retry_after(retry_after)


# ==========================================
# REPORT KEY SUCCESS
# ==========================================

async def report_key_success(
    provider: str,
    key: NumberedAPIKey,
) -> bool:
    """
    Report a successful request.

    Resets temporary failures and cooldown.

    A permanently disabled key is never re-enabled
    by a normal successful request.
    """

    if provider not in {"tmdb", "flowda"}:
        raise ValueError("Unsupported provider.")

    state = await _get_state_for_update(
        provider,
        key,
    )

    if state.disabled:
        return False

    state.cooldown_until = 0
    state.failures = 0
    state.last_status = None

    return await _save_state(
        provider,
        key,
        state,
    )


# ==========================================
# REPORT KEY FAILURE
# ==========================================

async def report_key_failure(
    provider: str,
    key: NumberedAPIKey,
    status_code: int | None = None,
    retry_after: str | int | float | None = None,
) -> str:
    """
    Report an API key failure.

    Returns one of:

        "disabled"
        "cooldown"
        "forbidden"
        "not_found"
        "not_key_failure"
        "transient"
    """

    if provider not in {"tmdb", "flowda"}:
        raise ValueError("Unsupported provider.")

    if (
        isinstance(status_code, bool)
        or not isinstance(status_code, int)
        or not 100 <= status_code <= 599
    ):

        status_code = None

    state = await _get_state_for_update(
        provider,
        key,
    )

    state.failures += 1
    state.last_status = status_code

    # --------------------------------------
    # Invalid API credentials
    # --------------------------------------

    if status_code == 401:

        state.disabled = True
        state.cooldown_until = 0

        await _save_state(
            provider,
            key,
            state,
        )

        return "disabled"

    # --------------------------------------
    # Rate limit
    # --------------------------------------

    if status_code == 429:

        cooldown = _parse_retry_after(
            retry_after
        )

        state.cooldown_until = (
            time.time() + cooldown
        )

        await _save_state(
            provider,
            key,
            state,
        )

        return "cooldown"

    # --------------------------------------
    # Forbidden
    # --------------------------------------

    if status_code == 403:

        state.cooldown_until = (
            time.time() + DEFAULT_TRANSIENT_COOLDOWN
        )

        await _save_state(
            provider,
            key,
            state,
        )

        return "forbidden"

    # --------------------------------------
    # Mapping not found
    # --------------------------------------

    if status_code == 404:

        await _save_state(
            provider,
            key,
            state,
        )

        return "not_found"

    # --------------------------------------
    # Other non-retryable client errors
    # --------------------------------------

    if (
        status_code is not None
        and 400 <= status_code < 500
        and status_code not in {408, 425}
    ):

        await _save_state(
            provider,
            key,
            state,
        )

        return "not_key_failure"

    # --------------------------------------
    # Temporary server or network failure
    # --------------------------------------

    state.cooldown_until = (
        time.time() + DEFAULT_TRANSIENT_COOLDOWN
    )

    await _save_state(
        provider,
        key,
        state,
    )

    return "transient"


# ==========================================
# PROVIDER-SPECIFIC REPORT HELPERS
# ==========================================

async def report_tmdb_success(
    key: NumberedAPIKey,
) -> bool:

    return await report_key_success(
        "tmdb",
        key,
    )


async def report_flowda_success(
    key: NumberedAPIKey,
) -> bool:

    return await report_key_success(
        "flowda",
        key,
    )


async def report_tmdb_failure(
    key: NumberedAPIKey,
    status_code: int | None = None,
    retry_after: str | int | float | None = None,
) -> str:

    return await report_key_failure(
        "tmdb",
        key,
        status_code,
        retry_after,
    )


async def report_flowda_failure(
    key: NumberedAPIKey,
    status_code: int | None = None,
    retry_after: str | int | float | None = None,
) -> str:

    return await report_key_failure(
        "flowda",
        key,
        status_code,
        retry_after,
    )


# ==========================================
# KEY MANAGER HEALTH
# ==========================================

def get_key_manager_health() -> dict:
    """
    Return a safe summary without exposing API keys.
    """

    return {
        "tmdb_configured": len(get_tmdb_keys()),
        "flowda_configured": len(get_flowda_keys()),
        "redis_configured": is_redis_configured(),
                 }
