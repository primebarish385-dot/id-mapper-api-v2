import json
import logging

from typing import Any
from urllib.parse import urlsplit

import httpx

from config import (
    FLOWDA_API_URL,
    FLOWDA_MAX_AGE_MS,
    FLOWDA_TIMEOUT_SECONDS,
    FLOWDA_CONNECT_TIMEOUT_SECONDS,
    MAX_FLOWDA_ATTEMPTS,
)

from key_manager import (
    get_flowda_key,
    report_flowda_success,
    report_flowda_failure,
    NoAPIKeysConfigured,
    NoAvailableAPIKey,
)


logger = logging.getLogger(__name__)


# ==========================================
# FLOWDA EXCEPTIONS
# ==========================================

class FlowdaError(Exception):
    """Base exception for Flowda operations."""

    status_code = 502


class FlowdaKeyUnavailable(FlowdaError):
    """No usable Flowda API key is available."""

    status_code = 503

    def __init__(
        self,
        message: str = "No Flowda API key available.",
        retry_after_seconds: int | None = None,
    ):
        self.retry_after_seconds = retry_after_seconds

        super().__init__(message)


class FlowdaTransportError(FlowdaError):
    """Flowda request failed at the network level."""

    status_code = 502


class FlowdaHTTPError(FlowdaError):
    """Flowda returned an unsuccessful HTTP status."""

    def __init__(self, status_code: int):
        self.status_code = status_code

        super().__init__(
            f"Flowda returned HTTP {status_code}."
        )


class FlowdaMalformedResponse(FlowdaError):
    """Flowda returned malformed or unexpected data."""

    status_code = 502


class FlowdaServiceError(FlowdaError):
    """Flowda extraction operation was unsuccessful."""

    status_code = 502


class FlowdaUpstreamError(FlowdaError):
    """
    The external URL requested through Flowda
    returned an unsuccessful HTTP status.

    This is NOT a Flowda API-key failure.
    """

    status_code = 502

    def __init__(
        self,
        upstream_status_code: int,
        retry_after: str | int | float | None = None,
    ):
        self.upstream_status_code = upstream_status_code
        self.retry_after = retry_after

        super().__init__(
            f"Upstream returned HTTP {upstream_status_code}."
        )


# ==========================================
# FLOWDA HTTP CLIENT
# ==========================================

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    """
    Return a reusable asynchronous HTTP client.

    Connections are reused across requests to reduce
    connection overhead on Render.
    """

    global _client

    if _client is None or _client.is_closed:

        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                FLOWDA_TIMEOUT_SECONDS,
                connect=FLOWDA_CONNECT_TIMEOUT_SECONDS,
            ),
            limits=httpx.Limits(
                max_connections=10,
                max_keepalive_connections=5,
                keepalive_expiry=30,
            ),
            follow_redirects=True,
        )

    return _client


async def close_flowda_client() -> None:
    """
    Close Flowda HTTP client during application shutdown.
    """

    global _client

    client = _client
    _client = None

    if client is not None and not client.is_closed:
        await client.aclose()


# ==========================================
# URL VALIDATION
# ==========================================

def _validate_upstream_url(url: str) -> str:
    """
    Validate an upstream URL before sending it to Flowda.

    Only HTTP and HTTPS URLs are accepted.

    Invalid ports, missing hostnames and embedded
    credentials are rejected.

    The URL is never written to logs because it may
    contain a TMDB API key.
    """

    if not isinstance(url, str):
        raise ValueError("URL must be a string.")

    url = url.strip()

    if not url or len(url) > 8192:
        raise ValueError("Invalid upstream URL.")

    try:

        parsed = urlsplit(url)

        hostname = parsed.hostname

        if not hostname:
            raise ValueError("Invalid upstream URL.")

        # Accessing parsed.port validates the port.
        _ = parsed.port

    except ValueError:

        raise ValueError(
            "Invalid upstream URL."
        ) from None

    if parsed.scheme.lower() not in {"http", "https"}:

        raise ValueError(
            "Only HTTP and HTTPS URLs are allowed."
        )

    if (
        parsed.username is not None
        or parsed.password is not None
    ):

        raise ValueError(
            "Credentials inside URLs are not allowed."
        )

    return url


# ==========================================
# FLOWDA RESPONSE HELPERS
# ==========================================

def _get_upstream_status(
    payload: dict,
) -> int | None:
    """
    Read upstream HTTP status from:

        meta.result.status_code

    Supports metadata located at the top level
    or inside the data object.
    """

    data = payload.get("data")

    candidates = []

    if isinstance(payload.get("meta"), dict):
        candidates.append(
            payload["meta"]
        )

    if isinstance(data, dict):

        if isinstance(data.get("meta"), dict):
            candidates.append(
                data["meta"]
            )

    for meta in candidates:

        result = meta.get("result")

        if not isinstance(result, dict):
            continue

        status = result.get("status_code")

        if (
            status is None
            or isinstance(status, bool)
        ):
            continue

        try:

            status = int(status)

        except (TypeError, ValueError, OverflowError):
            continue

        if 100 <= status <= 599:
            return status

    return None


def _get_upstream_retry_after(
    payload: dict,
) -> str | int | float | None:
    """Read Retry-After if Flowda includes upstream response headers.

    Flowda response schemas can expose metadata in different places,
    so inspect the existing top-level/data-level result objects.
    If the upstream header is not included, return None.
    """

    data = payload.get("data")
    metadata_candidates = []

    if isinstance(payload.get("meta"), dict):
        metadata_candidates.append(payload["meta"])

    if isinstance(data, dict) and isinstance(data.get("meta"), dict):
        metadata_candidates.append(data["meta"])

    for metadata in metadata_candidates:
        result = metadata.get("result")
        if not isinstance(result, dict):
            continue

        direct_value = result.get("retry_after")
        if direct_value is None:
            direct_value = result.get("retry-after")
        if direct_value is not None and isinstance(
            direct_value, (str, int, float)
        ) and not isinstance(direct_value, bool):
            return direct_value

        header_candidates = [
            result.get("headers"),
            result.get("response_headers"),
        ]

        response = result.get("response")
        if isinstance(response, dict):
            header_candidates.extend([
                response.get("headers"),
                response.get("response_headers"),
            ])

        for headers in header_candidates:
            if not isinstance(headers, dict):
                continue

            for name, value in headers.items():
                if (
                    isinstance(name, str)
                    and name.lower() == "retry-after"
                    and isinstance(value, (str, int, float))
                    and not isinstance(value, bool)
                ):
                    return value

    return None


def _get_raw_html(
    payload: dict,
) -> Any:
    """
    Extract outputs.raw_html.

    Supports top-level and data-level output objects.
    """

    data = payload.get("data")

    output_candidates = []

    if isinstance(payload.get("outputs"), dict):
        output_candidates.append(
            payload["outputs"]
        )

    if isinstance(data, dict):

        if isinstance(data.get("outputs"), dict):
            output_candidates.append(
                data["outputs"]
            )

    for outputs in output_candidates:

        if "raw_html" in outputs:
            return outputs["raw_html"]

    raise FlowdaMalformedResponse(
        "Flowda response does not contain raw_html."
    )


def _parse_raw_html(
    raw_html: Any,
) -> dict | list:
    """
    Parse the raw_html output as JSON.

    Mapping endpoints are expected to return JSON objects
    or JSON arrays, not arbitrary HTML documents.
    """

    if isinstance(raw_html, (dict, list)):
        return raw_html

    if not isinstance(raw_html, str):

        raise FlowdaMalformedResponse(
            "Invalid raw_html data type."
        )

    raw_html = raw_html.strip().lstrip("\ufeff")

    if not raw_html:

        raise FlowdaMalformedResponse(
            "Flowda returned empty raw_html."
        )

    try:

        parsed = json.loads(raw_html)

    except (json.JSONDecodeError, TypeError):

        raise FlowdaMalformedResponse(
            "Upstream response is not valid JSON."
        ) from None

    if not isinstance(parsed, (dict, list)):

        raise FlowdaMalformedResponse(
            "Expected a JSON object or array."
        )

    return parsed


def _parse_flowda_response(
    payload: Any,
) -> dict | list:
    """
    Validate the outer Flowda response and parse
    outputs.raw_html.

    Outer Flowda success and upstream success
    are checked independently.
    """

    if not isinstance(payload, dict):

        raise FlowdaMalformedResponse(
            "Flowda response is not a JSON object."
        )

    data = payload.get("data")

    if not isinstance(data, dict):

        raise FlowdaMalformedResponse(
            "Flowda response is missing data object."
        )

    success = data.get("success")

    upstream_status = _get_upstream_status(
        payload
    )

    # Flowda may successfully return an extraction result
    # even when the requested upstream URL returns an error.

    if (
        upstream_status is not None
        and not 200 <= upstream_status < 300
    ):

        raise FlowdaUpstreamError(
            upstream_status,
            retry_after=_get_upstream_retry_after(payload),
        )

    if success is not True:

        raise FlowdaServiceError(
            "Flowda extraction was unsuccessful."
        )

    raw_html = _get_raw_html(
        payload
    )

    return _parse_raw_html(
        raw_html
    )


# ==========================================
# FLOWDA ERROR HANDLING
# ==========================================

async def _handle_flowda_http_error(
    key,
    response: httpx.Response,
) -> bool:
    """
    Report Flowda HTTP failures to the key manager.

    Returns True when another key should be attempted.
    """

    status = response.status_code

    retry_after = response.headers.get(
        "Retry-After"
    )

    category = await report_flowda_failure(
        key,
        status_code=status,
        retry_after=retry_after,
    )

    logger.warning(
        "Flowda request failed: key=%s status=%s category=%s",
        key.name,
        status,
        category,
    )

    # Retry invalid credentials with another key.
    if status == 401:
        return True

    # Retry rate limits with another key.
    if status == 429:
        return True

    # Retry temporary upstream/service failures.
    if status in {408, 425} or status >= 500:
        return True

    # Do not blindly retry forbidden or other client errors.
    return False


# ==========================================
# MAIN FLOWDA EXTRACT FUNCTION
# ==========================================

async def extract(
    url: str,
) -> dict | list:
    """
    Fetch an external URL through Flowda /v1/extract.

    Workflow:

        1. Validate the upstream URL.
        2. Select an available Flowda key.
        3. Send POST request to Flowda.
        4. Check Flowda's HTTP status.
        5. Validate Flowda's response.
        6. Check upstream HTTP status.
        7. Parse outputs.raw_html as JSON.
        8. Report key success.
        9. Return parsed upstream JSON.

    Flowda key rotation is bounded by MAX_FLOWDA_ATTEMPTS.

    A different key is used for each retry attempt.
    """

    url = _validate_upstream_url(
        url
    )

    try:

        max_attempts = int(
            MAX_FLOWDA_ATTEMPTS
        )

    except (TypeError, ValueError):

        max_attempts = 1

    max_attempts = max(
        1,
        min(max_attempts, 10),
    )

    excluded_keys: set[str] = set()

    last_error: FlowdaError | None = None

    client = _get_client()

    for attempt in range(1, max_attempts + 1):

        # --------------------------------------
        # Select an available Flowda key
        # --------------------------------------

        try:

            key = await get_flowda_key(
                exclude=excluded_keys
            )

        except NoAPIKeysConfigured:

            raise FlowdaKeyUnavailable(
                "No Flowda API keys are configured."
            ) from None

        except NoAvailableAPIKey as exc:

            raise FlowdaKeyUnavailable(
                "No available Flowda API key.",
                retry_after_seconds=exc.retry_after_seconds,
            ) from None

        # Each key can be attempted only once
        # during this extraction's retry cycle.

        excluded_keys.add(
            key.name
        )

        logger.info(
            "Flowda request started: key=%s attempt=%s/%s",
            key.name,
            attempt,
            max_attempts,
        )

        # --------------------------------------
        # Send Flowda request
        # --------------------------------------

        try:

            response = await client.post(
                FLOWDA_API_URL,
                headers={
                    "Authorization": f"Bearer {key.value}",
                    "Content-Type": "application/json",
                },
                json={
                    "url": url,
                    "formats": ["raw_html"],
                    "max_age_ms": FLOWDA_MAX_AGE_MS,
                },
            )

        except httpx.RequestError as exc:

            category = await report_flowda_failure(
                key,
                status_code=None,
            )

            logger.warning(
                "Flowda network failure: key=%s "
                "attempt=%s category=%s error=%s",
                key.name,
                attempt,
                category,
                type(exc).__name__,
            )

            last_error = FlowdaTransportError(
                "Flowda network request failed."
            )

            continue

        # --------------------------------------
        # Validate outer HTTP status
        # --------------------------------------

        if not 200 <= response.status_code < 300:

            should_retry = await _handle_flowda_http_error(
                key,
                response,
            )

            last_error = FlowdaHTTPError(
                response.status_code
            )

            if should_retry:
                continue

            raise last_error

        # --------------------------------------
        # Flowda authentication succeeded
        # --------------------------------------

        # HTTP 2xx means the Flowda API key was accepted.
        # Upstream mapping errors must not disable that key.

        await report_flowda_success(
            key
        )

        # --------------------------------------
        # Parse outer Flowda JSON
        # --------------------------------------

        try:

            payload = response.json()

        except (ValueError, UnicodeDecodeError):

            logger.warning(
                "Flowda returned invalid outer JSON: key=%s",
                key.name,
            )

            raise FlowdaMalformedResponse(
                "Flowda returned invalid JSON."
            ) from None

        # --------------------------------------
        # Validate and parse upstream response
        # --------------------------------------

        result = _parse_flowda_response(
            payload
        )

        logger.info(
            "Flowda request successful: key=%s attempt=%s",
            key.name,
            attempt,
        )

        return result

    # ------------------------------------------
    # All retry attempts exhausted
    # ------------------------------------------

    if last_error is not None:
        raise last_error

    raise FlowdaTransportError(
        "All Flowda attempts failed."
    )


# ==========================================
# COMPATIBILITY ALIAS
# ==========================================

async def fetch_json(
    url: str,
) -> dict | list:
    """
    Alternative descriptive name for extract().
    """

    return await extract(url)
