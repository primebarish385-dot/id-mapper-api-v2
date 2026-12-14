import httpx
import pytest

import flowda

from types import SimpleNamespace


# ==========================================
# TEST HELPERS
# ==========================================

class FakeResponse:
    """Mock HTTP response."""

    def __init__(
        self,
        status_code=200,
        payload=None,
        headers=None,
        json_error=None,
    ):
        self.status_code = status_code
        self.payload = payload
        self.headers = headers or {}
        self.json_error = json_error

    def json(self):

        if self.json_error:
            raise self.json_error

        return self.payload


class FakeClient:
    """Mock asynchronous HTTP client."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    async def post(self, url, headers=None, json=None):

        self.calls.append({
            "url": url,
            "headers": headers,
            "json": json,
        })

        if not self.responses:
            raise AssertionError(
                "Unexpected HTTP request."
            )

        result = self.responses.pop(0)

        if isinstance(result, BaseException):
            raise result

        return result


def make_key(name, value):
    return SimpleNamespace(
        name=name,
        value=value,
    )


def make_payload(
    raw_html='{"id":550,"imdb_id":"tt0137523"}',
    success=True,
    upstream_status=200,
    output_location="data",
):
    """Create a realistic Flowda response."""

    data = {
        "success": success,
        "outputs": {
            "raw_html": raw_html,
        },
        "meta": {
            "result": {
                "status_code": upstream_status,
            }
        },
    }

    if output_location == "top":

        return {
            "data": {
                "success": success,
            },
            "outputs": {
                "raw_html": raw_html,
            },
            "meta": {
                "result": {
                    "status_code": upstream_status,
                }
            },
        }

    return {
        "code": 0,
        "data": data,
    }


def make_no_available_key(retry_after=None):

    error = flowda.NoAvailableAPIKey()

    error.retry_after_seconds = retry_after

    return error


def install_flowda(
    monkeypatch,
    keys,
    responses,
):
    """
    Install fake keys, fake HTTP client,
    and mocked key-manager functions.
    """

    client = FakeClient(responses)

    success_calls = []
    failure_calls = []
    selection_calls = []

    async def fake_get_flowda_key(exclude=None):

        excluded = exclude or set()

        selection_calls.append(set(excluded))

        for key in keys:

            if key.name not in excluded:
                return key

        raise make_no_available_key(30)

    async def fake_report_success(key):

        success_calls.append(key)

        return True

    async def fake_report_failure(
        key,
        status_code=None,
        retry_after=None,
    ):

        failure_calls.append({
            "key": key,
            "status_code": status_code,
            "retry_after": retry_after,
        })

        if status_code == 401:
            return "disabled"

        if status_code == 429:
            return "cooldown"

        if status_code is None or status_code >= 500:
            return "transient"

        return "not_key_failure"

    monkeypatch.setattr(
        flowda,
        "get_flowda_key",
        fake_get_flowda_key,
    )

    monkeypatch.setattr(
        flowda,
        "report_flowda_success",
        fake_report_success,
    )

    monkeypatch.setattr(
        flowda,
        "report_flowda_failure",
        fake_report_failure,
    )

    monkeypatch.setattr(
        flowda,
        "_get_client",
        lambda: client,
    )

    monkeypatch.setattr(
        flowda,
        "FLOWDA_API_URL",
        "https://openapi.flowda.ai/v1/extract",
    )

    monkeypatch.setattr(
        flowda,
        "FLOWDA_MAX_AGE_MS",
        0,
    )

    monkeypatch.setattr(
        flowda,
        "MAX_FLOWDA_ATTEMPTS",
        3,
    )

    return {
        "client": client,
        "success_calls": success_calls,
        "failure_calls": failure_calls,
        "selection_calls": selection_calls,
    }


# ==========================================
# URL VALIDATION TESTS
# ==========================================

@pytest.mark.parametrize(
    "url",
    [
        "https://api.themoviedb.org/3/movie/550/external_ids",
        "http://example.com/api",
        "  https://example.com/api  ",
    ],
)
def test_valid_upstream_urls(url):

    result = flowda._validate_upstream_url(url)

    assert result == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https:///missing-host",
        "https://user:password@example.com/api",
        "https://example.com:invalid/api",
    ],
)
def test_invalid_upstream_urls(url):

    with pytest.raises(ValueError):

        flowda._validate_upstream_url(url)


def test_non_string_url_is_rejected():

    with pytest.raises(ValueError):

        flowda._validate_upstream_url(None)


def test_oversized_url_is_rejected():

    url = "https://example.com/" + ("a" * 8200)

    with pytest.raises(ValueError):

        flowda._validate_upstream_url(url)


# ==========================================
# UPSTREAM STATUS PARSING TESTS
# ==========================================

def test_get_upstream_status_from_data():

    payload = make_payload(
        upstream_status=200
    )

    assert flowda._get_upstream_status(payload) == 200


def test_get_upstream_status_from_top_level():

    payload = {
        "data": {},
        "meta": {
            "result": {
                "status_code": 201,
            }
        },
    }

    assert flowda._get_upstream_status(payload) == 201


def test_get_upstream_status_from_nested_meta():

    payload = {
        "data": {
            "meta": {
                "result": {
                    "status_code": 404,
                }
            }
        }
    }

    assert flowda._get_upstream_status(payload) == 404


def test_missing_upstream_status_returns_none():

    assert flowda._get_upstream_status({
        "data": {}
    }) is None


def test_invalid_upstream_status_returns_none():

    payload = {
        "data": {
            "meta": {
                "result": {
                    "status_code": "invalid",
                }
            }
        }
    }

    assert flowda._get_upstream_status(payload) is None


# ==========================================
# RAW HTML EXTRACTION TESTS
# ==========================================

def test_get_raw_html_from_data():

    payload = make_payload(
        raw_html='{"id":550}'
    )

    assert flowda._get_raw_html(payload) == '{"id":550}'


def test_get_raw_html_from_top_level():

    payload = make_payload(
        raw_html='{"id":550}',
        output_location="top",
    )

    assert flowda._get_raw_html(payload) == '{"id":550}'


def test_missing_raw_html_raises_error():

    payload = {
        "data": {
            "success": True,
            "outputs": {},
        }
    }

    with pytest.raises(flowda.FlowdaMalformedResponse):

        flowda._get_raw_html(payload)


# ==========================================
# RAW JSON PARSING TESTS
# ==========================================

def test_parse_raw_html_object():

    result = flowda._parse_raw_html(
        '{"id":550,"imdb_id":"tt0137523"}'
    )

    assert result == {
        "id": 550,
        "imdb_id": "tt0137523",
    }


def test_parse_raw_html_array():

    result = flowda._parse_raw_html(
        '[{"id":1},{"id":2}]'
    )

    assert result == [
        {"id": 1},
        {"id": 2},
    ]


def test_parse_raw_html_dict():

    result = flowda._parse_raw_html({
        "id": 550,
    })

    assert result == {
        "id": 550,
    }


def test_parse_raw_html_list():

    result = flowda._parse_raw_html([
        {"id": 1},
    ])

    assert result == [
        {"id": 1},
    ]


def test_parse_raw_html_removes_bom():

    result = flowda._parse_raw_html(
        '\ufeff{"id":550}'
    )

    assert result == {
        "id": 550,
    }


@pytest.mark.parametrize(
    "raw_html",
    [
        "",
        "   ",
        "<html>Not JSON</html>",
        "{invalid json}",
        "null",
        '"just a string"',
        "123",
        None,
        123,
    ],
)
def test_invalid_raw_html_raises_error(raw_html):

    with pytest.raises(flowda.FlowdaMalformedResponse):

        flowda._parse_raw_html(raw_html)
      # ==========================================
# COMPLETE RESPONSE PARSING TESTS
# ==========================================

def test_parse_flowda_response_success():

    payload = make_payload(
        raw_html='{"id":550,"imdb_id":"tt0137523"}'
    )

    result = flowda._parse_flowda_response(payload)

    assert result == {
        "id": 550,
        "imdb_id": "tt0137523",
    }


def test_parse_flowda_response_top_level_output():

    payload = make_payload(
        raw_html='{"id":550}',
        output_location="top",
    )

    result = flowda._parse_flowda_response(payload)

    assert result == {
        "id": 550,
    }


def test_non_dictionary_payload_is_rejected():

    with pytest.raises(flowda.FlowdaMalformedResponse):

        flowda._parse_flowda_response([])


def test_missing_data_object_is_rejected():

    with pytest.raises(flowda.FlowdaMalformedResponse):

        flowda._parse_flowda_response({
            "success": True,
        })


def test_unsuccessful_flowda_extraction_is_rejected():

    payload = make_payload(
        success=False,
        upstream_status=200,
    )

    with pytest.raises(flowda.FlowdaServiceError):

        flowda._parse_flowda_response(payload)


@pytest.mark.parametrize(
    "status",
    [
        400,
        401,
        403,
        404,
        429,
        500,
        502,
    ],
)
def test_upstream_http_errors_are_detected(status):

    payload = make_payload(
        success=False,
        upstream_status=status,
    )

    with pytest.raises(flowda.FlowdaUpstreamError) as error:

        flowda._parse_flowda_response(payload)

    assert error.value.upstream_status_code == status


# ==========================================
# BASIC EXTRACT TESTS
# ==========================================

@pytest.mark.asyncio
async def test_extract_success(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
        ],
        [
            FakeResponse(
                payload=make_payload()
            ),
        ],
    )

    result = await flowda.extract(
        "https://api.themoviedb.org/3/movie/550/external_ids"
    )

    assert result == {
        "id": 550,
        "imdb_id": "tt0137523",
    }

    assert len(state["client"].calls) == 1

    assert len(state["success_calls"]) == 1

    assert len(state["failure_calls"]) == 0


@pytest.mark.asyncio
async def test_extract_sends_correct_flowda_request(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "test-secret"),
        ],
        [
            FakeResponse(
                payload=make_payload()
            ),
        ],
    )

    upstream_url = (
        "https://api.themoviedb.org/3/movie/550/external_ids"
    )

    await flowda.extract(upstream_url)

    call = state["client"].calls[0]

    assert call["url"] == (
        "https://openapi.flowda.ai/v1/extract"
    )

    assert call["headers"] == {
        "Authorization": "Bearer test-secret",
        "Content-Type": "application/json",
    }

    assert call["json"] == {
        "url": upstream_url,
        "formats": ["raw_html"],
        "max_age_ms": 0,
    }


@pytest.mark.asyncio
async def test_extract_returns_json_array(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
        ],
        [
            FakeResponse(
                payload=make_payload(
                    raw_html='[{"id":1},{"id":2}]'
                )
            ),
        ],
    )

    result = await flowda.extract(
        "https://example.com/api"
    )

    assert result == [
        {"id": 1},
        {"id": 2},
    ]


# ==========================================
# FLOWDA API KEY ROTATION TESTS
# ==========================================

@pytest.mark.asyncio
async def test_401_retries_with_another_key(monkeypatch):

    key_one = make_key(
        "FLOWDA_KEY_1",
        "secret-one",
    )

    key_two = make_key(
        "FLOWDA_KEY_2",
        "secret-two",
    )

    state = install_flowda(
        monkeypatch,
        [key_one, key_two],
        [
            FakeResponse(
                status_code=401,
                payload={},
            ),
            FakeResponse(
                payload=make_payload()
            ),
        ],
    )

    result = await flowda.extract(
        "https://example.com/api"
    )

    assert result["imdb_id"] == "tt0137523"

    assert len(state["client"].calls) == 2

    assert state["client"].calls[0]["headers"]["Authorization"] == (
        "Bearer secret-one"
    )

    assert state["client"].calls[1]["headers"]["Authorization"] == (
        "Bearer secret-two"
    )

    assert state["failure_calls"][0]["status_code"] == 401

    assert state["success_calls"] == [key_two]


@pytest.mark.asyncio
async def test_429_retries_with_another_key(monkeypatch):

    key_one = make_key(
        "FLOWDA_KEY_1",
        "secret-one",
    )

    key_two = make_key(
        "FLOWDA_KEY_2",
        "secret-two",
    )

    state = install_flowda(
        monkeypatch,
        [key_one, key_two],
        [
            FakeResponse(
                status_code=429,
                headers={
                    "Retry-After": "60",
                },
            ),
            FakeResponse(
                payload=make_payload()
            ),
        ],
    )

    result = await flowda.extract(
        "https://example.com/api"
    )

    assert result["id"] == 550

    assert len(state["client"].calls) == 2

    assert state["failure_calls"][0]["retry_after"] == "60"


@pytest.mark.asyncio
async def test_500_retries_with_another_key(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            FakeResponse(status_code=500),
            FakeResponse(payload=make_payload()),
        ],
    )

    result = await flowda.extract(
        "https://example.com/api"
    )

    assert result["id"] == 550

    assert len(state["client"].calls) == 2


@pytest.mark.asyncio
async def test_failed_key_is_not_reused_in_retry_cycle(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
            make_key("FLOWDA_KEY_3", "secret-three"),
        ],
        [
            FakeResponse(status_code=401),
            FakeResponse(status_code=429),
            FakeResponse(payload=make_payload()),
        ],
    )

    await flowda.extract(
        "https://example.com/api"
    )

    assert len(state["client"].calls) == 3

    assert state["selection_calls"][0] == set()

    assert state["selection_calls"][1] == {
        "FLOWDA_KEY_1"
    }

    assert state["selection_calls"][2] == {
        "FLOWDA_KEY_1",
        "FLOWDA_KEY_2",
    }


@pytest.mark.asyncio
async def test_max_attempts_are_respected(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
            make_key("FLOWDA_KEY_3", "secret-three"),
        ],
        [
            FakeResponse(status_code=500),
            FakeResponse(status_code=500),
            FakeResponse(payload=make_payload()),
        ],
    )

    monkeypatch.setattr(
        flowda,
        "MAX_FLOWDA_ATTEMPTS",
        2,
    )

    with pytest.raises(flowda.FlowdaHTTPError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert len(state["client"].calls) == 2


@pytest.mark.asyncio
async def test_invalid_max_attempts_falls_back_to_one(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            FakeResponse(status_code=500),
            FakeResponse(payload=make_payload()),
        ],
    )

    monkeypatch.setattr(
        flowda,
        "MAX_FLOWDA_ATTEMPTS",
        "invalid",
    )

    with pytest.raises(flowda.FlowdaHTTPError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert len(state["client"].calls) == 1


@pytest.mark.asyncio
async def test_max_attempts_are_capped_at_ten(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key(
                f"FLOWDA_KEY_{index}",
                f"secret-{index}",
            )
            for index in range(1, 12)
        ],
        [
            FakeResponse(status_code=500)
            for _ in range(10)
        ],
    )

    monkeypatch.setattr(
        flowda,
        "MAX_FLOWDA_ATTEMPTS",
        100,
    )

    with pytest.raises(flowda.FlowdaHTTPError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert len(state["client"].calls) == 10
  # ==========================================
# HTTP ERROR HANDLING TESTS
# ==========================================

@pytest.mark.asyncio
async def test_403_does_not_retry(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            FakeResponse(status_code=403),
            FakeResponse(payload=make_payload()),
        ],
    )

    with pytest.raises(flowda.FlowdaHTTPError) as error:

        await flowda.extract(
            "https://example.com/api"
        )

    assert error.value.status_code == 403

    assert len(state["client"].calls) == 1


@pytest.mark.asyncio
async def test_404_does_not_retry(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            FakeResponse(status_code=404),
        ],
    )

    with pytest.raises(flowda.FlowdaHTTPError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert len(state["client"].calls) == 1


@pytest.mark.asyncio
async def test_invalid_outer_json_raises_error(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
        ],
        [
            FakeResponse(
                json_error=ValueError("Invalid JSON")
            ),
        ],
    )

    with pytest.raises(flowda.FlowdaMalformedResponse):

        await flowda.extract(
            "https://example.com/api"
        )

    assert len(state["client"].calls) == 1

    assert state["success_calls"] == []

    assert state["failure_calls"] == []


@pytest.mark.asyncio
async def test_malformed_flowda_payload_raises_error(monkeypatch):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
        ],
        [
            FakeResponse(
                payload={
                    "data": {
                        "success": True,
                    }
                }
            ),
        ],
    )

    with pytest.raises(flowda.FlowdaMalformedResponse):

        await flowda.extract(
            "https://example.com/api"
        )

    assert state["success_calls"] == []

    assert state["failure_calls"] == []


# ==========================================
# UPSTREAM ERROR HANDLING TESTS
# ==========================================

@pytest.mark.asyncio
async def test_upstream_404_does_not_rotate_flowda_key(
    monkeypatch,
):

    key = make_key(
        "FLOWDA_KEY_1",
        "secret-one",
    )

    state = install_flowda(
        monkeypatch,
        [
            key,
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            FakeResponse(
                payload=make_payload(
                    raw_html='{"success":false}',
                    success=False,
                    upstream_status=404,
                )
            ),
        ],
    )

    with pytest.raises(flowda.FlowdaUpstreamError) as error:

        await flowda.extract(
            "https://example.com/api"
        )

    assert error.value.upstream_status_code == 404

    assert state["success_calls"] == [key]

    assert state["failure_calls"] == []

    assert len(state["client"].calls) == 1


@pytest.mark.asyncio
async def test_upstream_401_is_not_treated_as_flowda_key_failure(
    monkeypatch,
):

    key = make_key(
        "FLOWDA_KEY_1",
        "secret-one",
    )

    state = install_flowda(
        monkeypatch,
        [key],
        [
            FakeResponse(
                payload=make_payload(
                    success=False,
                    upstream_status=401,
                )
            ),
        ],
    )

    with pytest.raises(flowda.FlowdaUpstreamError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert state["success_calls"] == [key]

    assert state["failure_calls"] == []


@pytest.mark.asyncio
async def test_upstream_500_is_not_treated_as_flowda_failure(
    monkeypatch,
):

    key = make_key(
        "FLOWDA_KEY_1",
        "secret-one",
    )

    state = install_flowda(
        monkeypatch,
        [key],
        [
            FakeResponse(
                payload=make_payload(
                    success=False,
                    upstream_status=500,
                )
            ),
        ],
    )

    with pytest.raises(flowda.FlowdaUpstreamError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert state["success_calls"] == [key]

    assert state["failure_calls"] == []


# ==========================================
# NETWORK ERROR TESTS
# ==========================================

@pytest.mark.asyncio
async def test_network_failure_retries_with_another_key(
    monkeypatch,
):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            httpx.ConnectError("Connection failed"),
            FakeResponse(payload=make_payload()),
        ],
    )

    result = await flowda.extract(
        "https://example.com/api"
    )

    assert result["id"] == 550

    assert len(state["client"].calls) == 2

    assert state["failure_calls"][0]["status_code"] is None


@pytest.mark.asyncio
async def test_network_failure_after_all_attempts(
    monkeypatch,
):

    state = install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
            make_key("FLOWDA_KEY_2", "secret-two"),
        ],
        [
            httpx.ConnectError("First failure"),
            httpx.ConnectError("Second failure"),
        ],
    )

    monkeypatch.setattr(
        flowda,
        "MAX_FLOWDA_ATTEMPTS",
        2,
    )

    with pytest.raises(flowda.FlowdaTransportError):

        await flowda.extract(
            "https://example.com/api"
        )

    assert len(state["client"].calls) == 2


@pytest.mark.asyncio
async def test_non_request_error_is_not_silently_retried(
    monkeypatch,
):

    install_flowda(
        monkeypatch,
        [
            make_key("FLOWDA_KEY_1", "secret-one"),
        ],
        [
            RuntimeError("Unexpected programming error"),
        ],
    )

    with pytest.raises(RuntimeError):

        await flowda.extract(
            "https://example.com/api"
        )


# ==========================================
# KEY AVAILABILITY TESTS
# ==========================================

@pytest.mark.asyncio
async def test_no_api_keys_configured(monkeypatch):

    async def no_keys(**kwargs):

        raise flowda.NoAPIKeysConfigured()

    monkeypatch.setattr(
        flowda,
        "get_flowda_key",
        no_keys,
    )

    monkeypatch.setattr(
        flowda,
        "_get_client",
        lambda: FakeClient(),
    )

    with pytest.raises(flowda.FlowdaKeyUnavailable):

        await flowda.extract(
            "https://example.com/api"
        )


@pytest.mark.asyncio
async def test_no_available_key_preserves_retry_after(
    monkeypatch,
):

    async def no_available_keys(**kwargs):

        raise make_no_available_key(45)

    monkeypatch.setattr(
        flowda,
        "get_flowda_key",
        no_available_keys,
    )

    monkeypatch.setattr(
        flowda,
        "_get_client",
        lambda: FakeClient(),
    )

    with pytest.raises(flowda.FlowdaKeyUnavailable) as error:

        await flowda.extract(
            "https://example.com/api"
        )

    assert error.value.retry_after_seconds == 45


# ==========================================
# FETCH JSON COMPATIBILITY TEST
# ==========================================

@pytest.mark.asyncio
async def test_fetch_json_calls_extract(monkeypatch):

    expected = {
        "id": 550,
        "imdb_id": "tt0137523",
    }

    calls = []

    async def fake_extract(url):

        calls.append(url)

        return expected

    monkeypatch.setattr(
        flowda,
        "extract",
        fake_extract,
    )

    result = await flowda.fetch_json(
        "https://example.com/api"
    )

    assert result == expected

    assert calls == [
        "https://example.com/api"
  ]
