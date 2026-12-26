"""Read values out of the JSON we save, which may hold anything."""

from datetime import datetime


def mapping(value):
    """Return only objects, without coercing untrusted scalar aliases."""
    return value if isinstance(value, dict) else {}


def stamp(value):
    """Read an aware timestamp without treating an invalid value as fresh."""
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        return result if isinstance(result, datetime) and result.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None
