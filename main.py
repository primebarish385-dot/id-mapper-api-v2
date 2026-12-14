import logging

from contextlib import asynccontextmanager

from fastapi import FastAPI

from config import (
    APP_NAME,
    APP_ENVIRONMENT,
    LOG_LEVEL,
)

from cache import close_cache_client

from key_manager import close_key_manager

from flowda import close_flowda_client

from routes.tmdb_imdb import router as tmdb_router

from routes.anilist_mal import router as anilist_router


# ==========================================
# LOGGING CONFIGURATION
# ==========================================

LOG_FORMAT = (
    "%(asctime)s | "
    "%(levelname)s | "
    "%(name)s | "
    "%(message)s"
)

# Resolve the configured logging level safely.
# Invalid values automatically fall back to INFO.

LOG_LEVEL_VALUE = logging.getLevelName(
    LOG_LEVEL
)

if not isinstance(LOG_LEVEL_VALUE, int):
    LOG_LEVEL_VALUE = logging.INFO


logging.basicConfig(
    level=LOG_LEVEL_VALUE,
    format=LOG_FORMAT,
)

logger = logging.getLogger(__name__)


# ==========================================
# CLIENT SHUTDOWN HELPER
# ==========================================

async def _close_client(
    name: str,
    close_function,
) -> None:
    """
    Close an HTTP client safely.

    Failure to close one client must not prevent
    the remaining clients from shutting down.
    """

    try:

        await close_function()

        logger.info(
            "%s client closed.",
            name,
        )

    except Exception as exc:

        logger.error(
            "%s client shutdown failed: %s",
            name,
            type(exc).__name__,
        )


# ==========================================
# APPLICATION LIFESPAN
# ==========================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manage application startup and shutdown.

    Startup:
        Initialize application lifecycle.

    Shutdown:
        Close reusable HTTP clients safely.

    The finally block guarantees that cleanup
    is attempted even when application execution
    exits because of an exception.
    """

    logger.info(
        "%s starting | environment=%s",
        APP_NAME,
        APP_ENVIRONMENT,
    )

    try:

        yield

    finally:

        logger.info(
            "%s shutting down.",
            APP_NAME,
        )

        # --------------------------------------
        # Close Redis cache client
        # --------------------------------------

        await _close_client(
            "Cache",
            close_cache_client,
        )

        # --------------------------------------
        # Close key manager Redis client
        # --------------------------------------

        await _close_client(
            "Key manager",
            close_key_manager,
        )

        # --------------------------------------
        # Close Flowda HTTP client
        # --------------------------------------

        await _close_client(
            "Flowda",
            close_flowda_client,
        )

        logger.info(
            "%s shutdown completed.",
            APP_NAME,
        )


# ==========================================
# FASTAPI APPLICATION
# ==========================================

app = FastAPI(
    title=APP_NAME,
    description=(
        "Dynamic ID Mapping API supporting "
        "TMDB to IMDb and AniList to MyAnimeList "
        "through Kitsu, with Redis caching."
    ),
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)


# ==========================================
# REGISTER API ROUTES
# ==========================================

app.include_router(
    tmdb_router
)

app.include_router(
    anilist_router
)


# ==========================================
# ROOT ENDPOINT
# ==========================================

@app.get(
    "/",
    tags=["System"],
    summary="API information",
)
async def root():
    """
    Return basic API information.
    """

    return {
        "success": True,
        "name": APP_NAME,
        "version": "1.0.0",
        "environment": APP_ENVIRONMENT,
        "status": "online",
        "endpoints": {
            "tmdb_to_imdb": (
                "/map/tmdb-imdb/{type}/{id}"
            ),
            "anilist_to_mal": (
                "/map/anilist-mal/{id}"
            ),
            "health": "/health",
            "documentation": "/docs",
        },
    }


# ==========================================
# HEALTH / KEEP-ALIVE ENDPOINT
# ==========================================

@app.get(
    "/health",
    tags=["System"],
    summary="Health check",
)
async def health():
    """
    Lightweight liveness endpoint.

    Designed for:
        - UptimeRobot
        - Cron-job.org
        - Render monitoring

    Does not call Flowda or Redis.
    """

    return {
        "success": True,
        "status": "alive",
        "service": APP_NAME,
    }
