"""Tests for the staff-cash booking-source guard."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from unittest.mock import patch

import pytest

from qbo_cli.auth import TokenManager
from qbo_cli.client import QBOClient
from qbo_cli.commands import cmd_create, cmd_raw, cmd_update
from qbo_cli.config import Config
from qbo_cli.staff_cash import chat_id_from_link, raw_write_target
from tests.conftest import make_args

WriteHandler = Callable[[argparse.Namespace, Config, TokenManager], None]

ACCOUNTS = {
    "90001": "[Owner Priv]:Owner Cash",
    "90002": "Main Bank",
    "90003": "Ops:Jane Cash",
    "90004": "Ops:Mia Cash",
    "90005": "Ops:Leo Cash [Crew]",
    "90006": "Ops:Kai Cash [Crew]",
    "90007": "Ops:Ann Cash [Desk]",
    "90008": "Repairs",
}
SLIP_CHAT_LINK = "https://t.me/c/1111111111/1200"
ALLOWED_CHATS = frozenset({"-1001111111111", "-1002222222222", "123456789"})
ACCOUNT_PATTERN = r"^(?!\[Owner Priv\]).*\bCash(?: \[[^\]]+\])?$"
ACCOUNTING_TOPIC_LINK = "https://t.me/c/2222222222/590/592"
OPERATIONS_CHAT_LINK = "https://t.me/c/1234567890/77"
RECEIPT_CHAT_LINK = "https://t.me/c/3333333333/26"


def _fake_request(method, path, params=None, json_body=None, raw_response=False):
    """Answer account lookups from ACCOUNTS; echo writes back."""
    if method == "GET" and path == "query":
        ids = re.findall(r"'(\d+)'", params["query"])
        rows = [{"Id": i, "FullyQualifiedName": ACCOUNTS[i]} for i in ids if i in ACCOUNTS]
        return {"QueryResponse": {"Account": rows}}
    if method == "GET" and path in {"payment/8", "salesreceipt/8"}:
        entity = "Payment" if path == "payment/8" else "SalesReceipt"
        return {entity: {"Id": "8", "DepositToAccountRef": {"value": "90003"}}}
    if method == "GET" and path == "purchase/7":
        return {"Purchase": {"Id": "7", "AccountRef": {"value": "90003"}}}
    if method == "GET" and path == "vendorcredit/9":
        return {"VendorCredit": {"Id": "9", "PrivateNote": "stored note"}}
    if method == "GET" and path == "creditcardpayment/9":
        return {"CreditCardPayment": {"Id": "9", "Memo": "stored memo", "BankAccountRef": {"value": "90003"}}}
    if method == "GET":
        return {"Purchase": {"Id": "9", "PrivateNote": "stored note"}}
    return {"echo": json_body}


@pytest.fixture
def client(mock_client, fake_config):
    fake_config.staff_cash_chats = ALLOWED_CHATS
    fake_config.staff_cash_receipt_chats = frozenset({"-1003333333333"})
    fake_config.staff_cash_account_pattern = ACCOUNT_PATTERN
    mock_client.request.side_effect = _fake_request
    with patch("qbo_cli.cli_options.QBOClient", return_value=mock_client):
        yield mock_client


def _writes(client) -> list:
    return [c for c in client.request.call_args_list if c.args[0] == "POST"]


def _run(handler, client, fake_config, fake_token_mgr, body, **args):
    with (
        patch("qbo_cli.commands._read_stdin_json", return_value=body),
        patch("qbo_cli.commands._read_optional_stdin_json", return_value=body),
    ):
        handler(make_args(output="json", **args), fake_config, fake_token_mgr)


BARE_REF = {"Id": "5", "SyncToken": "0"}


def _credit_card_payment(account_id: str, memo: str | None = None) -> dict:
    body: dict = {
        "BankAccountRef": {"value": account_id},
        "CreditCardAccountRef": {"value": "90008"},
        "Amount": 500,
    }
    if memo is not None:
        body["Memo"] = memo
    return body


def _vendor_credit(account_id: str) -> dict:
    return {
        "VendorRef": {"value": "1"},
        "Line": [
            {
                "Amount": 500,
                "DetailType": "AccountBasedExpenseLineDetail",
                "AccountBasedExpenseLineDetail": {"AccountRef": {"value": account_id}},
            }
        ],
    }


def _refund_receipt(account_id: str, note: str | None = None) -> dict:
    body: dict = {
        "DepositToAccountRef": {"value": account_id},
        "Line": [{"Amount": 500, "DetailType": "SalesItemLineDetail"}],
    }
    if note is not None:
        body["PrivateNote"] = note
    return body


class TestRefuse:
    def test_staff_cash_without_source_refused_before_write(self, client, fake_config, fake_token_mgr, capsys):
        # Arrange
        body = _refund_receipt("90005")
        # Act
        with pytest.raises(SystemExit) as exc:
            _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="RefundReceipt")
        # Assert
        assert exc.value.code == 1
        assert "Ops:Leo Cash [Crew]" in capsys.readouterr().err
        assert _writes(client) == []

    def test_staff_cash_from_wrong_chat_refused(self, client, fake_config, fake_token_mgr, capsys):
        body = _refund_receipt("90003")
        with pytest.raises(SystemExit):
            _run(
                cmd_create,
                client,
                fake_config,
                fake_token_mgr,
                body,
                entity="SalesReceipt",
                source=OPERATIONS_CHAT_LINK,
            )
        assert "is not in an allowed chat" in capsys.readouterr().err
        assert _writes(client) == []

    def test_journal_entry_line_hit_refused(self, client, fake_config, fake_token_mgr):
        body = {
            "Line": [
                {"JournalEntryLineDetail": {"PostingType": "Debit", "AccountRef": {"value": "90008"}}},
                {"JournalEntryLineDetail": {"PostingType": "Credit", "AccountRef": {"value": "90004"}}},
            ]
        }
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="JournalEntry")
        assert _writes(client) == []

    @pytest.mark.parametrize("field", ["FromAccountRef", "ToAccountRef"])
    def test_transfer_side_refused(self, client, fake_config, fake_token_mgr, field):
        other = "ToAccountRef" if field == "FromAccountRef" else "FromAccountRef"
        body = {field: {"value": "90006"}, other: {"value": "90002"}, "Amount": 100}
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="Transfer")
        assert _writes(client) == []

    def test_purchase_header_account_refused_on_update(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "0", "AccountRef": {"value": "90007"}}
        with pytest.raises(SystemExit):
            _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="Purchase")
        assert _writes(client) == []

    def test_unresolved_account_fails_closed(self, client, fake_config, fake_token_mgr, capsys):
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("777"), entity="Deposit")
        assert "unresolved account id '777'" in capsys.readouterr().err
        assert _writes(client) == []

    def test_sparse_update_of_stored_staff_cash_refused(self, client, fake_config, fake_token_mgr):
        body = {"Id": "8", "SyncToken": "2", "sparse": True, "TotalAmt": 900}
        with pytest.raises(SystemExit):
            _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="Payment")
        assert _writes(client) == []

    def test_raw_batch_item_refused(self, client, fake_config, fake_token_mgr):
        body = {"BatchItemRequest": [{"bId": "1", "operation": "create", "RefundReceipt": _refund_receipt("90003")}]}
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert _writes(client) == []

    @pytest.mark.parametrize(
        "path",
        [
            "./refundreceipt",
            "x/../refundreceipt",
            "refundreceip%74",
            "refundreceipt?operation=void&operation=update",
            "x/%2e%2e/refundreceipt",
            "x/.%2E/refundreceipt",
            "x/%252e%252e/refundreceipt",
            "x\\..\\refundreceipt",
            "refundreceipt#/../x",
            "refundreceipt?operation=void&Operation=update",
            "refundreceipt?operation=void&operation",
            "refundreceipt//../x",
        ],
    )
    def test_raw_path_variants_refused(self, client, fake_config, fake_token_mgr, path):
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, _refund_receipt("90003"), method="POST", path=path)
        assert _writes(client) == []

    def test_batch_with_url_operation_still_guarded(self, client, fake_config, fake_token_mgr):
        body = {"BatchItemRequest": [{"bId": "1", "operation": "create", "Deposit": _refund_receipt("90003")}]}
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch?operation=delete")
        assert _writes(client) == []

    def test_batch_mixed_items_checked_per_item(self, client, fake_config, fake_token_mgr):
        body = {
            "BatchItemRequest": [
                {"bId": "1", "operation": "delete", "Deposit": _refund_receipt("90003")},
                {"bId": "2", "Query": "select * from Account"},
                {"bId": "3", "operation": "create", "Deposit": _refund_receipt("90004")},
            ]
        }
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert _writes(client) == []

    def test_batch_without_items_refused(self, client, fake_config, fake_token_mgr):
        body = {"batchItemRequest": [{"Deposit": _refund_receipt("90003")}]}
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert _writes(client) == []

    def test_non_alpha_entity_refused(self, client, fake_config, fake_token_mgr):
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("90003"), entity="RefundReceipt?")
        assert _writes(client) == []

    def test_raw_post_refused(self, client, fake_config, fake_token_mgr):
        with pytest.raises(SystemExit):
            _run(
                cmd_raw,
                client,
                fake_config,
                fake_token_mgr,
                _refund_receipt("90003"),
                method="post",
                path="refundreceipt?minorversion=75",
            )
        assert _writes(client) == []

    @pytest.mark.parametrize(
        "path",
        [
            "purchase?Operation=void",
            "purchase?operation=VOID",
            "purchase?%6fperation=void",
            "purchase?operation=void",
            "purchase?operation=delete",
            "purchase?operation=delete&%4Fperation=delete",
            "payment?operation=Void",
        ],
    )
    def test_raw_delete_or_void_with_money_payload_refused(self, client, fake_config, fake_token_mgr, path):
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, _refund_receipt("90003"), method="POST", path=path)
        assert _writes(client) == []

    def test_raw_void_of_unvoidable_entity_refused(self, client, fake_config, fake_token_mgr):
        with pytest.raises(SystemExit):
            _run(
                cmd_raw,
                client,
                fake_config,
                fake_token_mgr,
                {"Id": "7", "SyncToken": "1"},
                method="POST",
                path="purchase?operation=void",
            )
        assert _writes(client) == []

    @pytest.mark.parametrize("operation", ["VOID", "void", "Delete", "delete"])
    def test_batch_delete_or_void_with_money_payload_refused(self, client, fake_config, fake_token_mgr, operation):
        body = {"BatchItemRequest": [{"bId": "1", "operation": operation, "Purchase": _refund_receipt("90003")}]}
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert _writes(client) == []

    @pytest.mark.parametrize(
        ("handler", "entity", "body"),
        [
            (cmd_create, "CreditCardPayment", _credit_card_payment("90003")),
            (cmd_update, "CreditCardPayment", {"Id": "9", "SyncToken": "1", "sparse": True}),
            (cmd_create, "VendorCredit", _vendor_credit("90003")),
            (cmd_update, "VendorCredit", {"Id": "9", "SyncToken": "1", **_vendor_credit("90004")}),
        ],
    )
    def test_new_entities_without_source_refused(self, client, fake_config, fake_token_mgr, handler, entity, body):
        with pytest.raises(SystemExit):
            _run(handler, client, fake_config, fake_token_mgr, body, entity=entity)
        assert _writes(client) == []


class TestAllow:
    def test_allowed_chat_writes_and_records_source(self, client, fake_config, fake_token_mgr):
        body = _refund_receipt("90005", note="Refund guest")
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="RefundReceipt", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"Refund guest\n{SLIP_CHAT_LINK}"

    def test_accounting_topic_link_allowed_without_lookup(self, client, fake_config, fake_token_mgr):
        body = _refund_receipt("90003", note=f"see {ACCOUNTING_TOPIC_LINK}")
        _run(
            cmd_create,
            client,
            fake_config,
            fake_token_mgr,
            body,
            entity="SalesReceipt",
            source=ACCOUNTING_TOPIC_LINK,
        )
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"see {ACCOUNTING_TOPIC_LINK}"
        assert all(c.args[1] != "query" for c in client.request.call_args_list)

    def test_non_staff_account_without_source_allowed(self, client, fake_config, fake_token_mgr):
        _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("90002"), entity="SalesReceipt")
        (write,) = _writes(client)
        assert "PrivateNote" not in write.kwargs["json_body"]

    def test_owner_cash_is_not_staff_cash(self, client, fake_config, fake_token_mgr):
        _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("90001"), entity="Deposit")
        assert len(_writes(client)) == 1

    def test_unguarded_entity_skips_lookup(self, client, fake_config, fake_token_mgr):
        body = {"Name": "X", "AccountRef": {"value": "90003"}}
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="Item")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_update_appends_to_stored_note(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "1", "sparse": True, "AccountRef": {"value": "90003"}}
        _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="Purchase", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"stored note\n{SLIP_CHAT_LINK}"

    def test_raw_sparse_update_appends_to_stored_note(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "1", "sparse": True, "AccountRef": {"value": "90003"}}
        _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="purchase", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"stored note\n{SLIP_CHAT_LINK}"

    def test_wrapped_body_note_goes_inside(self, client, fake_config, fake_token_mgr):
        body = {"RefundReceipt": _refund_receipt("90003", note="x")}
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="RefundReceipt", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"] == {
            "RefundReceipt": {**_refund_receipt("90003"), "PrivateNote": f"x\n{SLIP_CHAT_LINK}"}
        }

    def test_link_prefix_in_note_is_not_a_match(self, client, fake_config, fake_token_mgr):
        body = _refund_receipt("90003", note=f"{SLIP_CHAT_LINK}0")
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="Deposit", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"{SLIP_CHAT_LINK}0\n{SLIP_CHAT_LINK}"

    def test_batch_of_non_staff_items_allowed(self, client, fake_config, fake_token_mgr):
        body = {
            "BatchItemRequest": [
                {"bId": "1", "operation": "delete", "Deposit": BARE_REF},
                {"bId": "2", "Query": "select * from Account"},
                {"bId": "3", "operation": "create", "Deposit": _refund_receipt("90002")},
            ]
        }
        _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert len(_writes(client)) == 1

    def test_raw_multi_segment_unguarded_path_allowed(self, client, fake_config, fake_token_mgr):
        _run(cmd_raw, client, fake_config, fake_token_mgr, {}, method="POST", path="invoice/12/send")
        assert len(_writes(client)) == 1

    def test_guard_off_without_configured_pattern(self, client, fake_config, fake_token_mgr):
        fake_config.staff_cash_account_pattern = None
        _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("90003"), entity="Deposit")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_profile_without_pattern_unchanged(self, client, fake_config, fake_token_mgr):
        fake_config.staff_cash_account_pattern = None
        _run(cmd_raw, client, fake_config, fake_token_mgr, _refund_receipt("90003"), method="POST", path="./deposit")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("salesreceipt?operation=void", BARE_REF),
            ("payment?operation=void", BARE_REF),
            ("invoice?operation=delete", BARE_REF),
            ("purchase?operation=delete&minorversion=75", {"Purchase": {**BARE_REF, "sparse": True}}),
        ],
    )
    def test_raw_bare_delete_or_void_not_guarded(self, client, fake_config, fake_token_mgr, path, body):
        _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path=path)
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_batch_bare_void_not_guarded(self, client, fake_config, fake_token_mgr):
        body = {"BatchItemRequest": [{"bId": "1", "operation": "void", "Payment": BARE_REF}]}
        _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_sparse_update_with_null_note_keeps_stored_note(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "1", "sparse": True, "PrivateNote": None}
        _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="Purchase", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"stored note\n{SLIP_CHAT_LINK}"

    def test_credit_card_payment_create_appends_to_memo(self, client, fake_config, fake_token_mgr):
        body = _credit_card_payment("90003", memo="Card payoff")
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="CreditCardPayment", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["Memo"] == f"Card payoff\n{SLIP_CHAT_LINK}"
        assert "PrivateNote" not in write.kwargs["json_body"]

    @pytest.mark.parametrize("memo", [{}, {"Memo": None}])
    def test_credit_card_payment_sparse_update_keeps_stored_memo(self, client, fake_config, fake_token_mgr, memo):
        body = {"Id": "9", "SyncToken": "1", "sparse": True, **memo}
        _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="CreditCardPayment", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["Memo"] == f"stored memo\n{SLIP_CHAT_LINK}"

    def test_vendor_credit_with_source_appends_to_private_note(self, client, fake_config, fake_token_mgr):
        _run(
            cmd_create,
            client,
            fake_config,
            fake_token_mgr,
            _vendor_credit("90003"),
            entity="VendorCredit",
            source=SLIP_CHAT_LINK,
        )
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == SLIP_CHAT_LINK

    def test_vendor_credit_update_with_source_appends_to_stored_note(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "1", **_vendor_credit("90003")}
        _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="VendorCredit", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"stored note\n{SLIP_CHAT_LINK}"


class ReceiptRunner(Protocol):
    """Run a write handler with a receipt chat as the default source."""

    def __call__(self, handler: WriteHandler, body: dict, /, **options: str) -> None:
        """Pass the payload and options to the handler under test."""


@pytest.fixture
def run_receipt_chat(client: QBOClient, fake_config: Config, fake_token_mgr: TokenManager) -> ReceiptRunner:
    """Adapt the write harness to default to the receipt-chat test link."""

    def run(handler: WriteHandler, body: dict, /, **options: str) -> None:
        options.setdefault("source", RECEIPT_CHAT_LINK)
        _run(handler, client, fake_config, fake_token_mgr, body, **options)

    return run


class TestReceiptChats:
    """Exercise the receipt-chat rule through the CLI write handlers."""

    @pytest.mark.parametrize("source", [RECEIPT_CHAT_LINK, SLIP_CHAT_LINK])
    def test_guest_payment_into_staff_cash(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        source: str,
    ) -> None:
        """Record invoice payment provenance from either allowlist."""
        body = {
            "CustomerRef": {"value": "51"},
            "DepositToAccountRef": {"value": "90003"},
            "TotalAmt": 1550,
            "Line": [
                {
                    "Amount": 1550,
                    "LinkedTxn": [{"TxnId": "42", "TxnType": "Invoice"}],
                }
            ],
            "PrivateNote": "Guest balance received",
        }

        run_receipt_chat(
            cmd_create,
            body,
            entity="Payment",
            source=source,
        )

        (write,) = _writes(client)
        assert write.args == ("POST", "payment")
        assert write.kwargs["json_body"]["PrivateNote"] == f"Guest balance received\n{source}"

    @pytest.mark.parametrize(
        ("handler", "options"),
        [
            (cmd_create, {"entity": "SalesReceipt"}),
            (cmd_raw, {"method": "POST", "path": "/salesreceipt/?minorversion=75"}),
        ],
    )
    def test_sales_receipt_into_staff_cash(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        handler: WriteHandler,
        options: dict[str, str],
    ) -> None:
        """Allow inbound sales receipts through the create and raw routes."""
        body = _refund_receipt("90003")

        run_receipt_chat(
            handler,
            body,
            **options,
        )

        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == RECEIPT_CHAT_LINK

    @pytest.mark.parametrize(
        ("entity", "field"),
        [
            ("RefundReceipt", "DepositToAccountRef"),
            ("Purchase", "AccountRef"),
            ("Transfer", "ToAccountRef"),
            ("Deposit", "DepositToAccountRef"),
            ("JournalEntry", "AccountRef"),
            ("Bill", "AccountRef"),
            ("BillPayment", "BankAccountRef"),
        ],
    )
    def test_other_entities_require_strict_source(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        entity: str,
        field: str,
    ) -> None:
        """Keep the ordinary source requirement for other entities."""
        body = {field: {"value": "90003"}}

        with pytest.raises(SystemExit):
            run_receipt_chat(
                cmd_create,
                body,
                entity=entity,
            )

        assert _writes(client) == []

    @pytest.mark.parametrize(
        ("handler", "options", "fields"),
        [
            (cmd_update, {"entity": "SalesReceipt"}, {"Id": "8", "SyncToken": "1"}),
            (cmd_update, {"entity": "SalesReceipt"}, {}),
            (cmd_create, {"entity": "SalesReceipt"}, {"Id": "8"}),
            (
                cmd_raw,
                {"method": "POST", "path": "salesreceipt"},
                {"Id": "8", "sparse": True},
            ),
            (cmd_raw, {"method": "POST", "path": "salesreceipt?operation=update"}, {}),
            (
                cmd_raw,
                {
                    "method": "POST",
                    "path": "salesreceipt?operation=create&Operation=update",
                },
                {},
            ),
            (cmd_raw, {"method": "POST", "path": "salesreceipt?include=void"}, {}),
            (cmd_raw, {"method": "POST", "path": "salesreceipt/8"}, {}),
            (cmd_raw, {"method": "POST", "path": "./salesreceipt"}, {}),
        ],
    )
    def test_update_or_ambiguous_request_requires_strict_source(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        handler: WriteHandler,
        options: dict[str, str],
        fields: dict[str, str | bool],
    ) -> None:
        """Withhold the receipt exception on update routes and bodies."""
        body = {**_refund_receipt("90003"), **fields}

        with pytest.raises(SystemExit):
            run_receipt_chat(
                handler,
                body,
                **options,
            )

        assert _writes(client) == []

    def test_raw_sparse_update_checks_stored_account(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
    ) -> None:
        """Find staff cash on the stored transaction of a sparse update."""
        body = {"Id": "8", "SyncToken": "1", "sparse": True, "TotalAmt": 1550}

        with pytest.raises(SystemExit):
            run_receipt_chat(
                cmd_raw,
                body,
                method="POST",
                path="payment",
            )

        assert _writes(client) == []

    @pytest.mark.parametrize("account_id", ["90002", "777"])
    def test_requires_resolved_staff_cash_deposit(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        account_id: str,
    ) -> None:
        """Require a confirmed staff-cash destination for the exception."""
        body = {
            "DepositToAccountRef": {"value": account_id},
            "Line": [{"AccountRef": {"value": "90003"}}],
        }

        with pytest.raises(SystemExit):
            run_receipt_chat(
                cmd_create,
                body,
                entity="SalesReceipt",
            )

        assert _writes(client) == []

    @pytest.mark.parametrize("line_account", ["90003", "90004", "777"])
    def test_receipt_chat_covers_only_the_deposit_ref(
        self, client: QBOClient, run_receipt_chat: ReceiptRunner, line_account: str
    ) -> None:
        """Require a strict source for a separate staff-cash or unknown reference."""
        body = {
            "DepositToAccountRef": {"value": "90003"},
            "Line": [
                {
                    "DetailType": "DiscountLineDetail",
                    "DiscountLineDetail": {"DiscountAccountRef": {"value": line_account}},
                }
            ],
        }

        with pytest.raises(SystemExit):
            run_receipt_chat(cmd_create, body, entity="SalesReceipt")

        assert _writes(client) == []

    @pytest.mark.parametrize(
        "strict_item",
        [
            {"operation": "create", "RefundReceipt": _refund_receipt("90003")},
            {"operation": "update", "SalesReceipt": {"Id": "8", "sparse": True}},
            {"operation": "update", "SalesReceipt": _refund_receipt("90003")},
            {
                "operation": "create",
                "SalesReceipt": {"Id": "8", **_refund_receipt("90003")},
            },
            {
                "operation": "create",
                "Operation": "update",
                "SalesReceipt": _refund_receipt("90003"),
            },
        ],
    )
    def test_mixed_batch_refused(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        strict_item: dict,
    ) -> None:
        """Refuse the whole batch when a separate item needs a strict source."""
        body = {
            "BatchItemRequest": [
                {"bId": "1", "operation": "create", "Payment": _refund_receipt("90003")},
                {"bId": "2", **strict_item},
            ],
        }

        with pytest.raises(SystemExit):
            run_receipt_chat(
                cmd_raw,
                body,
                method="POST",
                path="batch",
            )

        assert _writes(client) == []

    def test_receipt_batch_allowed(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
    ) -> None:
        """Apply the receipt exception only to the eligible batch item."""
        body = {
            "BatchItemRequest": [
                {
                    "bId": "1",
                    "operation": "create",
                    "SalesReceipt": _refund_receipt("90003"),
                },
                {
                    "bId": "2",
                    "operation": "create",
                    "Purchase": {"AccountRef": {"value": "90002"}},
                },
            ],
        }

        run_receipt_chat(
            cmd_raw,
            body,
            method="POST",
            path="batch",
        )

        (write,) = _writes(client)
        receipt, _ = write.kwargs["json_body"]["BatchItemRequest"]
        assert receipt["SalesReceipt"]["PrivateNote"] == RECEIPT_CHAT_LINK

    def test_missing_receipt_chat_key_fails_closed(
        self,
        client: QBOClient,
        run_receipt_chat: ReceiptRunner,
        fake_config: Config,
        tmp_path: Path,
    ) -> None:
        """Load an empty receipt allowlist when the profile omits the key."""
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({"prod": {"staff_cash_account_pattern": ACCOUNT_PATTERN}}))
        with patch("qbo_cli.config.CONFIG_PATH", cfg_file):
            fake_config.staff_cash_receipt_chats = Config("prod").staff_cash_receipt_chats

        with pytest.raises(SystemExit):
            run_receipt_chat(
                cmd_create,
                _refund_receipt("90003"),
                entity="Payment",
            )

        assert fake_config.staff_cash_receipt_chats == frozenset()
        assert _writes(client) == []


class TestHelpers:
    @pytest.mark.parametrize(
        ("link", "chat"),
        [
            ("https://t.me/c/2222222222/666", "-1002222222222"),
            ("t.me/c/2222222222/590/592", "-1002222222222"),
            ("https://t.me/c/1111111111/12?single", "-1001111111111"),
            ("https://t.me/somegroup/12", None),
            ("https://evil.example/t.me/c/2222222222/1", None),
        ],
    )
    def test_chat_id_from_link(self, link, chat):
        assert chat_id_from_link(link) == chat

    @pytest.mark.parametrize(
        ("name", "is_staff"),
        [
            ("Ops:Jane Cash", True),
            ("Ops:Mia Cash", True),
            ("Ops:Leo Cash [Crew]", True),
            ("[Crew]:Leo Cash", True),
            ("Leo Cash", True),
            ("[Owner Priv]:Owner Cash", False),
            ("Unapplied Cash Payment Income", False),
            ("Main Bank", False),
        ],
    )
    def test_default_pattern(self, name, is_staff):
        assert bool(re.search(ACCOUNT_PATTERN, name)) is is_staff

    @pytest.mark.parametrize(
        ("method", "path", "target"),
        [
            ("POST", "/purchase/", "purchase"),
            ("post", "purchase?operation=update", "purchase"),
            ("POST", "purchase?operation=delete", None),
            ("POST", "payment?operation=void", None),
            ("POST", "purchase?operation=void", "purchase"),
            ("POST", "payment?Operation=VOID", "payment"),
            ("POST", "payment?%6fperation=void", "payment"),
            ("POST", "batch?operation=delete", "batch"),
            ("POST", "x/../purchase", "x/../purchase"),
            ("POST", "../purchase", "../purchase"),
            ("POST", "invoice/12/send", "invoice"),
            ("POST", "purchase?operation=void&operation=update", "purchase"),
            ("GET", "purchase/9", None),
        ],
    )
    def test_raw_write_target(self, method, path, target):
        assert raw_write_target(method, path, BARE_REF) == target

    def test_raw_write_target_delete_with_payload_is_guarded(self):
        assert raw_write_target("POST", "purchase?operation=delete", _refund_receipt("90003")) == "purchase"

    def test_config_overrides(self, tmp_path: Path) -> None:
        """Read both allowlists and the pattern from the selected profile."""
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "prod": {
                        "staff_cash_chats": [-1001],
                        "staff_cash_receipt_chats": [-1002, "-1003"],
                        "staff_cash_account_pattern": "Petty",
                    }
                }
            )
        )
        with patch("qbo_cli.config.CONFIG_PATH", cfg_file):
            cfg = Config("prod")
        assert cfg.staff_cash_chats == frozenset({"-1001"})
        assert cfg.staff_cash_receipt_chats == frozenset({"-1002", "-1003"})
        assert cfg.staff_cash_account_pattern == "Petty"
