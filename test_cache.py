import json
import time

import pytest

import cache


# ==========================================
# CACHE KEY GENERATION TESTS
# ==========================================

def test_tmdb_movie_cache_key():

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    assert key == "v1:map:tmdb:movie:550"


def test_tmdb_tv_cache_key():

    key = cache.generate_cache_key(
        "tmdb",
        "tv",
        1399,
    )

    assert key == "v1:map:tmdb:tv:1399"


def test_anilist_cache_key():

    key = cache.generate_cache_key(
        "anilist",
        154587,
    )

    assert key == "v1:map:anilist:154587"


def test_invalid_tmdb_type():

    with pytest.raises(ValueError):

        cache.generate_cache_key(
            "tmdb",
            "anime",
            550,
        )


def test_invalid_tmdb_id():

    with pytest.raises(ValueError):

        cache.generate_cache_key(
            "tmdb",
            "movie",
            "invalid",
        )


def test_invalid_anilist_id():

    with pytest.raises(ValueError):

        cache.generate_cache_key(
            "anilist",
            0,
        )


def test_unsupported_cache_source():

    with pytest.raises(ValueError):

        cache.generate_cache_key(
            "unknown",
            123,
        )


# ==========================================
# CACHE VERSION TESTS
# ==========================================

def test_cache_uses_current_version():

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    assert key.startswith("v1:map:")


def test_old_cache_version_is_rejected():

    old_key = "v1:map:tmdb:movie:550"

    with pytest.raises(ValueError):

        cache._validate_cache_key(
            old_key
        )


@pytest.mark.asyncio
async def test_version_bump_ignores_old_cache(
    fake_redis,
    monkeypatch,
):
    """
    Simulate a cache version upgrade from v1 to v2.

    Old v1 entries must not be returned by v2.
    """

    old_key = "v1:map:tmdb:movie:550"

    old_value = {
        "success": True,
        "target_id": "tt0137523",
    }

    # Insert an existing v1 entry.

    await fake_redis.execute([
        "SET",
        old_key,
        json.dumps(old_value),
        "EX",
        604800,
    ])

    # Simulate the application running v2.

    monkeypatch.setattr(
        cache,
        "CACHE_VERSION",
        "v2",
    )

    monkeypatch.setattr(
        cache,
        "CACHE_PREFIX",
        "v2:map:",
    )

    new_key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    assert new_key == "v2:map:tmdb:movie:550"

    # Old key must not be accessible through v2.

    result = await cache.get_cache(
        old_key
    )

    assert result is None

    # New version starts with a cache miss.

    result = await cache.get_cache(
        new_key
    )

    assert result is None


# ==========================================
# CACHE TTL TESTS
# ==========================================

def test_default_cache_ttl():

    assert cache.get_cache_ttl() == 604800


@pytest.mark.asyncio
async def test_default_cache_ttl_is_applied(
    fake_redis,
):
    """Successful mappings receive a 7-day TTL."""

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    result = await cache.set_cache(
        key,
        {
            "success": True,
            "target_id": "tt0137523",
        },
    )

    assert result is True

    expires_at = fake_redis.expirations.get(
        key
    )

    assert expires_at is not None

    remaining = (
        expires_at - time.monotonic()
    )

    assert 0 < remaining <= 604800


@pytest.mark.asyncio
async def test_custom_cache_ttl(
    fake_redis,
):
    """Custom TTL should be respected."""

    key = cache.generate_cache_key(
        "anilist",
        154587,
    )

    result = await cache.set_cache(
        key,
        {
            "success": True,
            "target_id": 52991,
        },
        ttl=120,
    )

    assert result is True

    expires_at = fake_redis.expirations.get(
        key
    )

    assert expires_at is not None

    remaining = (
        expires_at - time.monotonic()
    )

    assert 0 < remaining <= 120


@pytest.mark.asyncio
async def test_invalid_cache_ttl(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    result = await cache.set_cache(
        key,
        {
            "success": True,
        },
        ttl=0,
    )

    assert result is False


# ==========================================
# CACHE SET / GET TESTS
# ==========================================

@pytest.mark.asyncio
async def test_cache_set_and_get(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    mapping = {
        "success": True,
        "source": "tmdb",
        "target": "imdb",
        "type": "movie",
        "source_id": 550,
        "target_id": "tt0137523",
        "provider": "tmdb",
    }

    saved = await cache.set_cache(
        key,
        mapping,
    )

    assert saved is True

    retrieved = await cache.get_cache(
        key
    )

    assert retrieved == mapping


@pytest.mark.asyncio
async def test_cache_miss_returns_none(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "tv",
        1399,
    )

    result = await cache.get_cache(
        key
    )

    assert result is None


@pytest.mark.asyncio
async def test_cache_unicode_data(
    fake_redis,
):

    key = cache.generate_cache_key(
        "anilist",
        154587,
    )

    mapping = {
        "success": True,
        "title": "Frieren: Beyond Journey's End",
    }

    saved = await cache.set_cache(
        key,
        mapping,
    )

    assert saved is True

    retrieved = await cache.get_cache(
        key
    )

    assert retrieved == mapping


@pytest.mark.asyncio
async def test_cache_rejects_non_dictionary(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    result = await cache.set_cache(
        key,
        ["invalid", "cache", "data"],
    )

    assert result is False


@pytest.mark.asyncio
async def test_invalid_json_cache_returns_none(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    await fake_redis.execute([
        "SET",
        key,
        "not-valid-json",
    ])

    result = await cache.get_cache(
        key
    )

    assert result is None


# ==========================================
# CACHE DELETE TESTS
# ==========================================

@pytest.mark.asyncio
async def test_cache_delete(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    await cache.set_cache(
        key,
        {
            "success": True,
            "target_id": "tt0137523",
        },
    )

    deleted = await cache.delete_cache(
        key
    )

    assert deleted is True

    result = await cache.get_cache(
        key
    )

    assert result is None


@pytest.mark.asyncio
async def test_delete_nonexistent_cache(
    fake_redis,
):

    key = cache.generate_cache_key(
        "anilist",
        154587,
    )

    result = await cache.delete_cache(
        key
    )

    assert result is False


# ==========================================
# DISTRIBUTED LOCK TESTS
# ==========================================

@pytest.mark.asyncio
async def test_cache_lock_acquisition(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    token = await cache.acquire_lock(
        key
    )

    assert isinstance(token, str)

    assert len(token) > 10


@pytest.mark.asyncio
async def test_duplicate_lock_is_rejected(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    first_token = await cache.acquire_lock(
        key
    )

    second_token = await cache.acquire_lock(
        key
    )

    assert first_token is not None

    assert second_token is None


@pytest.mark.asyncio
async def test_lock_release(
    fake_redis,
):

    key = cache.generate_cache_key(
        "anilist",
        154587,
    )

    token = await cache.acquire_lock(
        key
    )

    assert token is not None

    released = await cache.release_lock(
        key,
        token,
    )

    assert released is True

    # Lock should be available again.

    new_token = await cache.acquire_lock(
        key
    )

    assert new_token is not None


@pytest.mark.asyncio
async def test_wrong_token_cannot_release_lock(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "tv",
        1399,
    )

    token = await cache.acquire_lock(
        key
    )

    assert token is not None

    released = await cache.release_lock(
        key,
        "wrong-token",
    )

    assert released is False

    # Original lock must remain active.

    another_token = await cache.acquire_lock(
        key
    )

    assert another_token is None


@pytest.mark.asyncio
async def test_invalid_lock_ttl(
    fake_redis,
):

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    token = await cache.acquire_lock(
        key,
        ttl=0,
    )

    assert token is None


# ==========================================
# REDIS HEALTH TESTS
# ==========================================

@pytest.mark.asyncio
async def test_cache_health(
    fake_redis,
):

    healthy = await cache.check_cache_health()

    assert healthy is True


@pytest.mark.asyncio
async def test_cache_failure_bypass(
    monkeypatch,
):
    """
    Redis failure must not crash cache operations.

    Cache functions should return safe fallback values.
    """

    async def failing_redis_command(command):

        raise RuntimeError(
            "Simulated Redis failure."
        )

    monkeypatch.setattr(
        cache,
        "_redis_command",
        failing_redis_command,
    )

    key = cache.generate_cache_key(
        "tmdb",
        "movie",
        550,
    )

    # GET should behave like a cache miss.

    result = await cache.get_cache(
        key
    )

    assert result is None

    # SET should fail safely.

    result = await cache.set_cache(
        key,
        {
            "success": True,
        },
    )

    assert result is False

    # DELETE should fail safely.

    result = await cache.delete_cache(
        key
    )

    assert result is False

    # Lock acquisition should fail safely.

    token = await cache.acquire_lock(
        key
    )

    assert token is None

    # Lock release should fail safely.

    released = await cache.release_lock(
        key,
        "test-token",
    )

    assert released is False

    # Health check should report failure.

    healthy = await cache.check_cache_health()

    assert healthy is False
