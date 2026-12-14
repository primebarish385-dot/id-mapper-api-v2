import asyncio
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

from flowda import (
    extract,
    FlowdaError,
    FlowdaUpstreamError,
    FlowdaKeyUnavailable,
    FlowdaMalformedResponse,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    tags=["AniList to MyAnimeList"]
)


# ==========================================
# ROUTE CONFIGURATION
# ==========================================

KITSU_API_BASE_URL = "https://kitsu.app/api/edge"

MAX_KITSU_UPSTREAM_ATTEMPTS = 2

ANIME_ID_PATTERN = re.compile(
    r"^[0-9]+$"
)


# ==========================================
# INTERNAL EXCEPTIONS
# ==========================================

class MappingNotFound(Exception):
    """The requested ID mapping does not exist."""

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(stage)


class AmbiguousMapping(Exception):
    """Multiple conflicting mappings were found."""

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(stage)


class InvalidKitsuResponse(Exception):
    """Kitsu returned an unexpected response."""


class KitsuUpstreamFailure(Exception):
    """Kitsu upstream request failed."""

    def __init__(
        self,
        stage: str,
        status_code: int,
    ):
        self.stage = stage
        self.status_code = status_code
        super().__init__(stage)


# ==========================================
# RESPONSE HELPERS
# ==========================================

def _response_time(started_at: float) -> float:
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
    stage: str | None = None,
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

    if stage is not None:
        body["stage"] = stage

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

def _validate_anilist_id(
    raw_id: str,
) -> int | None:
    """
    Validate AniList ID.

    Only positive numeric IDs are accepted.
    """

    if (
        not isinstance(raw_id, str)
        or not raw_id
        or not raw_id.isascii()
        or not raw_id.isdigit()
        or len(raw_id) > 20
    ):
        return None

    anilist_id = int(raw_id)

    if anilist_id < 1:
        return None

    return anilist_id


# ==========================================
# CACHE VALIDATION
# ==========================================

def _is_valid_cached_mapping(
    data: dict | None,
    anilist_id: int,
) -> bool:
    """
    Validate cached AniList -> Kitsu -> MAL mapping.
    """

    if not isinstance(data, dict):
        return False

    if data.get("success") is not True:
        return False

    if data.get("source") != "anilist":
        return False

    if data.get("target") != "myanimelist":
        return False

    source_id = data.get("source_id")

    if (
        isinstance(source_id, bool)
        or not isinstance(source_id, int)
        or source_id != anilist_id
    ):
        return False

    if data.get("provider") != "kitsu":
        return False

    intermediate = data.get("intermediate")

    if not isinstance(intermediate, dict):
        return False

    if intermediate.get("provider") != "kitsu":
        return False

    kitsu_id = intermediate.get("id")

    if (
        isinstance(kitsu_id, bool)
        or not isinstance(kitsu_id, int)
        or kitsu_id < 1
    ):
        return False

    mal_id = data.get("target_id")

    if (
        isinstance(mal_id, bool)
        or not isinstance(mal_id, int)
        or mal_id < 1
    ):
        return False

    return True


async def _get_valid_cache(
    cache_key: str,
    anilist_id: int,
) -> dict | None:
    """Read and validate cached mapping."""

    cached_data = await get_cache(cache_key)

    if cached_data is None:
        return None

    if not _is_valid_cached_mapping(
        cached_data,
        anilist_id,
    ):

        await delete_cache(cache_key)

        return None

    return cached_data


# ==========================================
# KITSU URL BUILDERS
# ==========================================

def _build_anilist_to_kitsu_url(
    anilist_id: int,
) -> str:
    """
    Build Kitsu's external mapping lookup URL.

    Searches for:
        externalSite = anilist/anime
        externalId = AniList ID

    Includes the related Kitsu anime resource.
    """

    query = urlencode({
        "filter[externalSite]": "anilist/anime",
        "filter[externalId]": str(anilist_id),
        "include": "item",
    })

    return (
        f"{KITSU_API_BASE_URL}/mappings?"
        f"{query}"
    )


def _build_kitsu_to_mal_url(
    kitsu_id: int,
) -> str:
    """
    Build Kitsu anime mappings URL.

    Only the exact MAL anime mapping is requested.
    """

    query = urlencode({
        "filter[externalSite]": "myanimelist/anime",
    })

    return (
        f"{KITSU_API_BASE_URL}/anime/"
        f"{kitsu_id}/mappings?"
        f"{query}"
    )


# ==========================================
# KITSU RESPONSE VALIDATION
# ==========================================

def _get_mapping_data(
    response: dict,
) -> list:
    """
    Validate the JSON:API mapping response
    and return its data array.
    """

    if not isinstance(response, dict):
        raise InvalidKitsuResponse(
            "Kitsu response is not an object."
        )

    data = response.get("data")

    if not isinstance(data, list):
        raise InvalidKitsuResponse(
            "Kitsu response is missing its data array."
        )

    return data


def _extract_kitsu_id(
    response: dict,
    expected_anilist_id: int,
) -> int | None:
    """
    Extract the Kitsu anime ID from AniList mapping.

    Only anilist/anime mappings are accepted.
    Manga mappings are ignored.
    """

    mappings = _get_mapping_data(response)

    matched_ids = set()

    for mapping in mappings:

        if not isinstance(mapping, dict):
            continue

        attributes = mapping.get("attributes")

        relationships = mapping.get("relationships")

        if not isinstance(attributes, dict):
            continue

        if not isinstance(relationships, dict):
            continue

        external_site = str(
            attributes.get("externalSite", "")
        ).strip().lower()

        external_id = str(
            attributes.get("externalId", "")
        ).strip()

        if external_site != "anilist/anime":
            continue

        if external_id != str(expected_anilist_id):
            continue

        item = relationships.get("item")

        if not isinstance(item, dict):
            continue

        item_data = item.get("data")

        if not isinstance(item_data, dict):
            continue

        item_type = str(
            item_data.get("type", "")
        ).strip().lower()

        if item_type != "anime":
            continue

        raw_kitsu_id = str(
            item_data.get("id", "")
        ).strip()

        if not ANIME_ID_PATTERN.fullmatch(raw_kitsu_id):
            continue

        kitsu_id = int(raw_kitsu_id)

        if kitsu_id > 0:
            matched_ids.add(kitsu_id)

    if not matched_ids:
        return None

    if len(matched_ids) > 1:
        raise AmbiguousMapping(
            "anilist_to_kitsu"
        )

    return matched_ids.pop()


def _extract_mal_id(
    response: dict,
) -> int | None:
    """
    Extract the MyAnimeList anime ID.

    Selects only:
        externalSite == "myanimelist/anime"

    Never assumes that the first mapping is MAL.
    """

    mappings = _get_mapping_data(response)

    matched_ids = set()

    for mapping in mappings:

        if not isinstance(mapping, dict):
            continue

        attributes = mapping.get("attributes")

        if not isinstance(attributes, dict):
            continue

        external_site = str(
            attributes.get("externalSite", "")
        ).strip().lower()

        if external_site != "myanimelist/anime":
            continue

        external_id = str(
            attributes.get("externalId", "")
        ).strip()

        if not ANIME_ID_PATTERN.fullmatch(external_id):
            continue

        mal_id = int(external_id)

        if mal_id > 0:
            matched_ids.add(mal_id)

    if not matched_ids:
        return None

    if len(matched_ids) > 1:
        raise AmbiguousMapping(
            "kitsu_to_mal"
        )

    return matched_ids.pop()


# ==========================================
# FLOWDA + KITSU FETCH
# ==========================================

async def _fetch_kitsu_json(
    url: str,
    stage: str,
    request_id: str,
) -> dict:
    """
    Fetch Kitsu JSON through Flowda.

    No direct HTTP request to Kitsu is made here.
    Flowda handles its own API key rotation.
    """

    try:
        max_attempts = int(
            MAX_KITSU_UPSTREAM_ATTEMPTS
        )

    except (TypeError, ValueError):
        max_attempts = 1

    max_attempts = max(
        1,
        min(max_attempts, 3),
    )

    for attempt in range(1, max_attempts + 1):

        try:

            response = await extract(url)

            if not isinstance(response, dict):
                raise InvalidKitsuResponse(
                    "Kitsu returned a non-object response."
                )

            _get_mapping_data(response)

            logger.info(
                "Kitsu mapping lookup successful: "
                "request_id=%s stage=%s attempt=%s",
                request_id,
                stage,
                attempt,
            )

            return response

        except FlowdaUpstreamError as exc:

            status = exc.upstream_status_code

            # Normalize unexpected status types.
            if (
                isinstance(status, bool)
                or not isinstance(status, int)
            ):
                status = 502

            logger.warning(
                "Kitsu upstream error: request_id=%s "
                "stage=%s status=%s attempt=%s",
                request_id,
                stage,
                status,
                attempt,
            )

            if status == 404:
                raise MappingNotFound(stage) from None

            retryable = (
                status in {408, 425, 429}
                or status >= 500
            )

            if retryable and attempt < max_attempts:

                await asyncio.sleep(
                    0.25 * attempt
                )

                continue

            raise KitsuUpstreamFailure(
                stage,
                status,
            ) from None

    raise KitsuUpstreamFailure(
        stage,
        502,
    )


# ==========================================
# COMPLETE MAPPING WORKFLOW
# ==========================================

async def _fetch_anilist_mal_mapping(
    anilist_id: int,
    request_id: str,
) -> tuple[int, int]:
    """
    Complete AniList -> Kitsu -> MAL workflow.

    STEP 1:
        AniList ID -> Kitsu ID

    STEP 2:
        Kitsu ID -> MAL ID

    Both requests go through Flowda.

    The second request is never executed when
    the first mapping is unavailable.
    """

    # --------------------------------------
    # STEP 1: AniList -> Kitsu
    # --------------------------------------

    anilist_url = _build_anilist_to_kitsu_url(
        anilist_id
    )

    anilist_mapping_response = await _fetch_kitsu_json(
        anilist_url,
        stage="anilist_to_kitsu",
        request_id=request_id,
    )

    kitsu_id = _extract_kitsu_id(
        anilist_mapping_response,
        anilist_id,
    )

    if kitsu_id is None:

        raise MappingNotFound(
            "anilist_to_kitsu"
        )

    logger.info(
        "AniList to Kitsu mapping found: "
        "request_id=%s anilist_id=%s kitsu_id=%s",
        request_id,
        anilist_id,
        kitsu_id,
    )

    # --------------------------------------
    # STEP 2: Kitsu -> MAL
    # --------------------------------------

    kitsu_url = _build_kitsu_to_mal_url(
        kitsu_id
    )

    kitsu_mapping_response = await _fetch_kitsu_json(
        kitsu_url,
        stage="kitsu_to_mal",
        request_id=request_id,
    )

    mal_id = _extract_mal_id(
        kitsu_mapping_response
    )

    if mal_id is None:

        raise MappingNotFound(
            "kitsu_to_mal"
        )

    logger.info(
        "Kitsu to MAL mapping found: "
        "request_id=%s kitsu_id=%s mal_id=%s",
        request_id,
        kitsu_id,
        mal_id,
    )

    return kitsu_id, mal_id
    # ==========================================
# PUBLIC API ENDPOINT
# ==========================================

@router.get(
    "/map/anilist-mal/{anilist_id}",
    summary="Map AniList ID to MyAnimeList ID",
    description=(
        "Dynamically maps an AniList anime ID "
        "through Kitsu to its MyAnimeList anime ID."
    ),
)
async def map_anilist_to_mal(
    anilist_id: str,
):
    """
    AniList -> Kitsu -> MyAnimeList mapping endpoint.

    Example:
        GET /map/anilist-mal/154587

    Workflow:

        1. Validate AniList ID.
        2. Check Redis cache.
        3. Fetch AniList -> Kitsu mapping.
        4. Fetch Kitsu -> MAL mapping.
        5. Validate both mappings.
        6. Save successful mapping in Redis.
        7. Return response.
    """

    started_at = time.perf_counter()

    request_id = uuid.uuid4().hex

    # ------------------------------------------
    # STEP 1: Validate AniList ID
    # ------------------------------------------

    numeric_anilist_id = _validate_anilist_id(
        anilist_id
    )

    if numeric_anilist_id is None:

        return _error_response(
            status_code=400,
            error="invalid_request",
            message=(
                "AniList ID must be a positive integer."
            ),
            request_id=request_id,
            started_at=started_at,
        )

    # ------------------------------------------
    # STEP 2: Generate cache key
    # ------------------------------------------

    cache_key = generate_cache_key(
        "anilist",
        numeric_anilist_id,
    )

    try:

        # --------------------------------------
        # STEP 3: Redis cache lookup
        # --------------------------------------

        cached_data = await _get_valid_cache(
            cache_key,
            numeric_anilist_id,
        )

        if cached_data is not None:

            logger.info(
                "AniList cache HIT: request_id=%s "
                "source_id=%s",
                request_id,
                numeric_anilist_id,
            )

            return _success_response(
                cached_data,
                cached=True,
                request_id=request_id,
                started_at=started_at,
            )

        # --------------------------------------
        # STEP 4: Fetch complete mapping
        # --------------------------------------

        try:

            kitsu_id, mal_id = await _fetch_anilist_mal_mapping(
                numeric_anilist_id,
                request_id,
            )

        except MappingNotFound as exc:

            if exc.stage == "anilist_to_kitsu":

                return _error_response(
                    status_code=404,
                    error="kitsu_mapping_not_found",
                    message=(
                        "No Kitsu anime mapping was found "
                        "for this AniList ID."
                    ),
                    stage=exc.stage,
                    request_id=request_id,
                    started_at=started_at,
                )

            return _error_response(
                status_code=404,
                error="mal_mapping_not_found",
                message=(
                    "No MyAnimeList mapping was found "
                    "for this Kitsu anime ID."
                ),
                stage=exc.stage,
                request_id=request_id,
                started_at=started_at,
            )

        except AmbiguousMapping as exc:

            logger.warning(
                "Ambiguous mapping: request_id=%s stage=%s",
                request_id,
                exc.stage,
            )

            return _error_response(
                status_code=502,
                error="ambiguous_mapping",
                message=(
                    "Multiple conflicting mappings were found. "
                    "A reliable mapping could not be selected."
                ),
                stage=exc.stage,
                request_id=request_id,
                started_at=started_at,
            )

        except KitsuUpstreamFailure as exc:

            logger.warning(
                "Kitsu upstream failure: request_id=%s "
                "stage=%s status=%s",
                request_id,
                exc.stage,
                exc.status_code,
            )

            return _error_response(
                status_code=502,
                error="kitsu_upstream_error",
                message=(
                    "Kitsu could not complete the mapping request."
                ),
                stage=exc.stage,
                request_id=request_id,
                started_at=started_at,
            )

        except InvalidKitsuResponse:

            return _error_response(
                status_code=502,
                error="invalid_kitsu_response",
                message=(
                    "Kitsu returned an unexpected response."
                ),
                request_id=request_id,
                started_at=started_at,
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

        except FlowdaMalformedResponse:

            return _error_response(
                status_code=502,
                error="invalid_flowda_response",
                message=(
                    "Flowda returned an invalid response."
                ),
                request_id=request_id,
                started_at=started_at,
            )

        except FlowdaError as exc:

            logger.warning(
                "Flowda mapping error: request_id=%s error=%s",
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

        # --------------------------------------
        # STEP 5: Build final mapping
        # --------------------------------------

        mapping = {
            "success": True,
            "source": "anilist",
            "target": "myanimelist",
            "source_id": numeric_anilist_id,
            "intermediate": {
                "provider": "kitsu",
                "id": kitsu_id,
            },
            "target_id": mal_id,
            "provider": "kitsu",
        }

        # --------------------------------------
        # STEP 6: Save successful mapping
        # --------------------------------------

        await set_cache(
            cache_key,
            mapping,
        )

        logger.info(
            "AniList mapping completed: request_id=%s "
            "anilist_id=%s kitsu_id=%s mal_id=%s",
            request_id,
            numeric_anilist_id,
            kitsu_id,
            mal_id,
        )

        # --------------------------------------
        # STEP 7: Return final response
        # --------------------------------------

        return _success_response(
            mapping,
            cached=False,
            request_id=request_id,
            started_at=started_at,
        )

    except Exception as exc:

        logger.error(
            "Unexpected AniList route error: "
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
