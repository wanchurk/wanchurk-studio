"""X-only, primary-database interlock. A reservation is not an organization or account grant."""

from contextlib import closing, contextmanager
from uuid import UUID, uuid4

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, NotSupportedError, connections
from django.db.utils import ConnectionHandler


@contextmanager
def _cursor():
    # Do not reuse the caller's connection, savepoint, pool or transaction snapshot.
    primary = connections[DEFAULT_DB_ALIAS].settings_dict
    options = {k: v for k, v in primary["OPTIONS"].items() if k != "pool"}
    config = {**primary, "OPTIONS": options, "AUTOCOMMIT": False, "CONN_MAX_AGE": 0}
    with closing(ConnectionHandler({DEFAULT_DB_ALIAS: config})[DEFAULT_DB_ALIAS]) as db:
        if db.vendor != "postgresql":
            raise NotSupportedError("X control requires the primary PostgreSQL database")
        with db.cursor() as cursor:
            yield cursor
        db.commit()  # closing without this commit rolls back; never release a ticket on error


def _state(cursor, *, write):
    # Never wait on locks held by the enclosing business transaction. No job/grant rows are touched.
    lock = " FOR UPDATE OF v, g NOWAIT" if write else " FOR SHARE OF v, g NOWAIT"
    cursor.execute(
        "SELECT v.is_visible, g.pending FROM social_accounts_platform_visibility v "
        "CROSS JOIN social_accounts_xoutboundcontrol g WHERE v.platform = %s AND g.id = 1" + lock,
        ["x"],
    )
    return cursor.fetchone()


def visible():
    try:
        with _cursor() as cursor:
            return _state(cursor, write=False) == (True, None)
    except DatabaseError:
        return False


def reserve():
    """Reserve one control slot before a single outbound step; return only after a confirmed commit."""
    from .x_channel import enabled

    try:
        if not enabled():
            return None
        with _cursor() as cursor:
            if _state(cursor, write=True) != (True, None):
                return None
            ticket = uuid4()
            cursor.execute("UPDATE social_accounts_xoutboundcontrol SET pending = %s WHERE id = 1", [ticket])
            if cursor.rowcount != 1:
                raise DatabaseError("X control unavailable")
        return ticket
    except DatabaseError:
        return None


def record_outcome(ticket, *, credits):
    """A known result retires only its own ticket. No code here ever sets the channel visible."""
    if not isinstance(ticket, UUID) or type(credits) is not bool:
        return False
    try:
        with _cursor() as cursor:
            state = _state(cursor, write=True)
            if state is None or state[1] != ticket:
                return False
            if credits and settings.STUDIO_X_SITEWIDE is True:
                cursor.execute(
                    "UPDATE social_accounts_platform_visibility SET is_visible = FALSE, updated_at = CURRENT_TIMESTAMP "
                    "WHERE platform = %s",
                    ["x"],
                )
                if cursor.rowcount != 1:
                    raise DatabaseError("X control unavailable")
            cursor.execute(
                "UPDATE social_accounts_xoutboundcontrol SET pending = NULL WHERE id = 1 AND pending = %s", [ticket]
            )
            if cursor.rowcount != 1:
                raise DatabaseError("X control unavailable")
        return True
    except DatabaseError:
        return False
