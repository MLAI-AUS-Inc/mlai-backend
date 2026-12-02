"""Connection checks shared by production deployment and the managed database runtime."""

import ipaddress
import re
from urllib.parse import parse_qs, unquote, urlsplit


CA_PATH = "/run/secrets/backend_postgres_ca"


def endpoint(url):
    """Return the PostgreSQL host, port and database, excluding credentials."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or 5432
        database = unquote(parts.path.removeprefix("/"))
    except ValueError:
        raise ValueError("Invalid PostgreSQL endpoint in DATABASE_URL") from None
    if parts.scheme not in {"postgres", "postgresql"} or not host or not database or "/" in database:
        raise ValueError("DATABASE_URL must specify a PostgreSQL host and database")
    if {"host", "hostaddr", "port", "dbname", "service"} & parse_qs(parts.query, keep_blank_values=True).keys():
        raise ValueError("DATABASE_URL query parameters cannot override the database endpoint")
    return host, port, database


def validate_external(env):
    """Require the independently configured managed hostname and authenticated TLS."""
    url = env.get("DATABASE_URL", "")
    host, _, _ = endpoint(url)
    expected = env.get("MLAI_MANAGED_DATABASE_HOST", "").lower()
    labels = host.split(".")
    if (host != expected or len(labels) < 2 or host.endswith((".localhost", ".localdomain"))
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                   for label in labels)):
        raise ValueError("DATABASE_URL must match the managed database DNS hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("Use the managed database DNS hostname for certificate verification")
    # Never let a query override the authority, credentials, database or transport.
    parts = urlsplit(url)
    options = parse_qs(parts.query, keep_blank_values=True)
    if (set(options) - {"sslmode", "sslrootcert", "connect_timeout", "application_name"}
            or any(len(values) != 1 for values in options.values()) or parts.fragment
            or not parts.username or not parts.password
            or options.get("sslmode") != ["verify-full"]
            or options.get("sslrootcert") != [CA_PATH]):
        raise ValueError("Managed DATABASE_URL requires credentials, sslmode=verify-full and the mounted provider CA")
    if any(env.get(key) for key in ("PGSERVICE", "PGHOSTADDR")):
        raise ValueError("Managed connections cannot override the endpoint through libpq environment variables")
