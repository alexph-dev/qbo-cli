"""Staff-cash booking guard.

When a profile sets ``staff_cash_account_pattern``, a transaction write that
touches a matching account needs ``--source`` linking a message in one of the
profile's ``staff_cash_chats``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

from qbo_cli.client import QBOClient
from qbo_cli.errors import die

GUARDED_ENTITIES = frozenset(
    {
        "purchase",
        "salesreceipt",
        "refundreceipt",
        "deposit",
        "transfer",
        "journalentry",
        "payment",
        "billpayment",
        "bill",
    }
)
UNGUARDED_OPERATIONS = frozenset({"delete", "void"})
_TME_PRIVATE_LINK = re.compile(r"^(?:https?://)?t\.me/c/(\d+)/\d+(?:/\d+)?/?$")


def chat_id_from_link(link: str) -> str | None:
    """Return the Bot API chat id of a private t.me message link.

    Args:
        link: ``t.me/c/<id>/<msg>`` or topic form ``t.me/c/<id>/<topic>/<msg>``.

    Returns:
        ``-100<id>`` for a parseable link, otherwise None.
    """
    match = _TME_PRIVATE_LINK.match(link.strip().split("?", 1)[0])
    return f"-100{match.group(1)}" if match else None


def _account_refs(node: object) -> Iterator[dict]:
    """Yield every ``*AccountRef`` object nested anywhere in a QBO body."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key.endswith("AccountRef") and isinstance(value, dict):
                yield value
            else:
                yield from _account_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _account_refs(item)


def _touched_staff_cash(client: QBOClient, body: dict, pattern: re.Pattern[str]) -> list[str]:
    """Return names of staff-cash accounts the body references.

    Account ids are resolved to FullyQualifiedName with one read query. An id
    that cannot be resolved is reported as touched (fail closed).
    """
    refs = list(_account_refs(body))
    ids = {str(ref.get("value", "")) for ref in refs}
    if not ids:
        return []
    numeric_ids = sorted(i for i in ids if i.isdigit())
    names: dict[str, str] = {}
    if numeric_ids:
        id_list = ", ".join(f"'{i}'" for i in numeric_ids)
        rows = client.query(f"select Id, FullyQualifiedName from Account where Id in ({id_list})")
        names = {str(row["Id"]): row.get("FullyQualifiedName", "") for row in rows}
    return sorted(
        names.get(i, f"unresolved account id '{i}'") for i in ids if i not in names or pattern.search(names[i])
    )


def _append_source(client: QBOClient, entity: str, body: dict, source: str, is_update: bool) -> None:
    """Append ``source`` to the body's PrivateNote unless already present."""
    note = body.get("PrivateNote")
    if note is None and is_update and body.get("Id"):
        current = client.get(entity, str(body["Id"]))
        stored = {key.lower(): value for key, value in current.items()}.get(entity.lower(), {})
        note = stored.get("PrivateNote")
    note = note or ""
    if source not in note:
        body["PrivateNote"] = f"{note}\n{source}" if note else source


def guard_write(
    client: QBOClient,
    entity: str,
    body: dict,
    source: str | None,
    *,
    is_update: bool,
) -> None:
    """Refuse a staff-cash write without an allowlisted source; record the source.

    Args:
        client: API client (used for account lookup and update note read).
        entity: QBO entity name as typed by the user.
        body: Request body; PrivateNote is updated in place.
        source: ``--source`` link, if given.
        is_update: True for updates, where an absent PrivateNote is read first.

    Raises:
        SystemExit: Via ``die`` when staff cash is touched without an allowed source.
            No check runs when the profile has no ``staff_cash_account_pattern``.
    """
    if entity.lower() not in GUARDED_ENTITIES:
        return
    config = client.config
    pattern = config.staff_cash_account_pattern
    if pattern and (not source or chat_id_from_link(source) not in config.staff_cash_chats):
        touched = _touched_staff_cash(client, body, re.compile(pattern))
        if touched:
            die(
                f"Refusing {entity} write: it touches staff cash ({'; '.join(touched)}).\n"
                "Pass --source <t.me link> to the message in an allowed booking chat (staff_cash_chats)"
                + (f"; '{source}' is not in an allowed chat." if source else ".")
            )
    if source:
        _append_source(client, entity, body, source, is_update)


def raw_write_target(method: str, path: str) -> tuple[str, bool] | None:
    """Return ``(entity, is_update)`` for a raw POST the guard must check.

    Args:
        method: HTTP method.
        path: API path after the realm, optionally with a query string.

    Returns:
        None for non-POST requests and delete/void operations.
    """
    if method.upper() != "POST":
        return None
    parts = urlsplit(path)
    operation = parse_qs(parts.query).get("operation", [""])[0].lower()
    if operation in UNGUARDED_OPERATIONS:
        return None
    return parts.path.strip("/").split("/", 1)[0], operation == "update"
