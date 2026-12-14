import time

import pytest
import pytest_asyncio
import httpx


# ==========================================
# FASTAPI TEST CLIENT
# ==========================================

@pytest_asyncio.fixture
async def client():
    """
    Create an asynchronous HTTP client for testing
    FastAPI endpoints without starting a real server.
    """

    from main import app

    transport = httpx.ASGITransport(
        app=app
    )

    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as test_client:

        yield test_client


# ==========================================
# FAKE REDIS IMPLEMENTATION
# ==========================================

class FakeRedis:
    """
    Lightweight in-memory Redis simulator.

    Supported commands:

        GET
        SET
        DEL
        EVAL
        PING
        HGETALL
        HSET

    This is used for isolated automated tests.
    It does not connect to Upstash.
    """

    def __init__(self):

        self.values = {}

        self.hashes = {}

        self.expirations = {}

    # --------------------------------------
    # EXPIRATION HANDLER
    # --------------------------------------

    def _is_expired(self, key: str) -> bool:

        expires_at = self.expirations.get(key)

        if expires_at is None:
            return False

        if time.monotonic() >= expires_at:

            self.values.pop(key, None)

            self.hashes.pop(key, None)

            self.expirations.pop(key, None)

            return True

        return False

    # --------------------------------------
    # REDIS COMMAND EXECUTOR
    # --------------------------------------

    async def execute(self, command: list):

        if not isinstance(command, list) or not command:
            raise ValueError("Invalid Redis command.")

        operation = str(command[0]).upper()

        # ==================================
        # PING
        # ==================================

        if operation == "PING":

            return "PONG"

        # ==================================
        # GET
        # ==================================

        if operation == "GET":

            if len(command) != 2:
                raise ValueError("Invalid GET command.")

            key = str(command[1])

            if self._is_expired(key):
                return None

            return self.values.get(key)

        # ==================================
        # SET
        # ==================================

        if operation == "SET":

            if len(command) < 3:
                raise ValueError("Invalid SET command.")

            key = str(command[1])

            value = str(command[2])

            options = [
                str(item).upper()
                for item in command[3:]
            ]

            # Handle NX option.

            if "NX" in options:

                if key in self.values:

                    if not self._is_expired(key):
                        return None

            # Store value.

            self.values[key] = value

            # Handle EX option.

            if "EX" in options:

                ex_index = options.index("EX")

                ttl = int(
                    command[3 + ex_index + 1]
                )

                self.expirations[key] = (
                    time.monotonic() + ttl
                )

            else:

                self.expirations.pop(
                    key,
                    None,
                )

            return "OK"

        # ==================================
        # DEL
        # ==================================

        if operation == "DEL":

            if len(command) < 2:
                raise ValueError("Invalid DEL command.")

            deleted = 0

            for raw_key in command[1:]:

                key = str(raw_key)

                existed = (
                    key in self.values
                    or key in self.hashes
                )

                self.values.pop(key, None)

                self.hashes.pop(key, None)

                self.expirations.pop(key, None)

                if existed:
                    deleted += 1

            return deleted

        # ==================================
        # EVAL
        # ==================================

        if operation == "EVAL":

            if len(command) < 5:
                raise ValueError("Invalid EVAL command.")

            key = str(command[3])

            expected_token = str(command[4])

            if self._is_expired(key):
                return 0

            current_token = self.values.get(key)

            if current_token == expected_token:

                self.values.pop(key, None)

                self.expirations.pop(key, None)

                return 1

            return 0

        # ==================================
        # HGETALL
        # ==================================

        if operation == "HGETALL":

            if len(command) != 2:
                raise ValueError("Invalid HGETALL command.")

            key = str(command[1])

            stored_hash = self.hashes.get(
                key,
                {},
            )

            result = []

            for field, value in stored_hash.items():

                result.append(field)

                result.append(value)

            return result

        # ==================================
        # HSET
        # ==================================

        if operation == "HSET":

            if len(command) != 4:
                raise ValueError("Invalid HSET command.")

            key = str(command[1])

            field = str(command[2])

            value = str(command[3])

            if key not in self.hashes:

                self.hashes[key] = {}

            is_new = (
                field not in self.hashes[key]
            )

            self.hashes[key][field] = value

            return 1 if is_new else 0

        # ==================================
        # UNSUPPORTED COMMAND
        # ==================================

        raise NotImplementedError(
            f"Unsupported Redis command: {operation}"
        )


# ==========================================
# FAKE REDIS FIXTURE
# ==========================================

@pytest.fixture
def fake_redis(monkeypatch):
    """
    Replace real Redis command executors with FakeRedis.

    Both cache.py and key_manager.py use the same
    simulated Redis storage.

    Also enables Redis-dependent route locking.
    """

    import cache
    import key_manager

    import routes.tmdb_imdb as tmdb_routes
    import routes.anilist_mal as anilist_routes

    redis = FakeRedis()

    # Replace Redis command execution.

    monkeypatch.setattr(
        cache,
        "_redis_command",
        redis.execute,
    )

    monkeypatch.setattr(
        key_manager,
        "_redis_command",
        redis.execute,
    )

    # Enable Redis branches in route modules.

    monkeypatch.setattr(
        tmdb_routes,
        "is_redis_configured",
        lambda: True,
    )

    monkeypatch.setattr(
        anilist_routes,
        "is_redis_configured",
        lambda: True,
    )

    # Reset local key-manager state.

    key_manager._local_states.clear()

    yield redis

    key_manager._local_states.clear()


# ==========================================
# TMDB SAMPLE RESPONSES
# ==========================================

@pytest.fixture
def tmdb_movie_response():

    return {
        "id": 550,
        "imdb_id": "tt0137523",
    }


@pytest.fixture
def tmdb_tv_response():

    return {
        "id": 1399,
        "imdb_id": "tt0944947",
    }


# ==========================================
# KITSU SAMPLE RESPONSES
# ==========================================

@pytest.fixture
def kitsu_anilist_response():

    return {
        "data": [
            {
                "id": "mapping-1",
                "type": "mappings",
                "attributes": {
                    "externalSite": "anilist/anime",
                    "externalId": "154587",
                },
                "relationships": {
                    "item": {
                        "data": {
                            "type": "anime",
                            "id": "46474",
                        }
                    }
                },
            }
        ]
    }


@pytest.fixture
def kitsu_mal_response():

    return {
        "data": [
            {
                "id": "mapping-2",
                "type": "mappings",
                "attributes": {
                    "externalSite": "myanimelist/anime",
                    "externalId": "52991",
                },
            }
        ]
    }


# ==========================================
# MIXED KITSU MAPPING RESPONSE
# ==========================================

@pytest.fixture
def kitsu_mixed_mapping_response():

    return {
        "data": [
            {
                "id": "mapping-mal",
                "type": "mappings",
                "attributes": {
                    "externalSite": "myanimelist/anime",
                    "externalId": "52991",
                },
            },
            {
                "id": "mapping-other",
                "type": "mappings",
                "attributes": {
                    "externalSite": "myanimelist/manga",
                    "externalId": "12345",
                },
            },
            {
                "id": "mapping-anilist",
                "type": "mappings",
                "attributes": {
                    "externalSite": "anilist/anime",
                    "externalId": "154587",
                },
            },
        ]
  }
