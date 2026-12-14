import logging
import re
import time
import uuid

from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from cache import (
    generate_cache_key,
    get_cache,
    set_cache,
    delete_cache,
)

from config import MAX_TMDB_ATTEMPTS

from key_manager import (
    get_tmdb_key,
    report_tmdb_success,
    report_tmdb_failure,
    parse_retry_after_seconds,
    NoAPIKeysConfigured,
    NoAvailableAPIKey,
)

from flowda import (
    extract,
    FlowdaError,
    FlowdaUpstreamError,
    FlowdaKeyUnavailable,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    tags=["TMDB to IMDb"]
)


# ==========================================
# ROUTE CONFIGURATION
# ==========================================

TMDB_API_BASE_URL = "https://api.themoviedb.org/3"

IMDB_ID_PATTERN = re.compile(
    r"^tt[0-9]+$"
)


# ==========================================
# RESPONSE HELPERS
# ==========================================

def _response_time(
    started_at: float,
) -> float:
    """Calculate total request execution time in ms."""

    return round(
        (time.perf_counter() - started_at) * 1000,
        2,
    )


def _error_response(
    status_code: int,
    error: str,
    message: str,
    request_id: str,
    started_at: float,
    retry_after: int | None = None,
) -> JSONResponse:
    """Build a consistent API error response."""

    body = {
        "success": False,
        "error": error,
        "message": message,
        "cached": False,
        "response_time_ms": _response_time(started_at),
        "request_id": request_id,
    }

    headers = {}

    if retry_after is not None:
        headers["Retry-After"] = str(
            max(1, retry_after)
        )

    return JSONResponse(
        status_code=status_code,
        content=body,
        headers=headers,
    )


def _success_response(
    mapping: dict,
    cached: bool,
    request_id: str,
    started_at: float,
) -> JSONResponse:
    """Add request-specific metadata to a mapping."""

    body = {
        **mapping,
        "cached": cached,
        "response_time_ms": _response_time(started_at),
        "request_id": request_id,
    }

    return JSONResponse(
        status_code=200,
        content=body,
    )


# ==========================================
# INPUT VALIDATION
# ==========================================

def _validate_tmdb_id(
    media_type: str,
    raw_id: str,
) -> tuple[str, int] | None:
    """
    Validate TMDB media type and ID.

    Only movie and tv are supported.
    """

    if not isinstance(media_type, str):
        return None

    if not isinstance(raw_id, str):
        return None

    media_type = media_type.strip().lower()

    if media_type not in {"movie", "tv"}:
        return None

    if (
        not raw_id
        or not raw_id.isascii()
        or not raw_id.isdigit()
        or len(raw_id) > 20
    ):
        return None

    tmdb_id = int(raw_id)

    if tmdb_id < 1:
        return None

    return media_type, tmdb_id


# ==========================================
# CACHE VALIDATION
# ==========================================

def _is_valid_cached_mapping(
    data: dict | None,
    media_type: str,
    tmdb_id: int,
) -> bool:
    """
    Ensure cached data belongs to the requested mapping
    and contains a valid IMDb ID.
    """

    if not isinstance(data, dict):
        return False

    if data.get("success") is not True:
        return False

    if data.get("source") != "tmdb":
        return False

    if data.get("target") != "imdb":
        return False

    if data.get("type") != media_type:
        return False

    source_id = data.get("source_id")

    if (
        isinstance(source_id, bool)
        or not isinstance(source_id, int)
        or source_id != tmdb_id
    ):
        return False

    imdb_id = data.get("target_id")

    if not isinstance(imdb_id, str):
        return False

    return bool(
        IMDB_ID_PATTERN.fullmatch(imdb_id)
    )


async def _get_valid_cache(
    cache_key: str,
    media_type: str,
    tmdb_id: int,
) -> dict | None:
    """Read and validate a cached mapping."""

    cached_data = await get_cache(cache_key)

    if cached_data is None:
        return None

    if not _is_valid_cached_mapping(
        cached_data,
        media_type,
        tmdb_id,
    ):

        await delete_cache(cache_key)

        return None

    return cached_data


# ==========================================
# TMDB UPSTREAM URL
# ==========================================

def _build_tmdb_url(
    media_type: str,
    tmdb_id: int,
    api_key: str,
) -> str:
    """
    Build the TMDB external IDs endpoint.

    The API key is sent to Flowda inside the URL.
    Never log this URL.
    """

    query = urlencode({
        "api_key": api_key,
    })

    return (
        f"{TMDB_API_BASE_URL}/"
        f"{media_type}/{tmdb_id}/external_ids?"
        f"{query}"
    )


# ==========================================
# UPSTREAM RESPONSE VALIDATION
# ==========================================

def _extract_imdb_id(
    data: dict,
    expected_tmdb_id: int,
) -> str | None:
    """
    Extract and validate IMDb ID from TMDB response.

    TMDB external_ids response should contain:

        {
            "id": 550,
            "imdb_id": "tt0137523"
        }
    """

    if not isinstance(data, dict):
        raise ValueError(
            "TMDB returned an invalid response object."
        )

    returned_id = data.get("id")

    if returned_id is not None:

        # Boolean values must not be treated as integers.
        if isinstance(returned_id, bool):
            raise ValueError(
                "TMDB returned an invalid source ID."
            )

        # Accept a valid integer.
        if isinstance(returned_id, int):
            normalized_id = returned_id

        # Also accept a numeric string.
        elif isinstance(returned_id, str):

            returned_id = returned_id.strip()

            if (
                not returned_id
                or not returned_id.isascii()
                or not returned_id.isdigit()
            ):
                raise ValueError(
                    "TMDB returned an invalid source ID."
                )

            normalized_id = int(returned_id)

        else:
            raise ValueError(
                "TMDB returned an invalid source ID."
            )

        if normalized_id != expected_tmdb_id:
            raise ValueError(
                "TMDB returned a mismatched source ID."
            )

    imdb_id = data.get("imdb_id")

    # A valid TMDB response without an IMDb mapping
    # is a mapping-not-found result.

    if imdb_id is None:
        return None

    if not isinstance(imdb_id, str):
        raise ValueError(
            "TMDB returned an invalid IMDb ID."
        )

    imdb_id = imdb_id.strip()

    if not IMDB_ID_PATTERN.fullmatch(imdb_id):
        raise ValueError(
            "TMDB returned an invalid IMDb ID."
        )

    return imdb_id


# ==========================================
# TMDB MAPPING WORKFLOW
# ==========================================

async def _fetch_tmdb_mapping(
    media_type: str,
    tmdb_id: int,
    request_id: str,
) -> tuple[str | None, int | None]:
    """
    Fetch IMDb mapping through Flowda.

    Each TMDB attempt independently selects a key.

    Returns:
        (IMDb ID, None) on mapping success.
        (None, 404) when mapping does not exist.

    Raises FlowdaError or KeyManager exceptions
    for service and configuration failures.
    """

    try:
        max_attempts = int(MAX_TMDB_ATTEMPTS)

    except (TypeError, ValueError):
        max_attempts = 1

    max_attempts = max(
        1,
        min(max_attempts, 10),
    )

    excluded_keys: set[str] = set()

    last_upstream_status = None
    last_retry_after_seconds: int | None = None

    for attempt in range(1, max_attempts + 1):

        # --------------------------------------
        # Select TMDB API key
        # --------------------------------------

        try:
            key = await get_tmdb_key(
                exclude=excluded_keys
            )

        except NoAvailableAPIKey as exc:
            # If keys used in this request have already been rate-limited
            # or disabled, preserve the most useful retry information.
            if (
                last_upstream_status in {401, 429}
                or last_retry_after_seconds is not None
                or exc.retry_after_seconds is not None
            ):
                retry_values = [
                    value
                    for value in (
                        last_retry_after_seconds,
                        exc.retry_after_seconds,
                    )
                    if value is not None
                ]
                retry_after = min(retry_values) if retry_values else None
                raise NoAvailableAPIKey(
                    "tmdb",
                    retry_after_seconds=retry_after,
                ) from None

            # All keys tried in this request without a retryable key state
            # means the bounded attempt budget has been exhausted.
            if excluded_keys and exc.retry_after_seconds is None:
                raise FlowdaError(
                    "TMDB mapping attempts exhausted."
                ) from None

            raise

        excluded_keys.add(key.name)

        logger.info(
            "TMDB mapping attempt: request_id=%s "
            "type=%s source_id=%s attempt=%s/%s key=%s",
            request_id,
            media_type,
            tmdb_id,
            attempt,
            max_attempts,
            key.name,
        )

        # --------------------------------------
        # Build upstream URL
        # --------------------------------------

        upstream_url = _build_tmdb_url(
            media_type,
            tmdb_id,
            key.value,
        )

        # --------------------------------------
        # Fetch through Flowda
        # --------------------------------------

        try:

            data = await extract(
                upstream_url
            )

        except FlowdaUpstreamError as exc:

            status = exc.upstream_status_code

            last_upstream_status = status

            retry_after = exc.retry_after

            category = await report_tmdb_failure(
                key,
                status_code=status,
                retry_after=retry_after,
            )

            if status == 429:
                normalized_retry_after = parse_retry_after_seconds(
                    retry_after
                )

                if (
                    last_retry_after_seconds is None
                    or normalized_retry_after < last_retry_after_seconds
                ):
                    last_retry_after_seconds = normalized_retry_after

            logger.warning(
                "TMDB upstream failure: request_id=%s "
                "key=%s status=%s category=%s",
                request_id,
                key.name,
                status,
                category,
            )

            # ----------------------------------
            # Mapping not found
            # ----------------------------------

            if status == 404:
                return None, 404

            # ----------------------------------
            # Retryable upstream errors
            # ----------------------------------

            retryable_status = (
                status in {401, 408, 425, 429}
                if isinstance(status, int)
                and not isinstance(status, bool)
                else False
            )

            if (
                retryable_status
                or (
                    isinstance(status, int)
                    and not isinstance(status, bool)
                    and status >= 500
                )
            ):
                continue

            # Non-retryable or unexpected status.
            raise

        # --------------------------------------
        # Validate TMDB response
        # --------------------------------------

        try:

            imdb_id = _extract_imdb_id(
                data,
                tmdb_id,
            )

        except ValueError:
            raise FlowdaError(
                "TMDB returned an invalid mapping response."
            ) from None

        # --------------------------------------
        # Report successful TMDB key
        # --------------------------------------

        await report_tmdb_success(key)

        # --------------------------------------
        # Mapping not found
        # --------------------------------------

        if imdb_id is None:
            return None, 404

        logger.info(
            "TMDB mapping successful: request_id=%s "
            "type=%s source_id=%s",
            request_id,
            media_type,
            tmdb_id,
        )

        return imdb_id, None

    # ------------------------------------------
    # All TMDB attempts exhausted
    # ------------------------------------------

    if (
        last_upstream_status in {401, 429}
        or last_retry_after_seconds is not None
    ):

        raise NoAvailableAPIKey(
            "tmdb",
            retry_after_seconds=last_retry_after_seconds,
        )

    raise FlowdaError(
        "TMDB mapping attempts exhausted."
    )


# ==========================================
# PUBLIC API ENDPOINT
# ==========================================

@router.get(
    "/map/tmdb-imdb/{media_type}/{tmdb_id}",
    summary="Map TMDB ID to IMDb ID",
    description=(
        "Dynamically maps a TMDB Movie or TV ID "
        "to its IMDb ID."
    ),
)
async def map_tmdb_to_imdb(
    media_type: str,
    tmdb_id: str,
):
    """
    TMDB Movie/TV -> IMDb mapping endpoint.

    Examples:

        GET /map/tmdb-imdb/movie/550

        GET /map/tmdb-imdb/tv/1399

    Workflow:

        1. Validate input.
        2. Check Redis cache.
        3. Select a TMDB API key.
        4. Fetch external IDs through Flowda.
        5. Validate IMDb mapping.
        6. Save successful mapping in Redis.
        7. Return response.
    """

    started_at = time.perf_counter()

    request_id = uuid.uuid4().hex

    # ------------------------------------------
    # Validate input
    # ------------------------------------------

    validated = _validate_tmdb_id(
        media_type,
        tmdb_id,
    )

    if validated is None:

        return _error_response(
            status_code=400,
            error="invalid_request",
            message=(
                "Media type must be movie or tv "
                "and TMDB ID must be a positive integer."
            ),
            request_id=request_id,
            started_at=started_at,
        )

    media_type, numeric_tmdb_id = validated

    # ------------------------------------------
    # Generate cache key
    # ------------------------------------------

    cache_key = generate_cache_key(
        "tmdb",
        media_type,
        numeric_tmdb_id,
    )

    try:

        # --------------------------------------
        # STEP 1: Redis cache lookup
        # --------------------------------------

        cached_data = await _get_valid_cache(
            cache_key,
            media_type,
            numeric_tmdb_id,
        )

        if cached_data is not None:

            logger.info(
                "TMDB cache HIT: request_id=%s "
                "type=%s source_id=%s",
                request_id,
                media_type,
                numeric_tmdb_id,
            )

            return _success_response(
                cached_data,
                cached=True,
                request_id=request_id,
                started_at=started_at,
            )

        # --------------------------------------
        # STEP 2: Fetch dynamic mapping
        # --------------------------------------

        try:

            imdb_id, mapping_status = await _fetch_tmdb_mapping(
                media_type,
                numeric_tmdb_id,
                request_id,
            )

        except NoAPIKeysConfigured:

            return _error_response(
                status_code=503,
                error="tmdb_keys_not_configured",
                message="No TMDB API keys are configured.",
                request_id=request_id,
                started_at=started_at,
            )

        except NoAvailableAPIKey as exc:

            return _error_response(
                status_code=503,
                error="tmdb_keys_unavailable",
                message="No available TMDB API key.",
                request_id=request_id,
                started_at=started_at,
                retry_after=exc.retry_after_seconds,
            )

        except FlowdaKeyUnavailable as exc:

            return _error_response(
                status_code=503,
                error="flowda_keys_unavailable",
                message="No available Flowda API key.",
                request_id=request_id,
                started_at=started_at,
                retry_after=exc.retry_after_seconds,
            )

        except FlowdaError as exc:

            logger.warning(
                "TMDB mapping service error: request_id=%s "
                "error=%s",
                request_id,
                type(exc).__name__,
            )

            return _error_response(
                status_code=502,
                error="mapping_service_error",
                message=(
                    "The mapping service could not "
                    "complete the request."
                ),
                request_id=request_id,
                started_at=started_at,
            )

        except Exception as exc:

            logger.error(
                "Unexpected TMDB mapping error: "
                "request_id=%s error=%s",
                request_id,
                type(exc).__name__,
            )

            return _error_response(
                status_code=500,
                error="internal_error",
                message="An unexpected error occurred.",
                request_id=request_id,
                started_at=started_at,
            )

        # --------------------------------------
        # STEP 3: Handle mapping not found
        # --------------------------------------

        if mapping_status == 404 or imdb_id is None:

            return _error_response(
                status_code=404,
                error="mapping_not_found",
                message=(
                    "No IMDb mapping was found "
                    "for this TMDB ID."
                ),
                request_id=request_id,
                started_at=started_at,
            )

        # --------------------------------------
        # STEP 4: Build mapping-only cache data
        # --------------------------------------

        mapping = {
            "success": True,
            "source": "tmdb",
            "target": "imdb",
            "type": media_type,
            "source_id": numeric_tmdb_id,
            "target_id": imdb_id,
            "provider": "tmdb",
        }

        # --------------------------------------
        # STEP 5: Save successful mapping
        # --------------------------------------

        await set_cache(
            cache_key,
            mapping,
        )

        logger.info(
            "TMDB mapping completed: request_id=%s "
            "type=%s source_id=%s",
            request_id,
            media_type,
            numeric_tmdb_id,
        )

        # --------------------------------------
        # STEP 6: Return response
        # --------------------------------------

        return _success_response(
            mapping,
            cached=False,
            request_id=request_id,
            started_at=started_at,
        )

    except Exception as exc:

        logger.error(
            "Unexpected TMDB route error: "
            "request_id=%s error=%s",
            request_id,
            type(exc).__name__,
        )

        return _error_response(
            status_code=500,
            error="internal_error",
            message="An unexpected error occurred.",
            request_id=request_id,
            started_at=started_at,
        )
