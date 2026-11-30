"""
MongoDB Client

Async Motor client initialisation and collection accessors.
"""

import logging
from datetime import timezone
from typing import Optional
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase, AsyncIOMotorCollection
from fastapi import HTTPException

from ..config.settings import (
    MONGODB_URL,
    MONGODB_DB_NAME,
    MONGODB_LAYER3_COLLECTION,
    MONGODB_LAYER2_COLLECTION,
    MONGODB_TLS_INSECURE,
)

logger = logging.getLogger(__name__)

_motor_client: Optional[AsyncIOMotorClient] = None
_db: Optional[AsyncIOMotorDatabase] = None


async def init_mongo_client() -> None:
    """Connect to MongoDB and verify the connection with a ping."""
    global _motor_client, _db
    # tz_aware: datetimes read back from Mongo carry UTC tzinfo instead of being
    # naive. Without it, timestamps serialize to offset-less ISO strings (e.g.
    # "2026-07-13T10:00:00"), which browsers parse as LOCAL time — `allocated_at`
    # would display shifted by the viewer's UTC offset. Mongo stores all
    # datetimes as UTC, so this is lossless.
    client_kwargs = {"tz_aware": True, "tzinfo": timezone.utc}
    if MONGODB_TLS_INSECURE:
        # Equivalent of "verify: false" — keep TLS encryption but skip
        # server certificate / hostname verification.
        client_kwargs["tls"] = True
        client_kwargs["tlsAllowInvalidCertificates"] = True
        logger.warning(
            "MONGODB_TLS_INSECURE is enabled — connecting to MongoDB WITHOUT "
            "TLS certificate verification. Do not use this in production."
        )
    _motor_client = AsyncIOMotorClient(MONGODB_URL, **client_kwargs)
    # Ping verifies the connection is reachable before we proceed
    await _motor_client.admin.command("ping")
    _db = _motor_client[MONGODB_DB_NAME]
    logger.info(f"MongoDB connected — database: {MONGODB_DB_NAME}")


async def close_mongo_client() -> None:
    """Close the Motor client."""
    global _motor_client, _db
    if _motor_client:
        _motor_client.close()
        _motor_client = None
        _db = None
        logger.info("MongoDB client closed")


def get_db() -> AsyncIOMotorDatabase:
    """Return the active database. Raises RuntimeError if not initialised."""
    if _db is None:
        raise RuntimeError("MongoDB client not initialised — call init_mongo_client() first")
    return _db


def get_segments_collection() -> AsyncIOMotorCollection:
    """Return the segments collection."""
    return get_db()[MONGODB_LAYER3_COLLECTION]


def get_layer2_collection() -> AsyncIOMotorCollection:
    """Return the layer 2 collection (one document per storage system)."""
    return get_db()[MONGODB_LAYER2_COLLECTION]
