import os
import re
import ssl
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

_TABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}", re.ASCII)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_ROW_ID = 2**31 - 1


def validate_table_name(value: str) -> str:
    """Only allow unqualified identifiers in SQL table-name positions."""
    if not _TABLE_NAME.fullmatch(value):
        raise ValueError("Queue table names must be SQL identifiers of up to 63 ASCII characters")
    return value


def database_row_id(task_id: str | int) -> int | None:
    """Accept only valid row IDs before querying integer primary keys."""
    if type(task_id) is int:
        return task_id if 0 < task_id <= _MAX_ROW_ID else None
    if not isinstance(task_id, str):
        return None
    if not (0 < len(task_id) <= 10 and task_id.isascii() and task_id.isdecimal()):
        return None
    value = int(task_id)
    return value if 0 < value <= _MAX_ROW_ID else None


def postgres_connection_kwargs(dsn: str) -> dict[str, Any]:
    """Keep explicit asyncpg TLS settings and default remote connections to verify-full."""
    try:
        url = urlsplit(dsn)
        authority = url.netloc.rpartition("@")[2]
        options = parse_qs(url.query)
        host = unquote(url.hostname or "")
        if not authority:
            host = options.get("host", [os.getenv("PGHOST", "")])[-1]
    except ValueError:
        raise ValueError("Invalid PostgreSQL connection URL") from None

    kwargs: dict[str, Any] = {"dsn": dsn}
    if "sslmode" not in options and not os.getenv("PGSSLMODE"):
        local = (
            "," not in authority
            and "," not in host
            and (host in _LOCAL_HOSTS or host.startswith("/"))
        )
        if not local:
            kwargs["ssl"] = "verify-full"
    return kwargs


def mysql_connection_kwargs(dsn: str) -> dict[str, Any]:
    """Parse the MySQL DSN for both worker pools and the migration CLI."""
    try:
        url = urlsplit(dsn)
        if url.scheme != "mysql" or url.fragment:
            raise ValueError
        host = url.hostname or "localhost"
        port = url.port or 3306
    except ValueError:
        raise ValueError("Invalid MySQL connection URL") from None

    options = parse_qs(url.query, keep_blank_values=True)
    ssl_mode = options.get("ssl_mode", ["disable" if host in _LOCAL_HOSTS else "verify_identity"])
    ssl_ca = options.get("ssl_ca", [])
    if len(ssl_mode) != 1 or ssl_mode[0] not in {"disable", "verify_identity"}:
        raise ValueError("MySQL ssl_mode must be verify_identity or disable")
    if ssl_ca and (len(ssl_ca) != 1 or not ssl_ca[0] or ssl_mode[0] == "disable"):
        raise ValueError("MySQL ssl_ca requires a single CA file and ssl_mode=verify_identity")

    kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "user": unquote(url.username or "root"),
        "password": unquote(url.password or ""),
        "db": unquote(url.path.lstrip("/") or "test_db"),
    }
    if ssl_mode[0] == "verify_identity":
        kwargs["ssl"] = ssl.create_default_context(cafile=ssl_ca[0] if ssl_ca else None)
    return kwargs
