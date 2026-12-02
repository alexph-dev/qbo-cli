"""Staff-cash booking guard.

When a profile sets ``staff_cash_account_pattern``, a transaction write that
touches a matching account needs ``--source`` linking a message in one of the
profile's ``staff_cash_chats``. Creates of Payment and SalesReceipt that
deposit into staff cash can also use messages from ``staff_cash_receipt_chats``.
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
RECEIPT_ENTITIES = frozenset({"payment", "salesreceipt"})
UPDATE_FIELDS = frozenset({"id", "synctoken", "sparse"})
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


def _staff_cash_accounts(client: QBOClient, refs: list[dict], pattern: re.Pattern[str]) -> dict[str, str | None]:
    """Return staff-cash names by id and mark unresolved references with None.

    Account ids are resolved to FullyQualifiedName with one read query.
    """
    ids = {str(ref.get("value", "")) for ref in refs}
    numeric_ids = sorted(i for i in ids if i.isdigit())
    names: dict[str, str] = {}
    if numeric_ids:
        id_list = ", ".join(f"'{i}'" for i in numeric_ids)
        rows = client.query(f"select Id, FullyQualifiedName from Account where Id in ({id_list})")
        names = {str(row["Id"]): row["FullyQualifiedName"] for row in rows if row.get("FullyQualifiedName")}
    return {
        account_id: names.get(account_id)
        for account_id in ids
        if account_id not in names or pattern.search(names[account_id])
    }


def _receipt_deposit_ref(txn: dict) -> dict | None:
    """Return the deposit reference for an unambiguous receipt create body."""
    fields = [key.lower() for key in txn]
    if UPDATE_FIELDS.intersection(fields) or RECEIPT_ENTITIES.intersection(fields):
        return None
    deposit = txn.get("DepositToAccountRef")
    if fields.count("deposittoaccountref") != 1 or not isinstance(deposit, dict):
        return None
    if sum(key.lower() == "value" for key in deposit) != 1 or "value" not in deposit:
        return None
    return deposit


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


def _guard_one(client: QBOClient, entity: str, body: dict, source: str | None, *, create: bool) -> None:
    """Guard one transaction write; see :func:`guard_write`."""
    config = client.config
    pattern = config.staff_cash_account_pattern
    if pattern and not entity.isalpha():
        die(f"Refusing write to '{entity}': unrecognised entity name.")
    kind = entity.lower()
    if kind not in GUARDED_ENTITIES or not (pattern or source):
        return
    txn = _unwrap(entity, body)
    chat_id = chat_id_from_link(source) if source else None
    check_pattern = pattern if chat_id not in config.staff_cash_chats else None
    stored = _stored(client, entity, txn) if check_pattern or (source and "PrivateNote" not in txn) else {}
    if check_pattern:
        refs = [*_account_refs(txn), *_account_refs(stored)]
        touched = _staff_cash_accounts(client, refs, re.compile(check_pattern)) if refs else {}
        deposit = None
        if create and kind in RECEIPT_ENTITIES and chat_id in config.staff_cash_receipt_chats:
            deposit = _receipt_deposit_ref(txn)
        receipt_allowed = (
            deposit is not None
            and touched.get(str(deposit["value"])) is not None
            and all(ref is deposit or str(ref.get("value", "")) not in touched for ref in refs)
        )
        if touched and not receipt_allowed:
            names = sorted(
                name if name is not None else f"unresolved account id '{account_id}'"
                for account_id, name in touched.items()
            )
            die(
                f"Refusing {entity} write: it touches staff cash ({'; '.join(names)}).\n"
                "Pass --source <t.me link> to the message in an allowed booking chat (staff_cash_chats)"
                + (f"; '{source}' is not in an allowed chat." if source else ".")
            )
    if source:
        _append_source(txn, stored, source)


def guard_write(
    client: QBOClient,
    entity: str,
    body: dict,
    source: str | None,
    *,
    create: bool = False,
) -> None:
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
        create: Whether the command and route permit a create. Each batch item
            derives this from its own operation.

    Raises:
        SystemExit: Via ``die`` when staff cash is touched without an allowed
            source. No check runs when the profile has no pattern.
    """
    if entity.lower() != "batch":
        _guard_one(client, entity, body, source, create=create)
        return
    items = body.get("BatchItemRequest")
    if client.config.staff_cash_account_pattern and not (isinstance(items, list) and items):
        die("Refusing batch write: body has no BatchItemRequest items to check.")
    for item in items or []:
        operation = str(item.get("operation", "")).lower()
        if sum(key.lower() == "operation" for key in item) > 1:
            operation = ""
        if operation in UNGUARDED_OPERATIONS:
            continue
        for key, value in item.items():
            if isinstance(value, dict):
                _guard_one(client, key, value, source, create=operation == "create")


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
    target, _ = raw_write_route(method, path)
    return target


def raw_write_route(method: str, path: str) -> tuple[str | None, bool]:
    """Classify a raw CLI route for the staff-cash guard.

    Args:
        method: HTTP method.
        path: API path after the realm, optionally with a query string.

    Returns:
        Guard target and whether the route can create a top-level receipt.
        See :func:`raw_write_target` for the target conventions.
    """
    if method.upper() != "POST":
        return None, False
    target, _, query = path.partition("?")
    if not _PLAIN_PATH.fullmatch(target):
        return target, False
    route = target.strip("/")
    entity = route.split("/", 1)[0]
    params = parse_qsl(query, keep_blank_values=True)
    operations = [value.lower() for key, value in params if key.lower() == "operation"]
    if entity.lower() != "batch" and len(operations) == 1 and operations[0] in UNGUARDED_OPERATIONS:
        return None, False
    create = (
        route == entity
        and (not operations or operations == ["create"])
        and all(key.lower() in {"operation", "minorversion", "requestid"} for key, _ in params)
    )
    return entity, create
