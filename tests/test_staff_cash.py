"""Tests for the staff-cash booking-source guard."""

from __future__ import annotations

import json
import re
from unittest.mock import patch

import pytest

from qbo_cli.commands import cmd_create, cmd_raw, cmd_update
from qbo_cli.config import Config
from qbo_cli.staff_cash import chat_id_from_link, raw_write_target
from tests.conftest import make_args

ACCOUNTS = {
    "29": "[Owner Priv]:Owner Cash",
    "35": "Main Bank",
    "204": "Ops:Jane Cash",
    "1150040014": "Ops:Mia Cash",
    "1150040052": "Ops:Leo Cash [Crew]",
    "1150040085": "Ops:Kai Cash [Crew]",
    "1150040086": "Ops:Ann Cash [Desk]",
    "500": "Repairs",
}
SLIP_CHAT_LINK = "https://t.me/c/1111111111/1200"
ALLOWED_CHATS = frozenset({"-1001111111111", "-1002222222222", "123456789"})
ACCOUNT_PATTERN = r"^(?!\[Owner Priv\]).*\bCash(?: \[[^\]]+\])?$"
ACCOUNTING_TOPIC_LINK = "https://t.me/c/2222222222/590/592"
OPERATIONS_CHAT_LINK = "https://t.me/c/1234567890/77"


def _fake_request(method, path, params=None, json_body=None, raw_response=False):
    """Answer account lookups from ACCOUNTS; echo writes back."""
    if method == "GET" and path == "query":
        ids = re.findall(r"'(\d+)'", params["query"])
        rows = [{"Id": i, "FullyQualifiedName": ACCOUNTS[i]} for i in ids if i in ACCOUNTS]
        return {"QueryResponse": {"Account": rows}}
    if method == "GET" and path == "payment/8":
        return {"Payment": {"Id": "8", "DepositToAccountRef": {"value": "204"}}}
    if method == "GET":
        return {"Purchase": {"Id": "9", "PrivateNote": "stored note"}}
    return {"echo": json_body}


@pytest.fixture
def client(mock_client, fake_config):
    fake_config.staff_cash_chats = ALLOWED_CHATS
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
        body = _refund_receipt("1150040052")
        # Act
        with pytest.raises(SystemExit) as exc:
            _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="RefundReceipt")
        # Assert
        assert exc.value.code == 1
        assert "Ops:Leo Cash [Crew]" in capsys.readouterr().err
        assert _writes(client) == []

    def test_staff_cash_from_wrong_chat_refused(self, client, fake_config, fake_token_mgr, capsys):
        body = _refund_receipt("204")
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
                {"JournalEntryLineDetail": {"PostingType": "Debit", "AccountRef": {"value": "500"}}},
                {"JournalEntryLineDetail": {"PostingType": "Credit", "AccountRef": {"value": "1150040014"}}},
            ]
        }
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="JournalEntry")
        assert _writes(client) == []

    @pytest.mark.parametrize("field", ["FromAccountRef", "ToAccountRef"])
    def test_transfer_side_refused(self, client, fake_config, fake_token_mgr, field):
        other = "ToAccountRef" if field == "FromAccountRef" else "FromAccountRef"
        body = {field: {"value": "1150040085"}, other: {"value": "35"}, "Amount": 100}
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="Transfer")
        assert _writes(client) == []

    def test_purchase_header_account_refused_on_update(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "0", "AccountRef": {"value": "1150040086"}}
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
        body = {"BatchItemRequest": [{"bId": "1", "operation": "create", "RefundReceipt": _refund_receipt("204")}]}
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
            _run(cmd_raw, client, fake_config, fake_token_mgr, _refund_receipt("204"), method="POST", path=path)
        assert _writes(client) == []

    def test_batch_with_url_operation_still_guarded(self, client, fake_config, fake_token_mgr):
        body = {"BatchItemRequest": [{"bId": "1", "operation": "create", "Deposit": _refund_receipt("204")}]}
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch?operation=delete")
        assert _writes(client) == []

    def test_batch_mixed_items_checked_per_item(self, client, fake_config, fake_token_mgr):
        body = {
            "BatchItemRequest": [
                {"bId": "1", "operation": "delete", "Deposit": _refund_receipt("204")},
                {"bId": "2", "Query": "select * from Account"},
                {"bId": "3", "operation": "create", "Deposit": _refund_receipt("1150040014")},
            ]
        }
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert _writes(client) == []

    def test_batch_without_items_refused(self, client, fake_config, fake_token_mgr):
        body = {"batchItemRequest": [{"Deposit": _refund_receipt("204")}]}
        with pytest.raises(SystemExit):
            _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert _writes(client) == []

    def test_non_alpha_entity_refused(self, client, fake_config, fake_token_mgr):
        with pytest.raises(SystemExit):
            _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("204"), entity="RefundReceipt?")
        assert _writes(client) == []

    def test_raw_post_refused(self, client, fake_config, fake_token_mgr):
        with pytest.raises(SystemExit):
            _run(
                cmd_raw,
                client,
                fake_config,
                fake_token_mgr,
                _refund_receipt("204"),
                method="post",
                path="refundreceipt?minorversion=75",
            )
        assert _writes(client) == []


class TestAllow:
    def test_allowed_chat_writes_and_records_source(self, client, fake_config, fake_token_mgr):
        body = _refund_receipt("1150040052", note="Refund guest")
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="RefundReceipt", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"Refund guest\n{SLIP_CHAT_LINK}"

    def test_accounting_topic_link_allowed_without_lookup(self, client, fake_config, fake_token_mgr):
        body = _refund_receipt("204", note=f"see {ACCOUNTING_TOPIC_LINK}")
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
        _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("35"), entity="SalesReceipt")
        (write,) = _writes(client)
        assert "PrivateNote" not in write.kwargs["json_body"]

    def test_owner_cash_is_not_staff_cash(self, client, fake_config, fake_token_mgr):
        _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("29"), entity="Deposit")
        assert len(_writes(client)) == 1

    def test_unguarded_entity_skips_lookup(self, client, fake_config, fake_token_mgr):
        body = {"Name": "X", "AccountRef": {"value": "204"}}
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="Item")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_update_appends_to_stored_note(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "1", "sparse": True, "AccountRef": {"value": "204"}}
        _run(cmd_update, client, fake_config, fake_token_mgr, body, entity="Purchase", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"stored note\n{SLIP_CHAT_LINK}"

    def test_raw_sparse_update_appends_to_stored_note(self, client, fake_config, fake_token_mgr):
        body = {"Id": "9", "SyncToken": "1", "sparse": True, "AccountRef": {"value": "204"}}
        _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="purchase", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"stored note\n{SLIP_CHAT_LINK}"

    def test_wrapped_body_note_goes_inside(self, client, fake_config, fake_token_mgr):
        body = {"RefundReceipt": _refund_receipt("204", note="x")}
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="RefundReceipt", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"] == {
            "RefundReceipt": {**_refund_receipt("204"), "PrivateNote": f"x\n{SLIP_CHAT_LINK}"}
        }

    def test_link_prefix_in_note_is_not_a_match(self, client, fake_config, fake_token_mgr):
        body = _refund_receipt("204", note=f"{SLIP_CHAT_LINK}0")
        _run(cmd_create, client, fake_config, fake_token_mgr, body, entity="Deposit", source=SLIP_CHAT_LINK)
        (write,) = _writes(client)
        assert write.kwargs["json_body"]["PrivateNote"] == f"{SLIP_CHAT_LINK}0\n{SLIP_CHAT_LINK}"

    def test_batch_of_non_staff_items_allowed(self, client, fake_config, fake_token_mgr):
        body = {
            "BatchItemRequest": [
                {"bId": "1", "operation": "delete", "Deposit": _refund_receipt("204")},
                {"bId": "2", "Query": "select * from Account"},
                {"bId": "3", "operation": "create", "Deposit": _refund_receipt("35")},
            ]
        }
        _run(cmd_raw, client, fake_config, fake_token_mgr, body, method="POST", path="batch")
        assert len(_writes(client)) == 1

    def test_raw_multi_segment_unguarded_path_allowed(self, client, fake_config, fake_token_mgr):
        _run(cmd_raw, client, fake_config, fake_token_mgr, {}, method="POST", path="invoice/12/send")
        assert len(_writes(client)) == 1

    def test_guard_off_without_configured_pattern(self, client, fake_config, fake_token_mgr):
        fake_config.staff_cash_account_pattern = None
        _run(cmd_create, client, fake_config, fake_token_mgr, _refund_receipt("204"), entity="Deposit")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_profile_without_pattern_unchanged(self, client, fake_config, fake_token_mgr):
        fake_config.staff_cash_account_pattern = None
        _run(cmd_raw, client, fake_config, fake_token_mgr, _refund_receipt("204"), method="POST", path="./deposit")
        assert [c.args[0] for c in client.request.call_args_list] == ["POST"]

    def test_raw_void_not_guarded(self, client, fake_config, fake_token_mgr):
        _run(
            cmd_raw,
            client,
            fake_config,
            fake_token_mgr,
            _refund_receipt("204"),
            method="POST",
            path="salesreceipt?operation=void",
        )
        assert len(_writes(client)) == 1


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
            ("POST", "purchase?Operation=VOID", None),
            ("POST", "batch?operation=delete", "batch"),
            ("POST", "x/../purchase", "x/../purchase"),
            ("POST", "../purchase", "../purchase"),
            ("POST", "invoice/12/send", "invoice"),
            ("POST", "purchase?operation=void&operation=update", "purchase"),
            ("GET", "purchase/9", None),
        ],
    )
    def test_raw_write_target(self, method, path, target):
        assert raw_write_target(method, path) == target

    def test_config_overrides(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({"prod": {"staff_cash_chats": [-1001], "staff_cash_account_pattern": "Petty"}}))
        with patch("qbo_cli.config.CONFIG_PATH", cfg_file):
            cfg = Config("prod")
        assert cfg.staff_cash_chats == frozenset({"-1001"})
        assert cfg.staff_cash_account_pattern == "Petty"
