import json
import logging

from typing import Any

import httpx

from config import (
    UPSTASH_REDIS_REST_URL,
    UPSTASH_REDIS_REST_TOKEN,
    UPSTASH_TIMEOUT_SECONDS,
    is_redis_configured,
)


logger = logging.getLogger(__name__)


# ==========================================
# CACHE CONFIGURATION
# ==========================================

# Bump this version to ignore all previous cache entries.
CACHE_VERSION = "v1"

# Successful mapping cache lifetime: 7 days.
CACHE_TTL = 604800

# Cache key prefix.
CACHE_PREFIX = f"{CACHE_VERSION}:map:"


# ==========================================
# REDIS CLIENT
# ==========================================

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    """
    Return a reusable HTTP client.

    A single client is reused to avoid creating
    a new connection for every Redis request.
    """

    global _client

    if _client is None or _client.is_closed:

        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                UPSTASH_TIMEOUT_SECONDS,
                connect=UPSTASH_TIMEOUT_SECONDS,
            ),
            limits=httpx.Limits(
                max_connections=10,
                max_keepalive_connections=5,
                keepalive_expiry=30,
            ),
        )

    return _client


async def close_cache_client() -> None:
    """
    Close the reusable HTTP client.

    Call this during application shutdown.
    """

    global _client

    client = _client
    _client = None

    if client is not None and not client.is_closed:
        await client.aclose()


# ==========================================
# REDIS COMMAND EXECUTOR
# ==========================================

async def _redis_command(
    command: list[Any],
) -> Any:
    """
    Execute a Redis command through Upstash REST API.

    API keys are never included in logs.
    """

    if not is_redis_configured():
        raise RuntimeError("Redis is not configured.")

    client = _get_client()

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


# ==========================================
# CACHE KEY GENERATOR
# ==========================================

def generate_cache_key(
    source: str,
    *parts: str | int,
) -> str:
    """
    Generate a versioned cache key.

    Examples:

        generate_cache_key("tmdb", "movie", 550)
        -> v1:map:tmdb:movie:550

        generate_cache_key("tmdb", "tv", 1399)
        -> v1:map:tmdb:tv:1399

        generate_cache_key("anilist", 154587)
        -> v1:map:anilist:154587
    """

    source = str(source).strip().lower()

    normalized_parts = [
        str(part).strip().lower()
        for part in parts
    ]

    if source == "tmdb":

        if len(normalized_parts) != 2:
            raise ValueError(
                "TMDB cache key requires type and ID."
            )

        media_type, media_id = normalized_parts

        if media_type not in {"movie", "tv"}:
            raise ValueError("Invalid TMDB media type.")

        if (
            not media_id.isascii()
            or not media_id.isdigit()
            or int(media_id) < 1
        ):
            raise ValueError("Invalid TMDB ID.")

    elif source == "anilist":

        if len(normalized_parts) != 1:
            raise ValueError(
                "AniList cache key requires one ID."
            )

        media_id = normalized_parts[0]

        if (
            not media_id.isascii()
            or not media_id.isdigit()
            or int(media_id) < 1
        ):
            raise ValueError("Invalid AniList ID.")

    else:
        raise ValueError("Unsupported cache source.")

    return (
        CACHE_PREFIX
        + ":".join([source, *normalized_parts])
    )


def _validate_cache_key(
    cache_key: str,
) -> str:
    """
    Validate cache key structure and version.

    Only valid TMDB and AniList mapping keys
    are accepted.
    """

    if not isinstance(cache_key, str):
        raise ValueError("Invalid cache key.")

    if not cache_key.startswith(CACHE_PREFIX):
        raise ValueError(
            "Cache key does not match the current version."
        )

    parts = cache_key[len(CACHE_PREFIX):].split(":")

    if len(parts) == 3 and parts[0] == "tmdb":

        _, media_type, media_id = parts

        if media_type not in {"movie", "tv"}:
            raise ValueError("Invalid TMDB media type.")

        if (
            not media_id.isascii()
            or not media_id.isdigit()
            or int(media_id) < 1
        ):
            raise ValueError("Invalid TMDB ID.")

    elif len(parts) == 2 and parts[0] == "anilist":

        _, media_id = parts

        if (
            not media_id.isascii()
            or not media_id.isdigit()
            or int(media_id) < 1
        ):
            raise ValueError("Invalid AniList ID.")

    else:
        raise ValueError("Invalid cache key structure.")

    return cache_key


# ==========================================
# CACHE TTL
# ==========================================

def get_cache_ttl() -> int:
    """
    Return the successful mapping cache TTL.
    """

    return CACHE_TTL


# ==========================================
# GET CACHE
# ==========================================

async def get_cache(
    cache_key: str,
) -> dict | None:
    """
    Retrieve a cached mapping.

    Returns:
        dict: Cache HIT.
        None: Cache MISS or Redis unavailable.

    Redis failures do not stop the mapping API.
    """

    try:

        cache_key = _validate_cache_key(cache_key)

        result = await _redis_command([
            "GET",
            cache_key,
        ])

        if result is None:
            return None

        if not isinstance(result, str):
            logger.warning(
                "Redis returned an invalid cache value."
            )
            return None

        cached_data = json.loads(result)

        if not isinstance(cached_data, dict):
            logger.warning(
                "Cached mapping is not a JSON object."
            )
            return None

        return cached_data

    except Exception as exc:

        logger.warning(
            "Cache GET failed (%s). Bypassing cache.",
            type(exc).__name__,
        )

        return None


# ==========================================
# SET CACHE
# ==========================================

async def set_cache(
    cache_key: str,
    value: dict,
    ttl: int | None = None,
) -> bool:
    """
    Store a successful mapping in Redis.

    Only JSON objects are accepted.
    """

    try:

        cache_key = _validate_cache_key(cache_key)

        if not isinstance(value, dict):
            raise ValueError(
                "Cache value must be a dictionary."
            )

        if ttl is None:
            ttl = get_cache_ttl()

        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, int)
        ):
            raise ValueError("Invalid cache TTL.")

        if ttl < 1:
            raise ValueError(
                "Cache TTL must be positive."
            )

        serialized = json.dumps(
            value,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

        result = await _redis_command([
            "SET",
            cache_key,
            serialized,
            "EX",
            ttl,
        ])

        return result == "OK"

    except Exception as exc:

        logger.warning(
            "Cache SET failed (%s).",
            type(exc).__name__,
        )

        return False


# ==========================================
# DELETE CACHE
# ==========================================

async def delete_cache(
    cache_key: str,
) -> bool:
    """
    Delete a cache entry.
    """

    try:

        cache_key = _validate_cache_key(cache_key)

        result = await _redis_command([
            "DEL",
            cache_key,
        ])

        return (
            isinstance(result, int)
            and not isinstance(result, bool)
            and result > 0
        )

    except Exception as exc:

        logger.warning(
            "Cache DELETE failed (%s).",
            type(exc).__name__,
        )

        return False


# ==========================================
# CACHE HEALTH CHECK
# ==========================================

async def check_cache_health() -> bool:
    """
    Check whether Upstash Redis is reachable.
    """

    try:

        result = await _redis_command([
            "PING",
        ])

        return str(result).upper() == "PONG"

    except Exception as exc:

        logger.warning(
            "Redis health check failed (%s).",
            type(exc).__name__,
        )

        return False
