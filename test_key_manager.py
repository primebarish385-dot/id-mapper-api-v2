import json

import pytest

import key_manager

from key_manager import (
    NoAPIKeysConfigured,
    NoAvailableAPIKey,
)


# ==========================================
# TEST CONFIGURATION HELPERS
# ==========================================

def configure_tmdb_keys(monkeypatch, keys):
    """Configure numbered TMDB keys for testing."""

    for name in list(__import__("os").environ):

        if name.startswith("TMDB_KEY_"):
            monkeypatch.delenv(name, raising=False)

    for index, value in keys.items():

        monkeypatch.setenv(
            f"TMDB_KEY_{index}",
            value,
        )


def configure_flowda_keys(monkeypatch, keys):
    """Configure numbered Flowda keys for testing."""

    for name in list(__import__("os").environ):

        if name.startswith("FLOWDA_KEY_"):
            monkeypatch.delenv(name, raising=False)

    for index, value in keys.items():

        monkeypatch.setenv(
            f"FLOWDA_KEY_{index}",
            value,
        )


# ==========================================
# DYNAMIC KEY DISCOVERY TESTS
# ==========================================

def test_tmdb_dynamic_key_detection(
    monkeypatch,
    fake_redis,
):
    """Detect TMDB keys without a fixed key limit."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-key-one",
            2: "tmdb-key-two",
            10: "tmdb-key-ten",
            25: "tmdb-key-twenty-five",
        },
    )

    keys = key_manager.get_tmdb_keys()

    assert len(keys) == 4

    assert [
        key.name for key in keys
    ] == [
        "TMDB_KEY_1",
        "TMDB_KEY_2",
        "TMDB_KEY_10",
        "TMDB_KEY_25",
    ]


def test_flowda_dynamic_key_detection(
    monkeypatch,
    fake_redis,
):
    """Detect multiple Flowda keys."""

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-key-one",
            5: "flowda-key-five",
            11: "flowda-key-eleven",
        },
    )

    keys = key_manager.get_flowda_keys()

    assert len(keys) == 3

    assert [
        key.name for key in keys
    ] == [
        "FLOWDA_KEY_1",
        "FLOWDA_KEY_5",
        "FLOWDA_KEY_11",
    ]


def test_keys_are_sorted_numerically(
    monkeypatch,
    fake_redis,
):
    """Key ordering must be numeric, not alphabetical."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "key-one",
            2: "key-two",
            10: "key-ten",
        },
    )

    keys = key_manager.get_tmdb_keys()

    assert [
        key.name for key in keys
    ] == [
        "TMDB_KEY_1",
        "TMDB_KEY_2",
        "TMDB_KEY_10",
    ]


def test_empty_keys_are_ignored(
    monkeypatch,
    fake_redis,
):
    """Empty environment variables must not become usable keys."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "valid-key",
            2: "",
            3: "   ",
        },
    )

    keys = key_manager.get_tmdb_keys()

    assert len(keys) == 1

    assert keys[0].value == "valid-key"


def test_zero_index_is_ignored(
    monkeypatch,
    fake_redis,
):
    """Numbered keys must start from index 1."""

    configure_tmdb_keys(
        monkeypatch,
        {
            0: "invalid-zero-key",
            1: "valid-key",
        },
    )

    keys = key_manager.get_tmdb_keys()

    assert len(keys) == 1

    assert keys[0].name == "TMDB_KEY_1"


def test_duplicate_key_values_are_ignored(
    monkeypatch,
    fake_redis,
):
    """Duplicate secret values should not be loaded twice."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "same-secret",
            2: "same-secret",
            3: "different-secret",
        },
    )

    keys = key_manager.get_tmdb_keys()

    assert len(keys) == 2

    assert [
        key.value for key in keys
    ] == [
        "same-secret",
        "different-secret",
    ]


# ==========================================
# API KEY SELECTION TESTS
# ==========================================

@pytest.mark.asyncio
async def test_random_tmdb_key_selection(
    monkeypatch,
    fake_redis,
):
    """Select one configured TMDB key."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
            2: "tmdb-two",
        },
    )

    selected = await key_manager.get_tmdb_key()

    assert selected.name in {
        "TMDB_KEY_1",
        "TMDB_KEY_2",
    }

    assert selected.value in {
        "tmdb-one",
        "tmdb-two",
    }


@pytest.mark.asyncio
async def test_random_flowda_key_selection(
    monkeypatch,
    fake_redis,
):
    """Select one configured Flowda key."""

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-one",
            2: "flowda-two",
        },
    )

    selected = await key_manager.get_flowda_key()

    assert selected.name in {
        "FLOWDA_KEY_1",
        "FLOWDA_KEY_2",
    }


@pytest.mark.asyncio
async def test_excluded_key_is_not_selected(
    monkeypatch,
    fake_redis,
):
    """Excluded keys must not be selected again."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
            2: "tmdb-two",
        },
    )

    first = await key_manager.get_tmdb_key()

    second = await key_manager.get_tmdb_key(
        exclude={first.name}
    )

    assert second.name != first.name


@pytest.mark.asyncio
async def test_no_keys_configured(
    monkeypatch,
    fake_redis,
):
    """Missing keys should raise a clear exception."""

    configure_tmdb_keys(
        monkeypatch,
        {},
    )

    with pytest.raises(NoAPIKeysConfigured):

        await key_manager.get_tmdb_key()


@pytest.mark.asyncio
async def test_all_keys_excluded(
    monkeypatch,
    fake_redis,
):
    """No available key should raise an exception."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
            2: "tmdb-two",
        },
    )

    with pytest.raises(NoAvailableAPIKey):

        await key_manager.get_tmdb_key(
            exclude={
                "TMDB_KEY_1",
                "TMDB_KEY_2",
            }
        )


@pytest.mark.asyncio
async def test_tmdb_and_flowda_keys_are_independent(
    monkeypatch,
    fake_redis,
):
    """TMDB and Flowda must use separate key pools."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-secret",
        },
    )

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-secret",
        },
    )

    tmdb_key = await key_manager.get_tmdb_key()

    flowda_key = await key_manager.get_flowda_key()

    assert tmdb_key.value == "tmdb-secret"

    assert flowda_key.value == "flowda-secret"

    assert tmdb_key.value != flowda_key.value


# ==========================================
# KEY FAILURE TESTS
# ==========================================

@pytest.mark.asyncio
async def test_401_disables_invalid_key(
    monkeypatch,
    fake_redis,
):
    """HTTP 401 must disable the invalid key."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "invalid-key",
            2: "valid-key",
        },
    )

    key = await key_manager.get_tmdb_key()

    result = await key_manager.report_tmdb_failure(
        key,
        status_code=401,
    )

    assert result == "disabled"

    # Disabled key must not be selected.

    next_key = await key_manager.get_tmdb_key()

    assert next_key.name != key.name


@pytest.mark.asyncio
async def test_401_disables_only_the_failing_key(
    monkeypatch,
    fake_redis,
):
    """One invalid key should not disable other keys."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "key-one",
            2: "key-two",
            3: "key-three",
        },
    )

    first_key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        first_key,
        status_code=401,
    )

    remaining_keys = []

    for _ in range(2):

        selected = await key_manager.get_tmdb_key(
            exclude={
                first_key.name,
                *remaining_keys,
            }
        )

        remaining_keys.append(
            selected.name
        )

    assert len(set(remaining_keys)) == 2

    assert first_key.name not in remaining_keys


@pytest.mark.asyncio
async def test_401_disabled_key_stays_disabled_after_success_report(
    monkeypatch,
    fake_redis,
):
    """A permanently disabled key must not be re-enabled by success."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "invalid-key",
            2: "valid-key",
        },
    )

    key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        key,
        status_code=401,
    )

    result = await key_manager.report_tmdb_success(
        key
    )

    assert result is False

    next_key = await key_manager.get_tmdb_key()

    assert next_key.name != key.name


# ==========================================
# RATE LIMIT / COOLDOWN TESTS
# ==========================================

@pytest.mark.asyncio
async def test_429_creates_cooldown(
    monkeypatch,
    fake_redis,
):
    """HTTP 429 should temporarily exclude a key."""

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-one",
            2: "flowda-two",
        },
    )

    key = await key_manager.get_flowda_key()

    result = await key_manager.report_flowda_failure(
        key,
        status_code=429,
        retry_after="60",
    )

    assert result == "cooldown"

    next_key = await key_manager.get_flowda_key()

    assert next_key.name != key.name


@pytest.mark.asyncio
async def test_retry_after_is_respected(
    monkeypatch,
    fake_redis,
):
    """Retry-After must determine cooldown duration."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
        },
    )

    key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        key,
        status_code=429,
        retry_after="120",
    )

    with pytest.raises(NoAvailableAPIKey) as error:

        await key_manager.get_tmdb_key()

    assert error.value.retry_after_seconds is not None

    assert 1 <= error.value.retry_after_seconds <= 120


@pytest.mark.asyncio
async def test_retry_after_is_capped(
    monkeypatch,
    fake_redis,
):
    """Cooldown must not exceed the configured maximum."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
        },
    )

    key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        key,
        status_code=429,
        retry_after="9999",
    )

    with pytest.raises(NoAvailableAPIKey) as error:

        await key_manager.get_tmdb_key()

    assert error.value.retry_after_seconds <= 300


@pytest.mark.asyncio
async def test_transient_failure_creates_short_cooldown(
    monkeypatch,
    fake_redis,
):
    """Temporary server errors should create a short cooldown."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
            2: "tmdb-two",
        },
    )

    key = await key_manager.get_tmdb_key()

    result = await key_manager.report_tmdb_failure(
        key,
        status_code=500,
    )

    assert result == "transient"

    next_key = await key_manager.get_tmdb_key()

    assert next_key.name != key.name


# ==========================================
# NON-RETRYABLE RESPONSE TESTS
# ==========================================

@pytest.mark.asyncio
async def test_403_does_not_disable_key(
    monkeypatch,
    fake_redis,
):
    """HTTP 403 should be classified, not disabled."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
        },
    )

    key = await key_manager.get_tmdb_key()

    result = await key_manager.report_tmdb_failure(
        key,
        status_code=403,
    )

    assert result == "forbidden"

    selected = await key_manager.get_tmdb_key()

    assert selected.name == key.name


@pytest.mark.asyncio
async def test_404_does_not_disable_key(
    monkeypatch,
    fake_redis,
):
    """A missing mapping is not an invalid API key."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
        },
    )

    key = await key_manager.get_tmdb_key()

    result = await key_manager.report_tmdb_failure(
        key,
        status_code=404,
    )

    assert result == "not_found"

    selected = await key_manager.get_tmdb_key()

    assert selected.name == key.name


@pytest.mark.asyncio
async def test_other_client_error_does_not_disable_key(
    monkeypatch,
    fake_redis,
):
    """A non-authentication client error must not disable a key."""

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-one",
        },
    )

    key = await key_manager.get_flowda_key()

    result = await key_manager.report_flowda_failure(
        key,
        status_code=400,
    )

    assert result == "not_key_failure"

    selected = await key_manager.get_flowda_key()

    assert selected.name == key.name


# ==========================================
# SUCCESS RECOVERY TESTS
# ==========================================

@pytest.mark.asyncio
async def test_success_resets_temporary_failures(
    monkeypatch,
    fake_redis,
):
    """Successful requests should clear cooldown and failures."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
        },
    )

    key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        key,
        status_code=500,
    )

    # Clear the temporary cooldown by reporting success.

    result = await key_manager.report_tmdb_success(
        key
    )

    assert result is True

    selected = await key_manager.get_tmdb_key()

    assert selected.name == key.name


# ==========================================
# KEY ROTATION AFTER ENVIRONMENT CHANGE
# ==========================================

@pytest.mark.asyncio
async def test_changed_key_value_resets_old_state(
    monkeypatch,
    fake_redis,
):
    """
    Replacing a key value under the same environment
    variable name must ignore the previous disabled state.
    """

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "old-secret",
        },
    )

    old_key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        old_key,
        status_code=401,
    )

    # Simulate replacing the key in Render Dashboard.

    monkeypatch.setenv(
        "TMDB_KEY_1",
        "new-secret",
    )

    new_key = await key_manager.get_tmdb_key()

    assert new_key.name == "TMDB_KEY_1"

    assert new_key.value == "new-secret"


# ==========================================
# REDIS STATE STORAGE TESTS
# ==========================================

@pytest.mark.asyncio
async def test_key_health_is_saved_in_redis(
    monkeypatch,
    fake_redis,
):
    """Key health state should be stored in Redis."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
        },
    )

    key = await key_manager.get_tmdb_key()

    await key_manager.report_tmdb_failure(
        key,
        status_code=401,
    )

    redis_key = (
        f"{key_manager.KEY_STATE_PREFIX}tmdb"
    )

    stored = fake_redis.hashes.get(
        redis_key,
        {},
    )

    assert key.name in stored

    state = json.loads(
        stored[key.name]
    )

    assert state["disabled"] is True

    # Actual API secret must not be stored.

    assert "tmdb-one" not in stored[key.name]


@pytest.mark.asyncio
async def test_key_state_survives_local_state_reset(
    monkeypatch,
    fake_redis,
):
    """Redis state should be usable after local state is cleared."""

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-one",
            2: "flowda-two",
        },
    )

    key = await key_manager.get_flowda_key()

    await key_manager.report_flowda_failure(
        key,
        status_code=401,
    )

    # Simulate a fresh application process.

    key_manager._local_states.clear()

    selected = await key_manager.get_flowda_key()

    assert selected.name != key.name


# ==========================================
# REDIS FAILURE FALLBACK TESTS
# ==========================================

@pytest.mark.asyncio
async def test_key_manager_falls_back_when_redis_fails(
    monkeypatch,
):
    """
    The key manager should remain usable when
    Upstash is unavailable.
    """

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-one",
            2: "tmdb-two",
        },
    )

    async def failing_redis_command(command):

        raise RuntimeError(
            "Simulated Upstash failure."
        )

    monkeypatch.setattr(
        key_manager,
        "_redis_command",
        failing_redis_command,
    )

    key = await key_manager.get_tmdb_key()

    result = await key_manager.report_tmdb_failure(
        key,
        status_code=401,
    )

    assert result == "disabled"

    # Local state should still prevent reuse.

    selected = await key_manager.get_tmdb_key()

    assert selected.name != key.name


# ==========================================
# KEY MANAGER HEALTH TEST
# ==========================================

def test_key_manager_health_summary(
    monkeypatch,
    fake_redis,
):
    """Health summary must not expose API secrets."""

    configure_tmdb_keys(
        monkeypatch,
        {
            1: "tmdb-secret",
        },
    )

    configure_flowda_keys(
        monkeypatch,
        {
            1: "flowda-secret",
            2: "flowda-secret-two",
        },
    )

    health = key_manager.get_key_manager_health()

    assert health["tmdb_configured"] == 1

    assert health["flowda_configured"] == 2

    assert health["redis_configured"] is True

    assert "tmdb-secret" not in str(health)

    assert "flowda-secret" not in str(health)
