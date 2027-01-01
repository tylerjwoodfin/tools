"""Hours asleep per night, in MongoDB.

Database ``sleep``, collection ``nights``, on the same server as Cabinet. One
document per night, keyed by the date the night ended. The data stays in Mongo:
nothing here writes to this repo.
"""

from __future__ import annotations

from datetime import datetime, timezone

DB_NAME = "sleep"
COLLECTION = "nights"


def connect():
    """The ``nights`` collection on Cabinet's MongoDB server."""
    # pylint: disable=import-outside-toplevel  # lazy: tests skip Cabinet and Mongo
    from cabinet import Cabinet
    from pymongo import MongoClient

    uri = (getattr(Cabinet(), "mongodb_connection_string", None) or "").strip()
    if not uri:
        raise RuntimeError("Cabinet has no mongodb_connection_string")
    return MongoClient(uri, serverSelectionTimeoutMS=5000)[DB_NAME][COLLECTION]


def save_night(nights, night: str, hours: float, source: str) -> None:
    """Store one night. Saving the same date again replaces it."""
    nights.replace_one(
        {"_id": night},
        {
            "_id": night,
            "hours": round(hours, 4),
            "source": source,
            "updated_at": datetime.now(timezone.utc),
        },
        upsert=True,
    )
