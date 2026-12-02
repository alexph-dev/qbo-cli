"""Staff-cash booking guard.

When a profile sets ``staff_cash_account_pattern``, a transaction write that
touches a matching account needs ``--source`` linking a message in one of the
profile's ``staff_cash_chats``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from urllib.parse import parse_qsl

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
_PLAIN_PATH = re.compile(r"/?[A-Za-z]+(?:/[A-Za-z0-9]+)*/?")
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


def _staff_cash_names(client: QBOClient, refs: list[dict], pattern: re.Pattern[str]) -> list[str]:
    """Return names of staff-cash accounts among ``refs``.

    Account ids are resolved to FullyQualifiedName with one read query. An id
    that cannot be resolved is reported as staff cash (fail closed).
    """
    ids = {str(ref.get("value", "")) for ref in refs}
    numeric_ids = sorted(i for i in ids if i.isdigit())
    names: dict[str, str] = {}
    if numeric_ids:
        id_list = ", ".join(f"'{i}'" for i in numeric_ids)
        rows = client.query(f"select Id, FullyQualifiedName from Account where Id in ({id_list})")
        names = {str(row["Id"]): row.get("FullyQualifiedName", "") for row in rows}
    return sorted(
        names.get(i, f"unresolved account id '{i}'") for i in ids if i not in names or pattern.search(names[i])
    )


def _unwrap(entity: str, body: dict) -> dict:
    """Return the entity object of a ``{"<Entity>": {...}}`` wrapped body, else the body."""
    if len(body) == 1:
        key, value = next(iter(body.items()))
        if key.lower() == entity.lower() and isinstance(value, dict):
            return value
    return body


def _stored(client: QBOClient, entity: str, txn: dict) -> dict:
    """Return the stored object for an update (body carries ``Id``), else ``{}``."""
    if not txn.get("Id"):
        return {}
    current = client.get(entity, str(txn["Id"]))
    return {key.lower(): value for key, value in current.items()}.get(entity.lower(), {})


def _append_source(txn: dict, stored: dict, source: str) -> None:
    """Append ``source`` to PrivateNote (body's, else stored) unless already present."""
    note = txn.get("PrivateNote")
    if note is None:
        note = stored.get("PrivateNote")
    note = note or ""
    if source not in note.split():
        txn["PrivateNote"] = f"{note}\n{source}" if note else source


def _guard_one(client: QBOClient, entity: str, body: dict, source: str | None) -> None:
    """Guard one transaction write; see :func:`guard_write`."""
    config = client.config
    pattern = config.staff_cash_account_pattern
    if pattern and not entity.isalpha():
        die(f"Refusing write to '{entity}': unrecognised entity name.")
    if entity.lower() not in GUARDED_ENTITIES or not (pattern or source):
        return
    txn = _unwrap(entity, body)
    needs_check = bool(pattern) and (not source or chat_id_from_link(source) not in config.staff_cash_chats)
    stored = _stored(client, entity, txn) if needs_check or (source and "PrivateNote" not in txn) else {}
    if needs_check:
        refs = [*_account_refs(txn), *_account_refs(stored)]
        touched = _staff_cash_names(client, refs, re.compile(str(pattern))) if refs else []
        if touched:
            die(
                f"Refusing {entity} write: it touches staff cash ({'; '.join(touched)}).\n"
                "Pass --source <t.me link> to the message in an allowed booking chat (staff_cash_chats)"
                + (f"; '{source}' is not in an allowed chat." if source else ".")
            )
    if source:
        _append_source(txn, stored, source)


def guard_write(client: QBOClient, entity: str, body: dict, source: str | None) -> None:
    """Refuse a staff-cash write without an allowlisted source; record the source.

    A write touches staff cash when any ``*AccountRef`` in the body, or in the
    stored object of an update (body carries ``Id``), resolves to an account
    matching the profile's ``staff_cash_account_pattern``. Batch requests are
    checked item by item.

    Args:
        client: API client (used for account and stored-object reads).
        entity: QBO entity name, or ``batch``.
        body: Request body; PrivateNote is updated in place.
        source: ``--source`` link, if given.

    Raises:
        SystemExit: Via ``die`` when staff cash is touched without an allowed
            source. No check runs when the profile has no pattern.
    """
    if entity.lower() != "batch":
        _guard_one(client, entity, body, source)
        return
    items = body.get("BatchItemRequest")
    if client.config.staff_cash_account_pattern and not (isinstance(items, list) and items):
        die("Refusing batch write: body has no BatchItemRequest items to check.")
    for item in items or []:
        if str(item.get("operation", "")).lower() in UNGUARDED_OPERATIONS:
            continue
        for key, value in item.items():
            if isinstance(value, dict):
                _guard_one(client, key, value, source)


def raw_write_target(method: str, path: str) -> str | None:
    """Return the entity path segment of a raw POST the guard must check.

    Args:
        method: HTTP method.
        path: API path after the realm, optionally with a query string.

    Returns:
        None for non-POST requests and pure delete/void operations on an entity.
        A path that is not plain letter/digit segments is returned whole, so the
        letters-only entity check refuses it while the guard is on.
    """
    if method.upper() != "POST":
        return None
    target, _, query = path.partition("?")
    if not _PLAIN_PATH.fullmatch(target):
        return target
    entity = target.strip("/").split("/", 1)[0]
    operations = [
        value.lower() for key, value in parse_qsl(query, keep_blank_values=True) if key.lower() == "operation"
    ]
    if entity.lower() != "batch" and len(operations) == 1 and operations[0] in UNGUARDED_OPERATIONS:
        return None
    return entity
