"""Offline behavior checks for General Ledger reports."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from qbo_cli import gl_report as gl
from qbo_cli.gl_report import GLSection, GLTransaction


def _section(name: str, *transactions: GLTransaction) -> GLSection:
    """Build a section with matching direct totals."""
    section = GLSection(name)
    section.transactions = list(transactions)
    section.direct_count = len(transactions)
    section.direct_amount = sum(t.amount for t in transactions)
    return section


def _node(name: str, *children: dict) -> dict:
    """Build a tree node keyed by its name."""
    return {"name": name, "id": name, "children": list(children)}


def test_absorb_direct_placeholders() -> None:
    """Keep named children and append unnamed rows to existing direct activity."""
    parent = _section("Parent", GLTransaction(amount=5))
    child = GLSection("Child")
    unnamed = gl._parse_gl_rows(
        {"Row": [{"type": "Section", "Rows": {"Row": [{"type": "Data", "ColData": [{}] * 6 + [{"value": "2.75"}]}]}}]}
    )
    parent.children = [*unnamed, child]

    gl._absorb_direct_placeholders(parent)

    assert parent.children == [child]
    assert parent.direct_pair() == (7.75, 2)
    assert [t.amount for t in parent.transactions] == [5, 2.75]


def test_format_txn_lines() -> None:
    """Sort dates and shorten only memos longer than forty characters."""
    late = GLTransaction("2026-01-02", "Bill", memo="x" * 41, amount=-1)
    early = GLTransaction("2026-01-01", "Sale", memo="y" * 40, amount=2)

    assert gl._format_txn_lines([late, early], "$", 1) == [
        "  2026-01-01  Sale         " + "y" * 40 + " $2.00",
        "  2026-01-02  Bill         " + "x" * 40 + "… -$1.00",
    ]


@pytest.mark.parametrize("expanded", [False, True])
def test_build_report_lines(expanded: bool) -> None:
    """Render nested totals, direct activity and leaves while omitting empty nodes."""
    tree = _node("Root", _node("Branch", _node("Leaf"), _node("Empty")), _node("Unused", _node("Missing")))
    index = {
        "Branch": _section("Branch", GLTransaction("2026-01-02", "Bill", amount=-1)),
        "Leaf": _section("Leaf", GLTransaction("2026-01-01", "Sale", amount=3)),
        "Empty": GLSection("Empty"),
    }

    lines = gl._build_report_lines(index, tree, "$", expanded)

    expected = ["Root", f"{'  Branch (1)':<66}-$1.00"]
    if expanded:
        expected.append(f"{'    2026-01-02  Bill':<66}-$1.00")
    expected.append(f"{'    Leaf (1)':<67}$3.00")
    if expanded:
        expected.append(f"{'      2026-01-01  Sale':<67}$3.00")
    assert lines == [*expected, f"{'  Total for Branch':<67}$2.00", f"{'Total for Root':<67}$2.00"]


@pytest.mark.parametrize("index", [{}, {"Root": GLSection("Root")}])
def test_empty_reports(index: dict[str, GLSection]) -> None:
    """Handle missing and empty sections alike."""
    for build in (gl._build_txns_report, gl._build_by_customer_report):
        assert build(index, _node("Root"), "") == ["(no transactions)"]


def test_build_txns_report() -> None:
    """Render a sorted copy with short accounts, truncated memos and a total."""
    late = GLTransaction("2026-01-02", "Bill", account="Root:Sub:Fees", memo="x" * 69, amount=-1)
    early = GLTransaction("2026-01-01", "Sale", account="Sales", amount=3)
    section = _section("Root", late, early)

    lines = gl._build_txns_report({"Root": section}, _node("Root"), "$")

    assert lines == [
        "Date         Type                   Amount  Account",
        "─" * 72,
        "2026-01-01   Sale                    $3.00  Sales",
        "2026-01-02   Bill                   -$1.00  Fees",
        " " * 13 + "x" * 68 + "…",
        "─" * 72,
        "TOTAL                                $2.00  (2 transactions)",
    ]
    assert section.all_transactions == [late, early]


def test_customer_groups() -> None:
    """Collapse one level under the filter and order by absolute net amount."""
    direct = GLTransaction(customer="P", amount=4)
    first = GLTransaction(customer="P:B:One", amount=-10)
    second = GLTransaction(customer="P:B:Two", amount=2)
    other = GLTransaction(customer="P:A", amount=3)
    unknown = GLTransaction(amount=1)
    section = _section("Root", first, second, other, direct, unknown)

    groups, skipped = gl._group_txns_by_customer(section.transactions, "P:")

    assert gl._customer_group_key("P:B:One", "") == "P:B:One"
    assert gl._customer_group_key("Other:B:One", "P:") == "Other:B:One"
    assert gl._customer_group_key("P:B:One", "P:") == "P:B"
    assert skipped == [direct]
    assert groups == {"P:B": [first, second], "P:A": [other], "(no customer)": [unknown]}
    assert gl._sort_customer_groups(groups, "alpha") == ["(no customer)", "P:A", "P:B"]
    assert gl._sort_customer_groups(groups, "amount") == ["P:B", "P:A", "(no customer)"]
    assert gl._build_by_customer_report({"Root": section}, _node("Root"), "$", "P", "amount") == [
        "Root",
        "",
        f"{'P:B (2)':<66}-$8.00",
        f"{'P:A (1)':<67}$3.00",
        f"{'(no customer) (1)':<67}$1.00",
        "",
        f"{'(P direct) (1)':<67}$4.00",
        "",
        f"{'TOTAL (5)':<67}$0.00",
    ]


def test_serialize_section_tree() -> None:
    """Separate branch and leaf transactions and sort each by date."""
    early = GLTransaction("2026-01-01", "Sale", "1", "A", "P", "memo", "Sales", 3)
    late = GLTransaction("2026-01-02", amount=-1)
    branch = _section("Root", late, early)
    leaf = _section("Leaf", late, early)
    branch.children = [leaf]

    result = gl._serialize_section_tree(gl._build_section_index([branch]), _node("Root", _node("Leaf")))

    transactions = [
        {
            "date": early.date,
            "type": "Sale",
            "id": "1",
            "num": "A",
            "customer": "P",
            "memo": "memo",
            "account": "Sales",
            "amount": 3,
        },
        {"date": late.date, "type": "", "id": "", "num": "", "customer": "", "memo": "", "account": "", "amount": -1},
    ]
    assert result == {
        "name": "Root",
        "id": "Root",
        "direct_amount": 2,
        "direct_count": 2,
        "total_amount": 4,
        "total_count": 4,
        "transactions": transactions,
        "children": [{"name": "Leaf", "id": "Leaf", "amount": 2, "count": 2, "transactions": transactions}],
    }


def test_facade_render_lookups() -> None:
    """Resolve patched lookups at call time, including recursive children."""
    tree = _node("Root", _node("Leaf"))
    leaf = _section("Leaf", GLTransaction(amount=5))
    with (
        patch.object(gl, "_find_gl_section", side_effect=[None, leaf] * 2),
        patch.object(gl, "_compute_subtotal", return_value=(9, 2)),
    ):
        data = gl._serialize_section_tree({}, tree)
        lines = gl._build_report_lines({}, tree, "")
    assert data["total_amount"] == 9
    assert data["children"][0]["amount"] == 5
    assert lines == ["Root", f"{'  Leaf (1)':<68}5.00", f"{'Total for Root':<68}9.00"]


@pytest.mark.parametrize(("reference", "expected_id"), [("2", "2"), ("sales", "2"), ("sal", "1")])
def test_discover_account_tree(reference: str, expected_id: str) -> None:
    """Prefer exact case-insensitive names and otherwise take the first match."""
    accounts = [{"Id": "1", "Name": "Sales Tax"}, {"Id": "2", "Name": "Sales", "FullyQualifiedName": "Top: Sales"}]
    client = Mock()
    client.query.side_effect = [
        accounts[1:] if reference.isdigit() else accounts,
        [{"Id": "3", "Name": "Child", "ParentRef": {"value": "2"}}],
    ]

    tree = gl._discover_account_tree(client, reference)

    assert tree == {
        "id": expected_id,
        "name": "Sales" if expected_id == "2" else "Sales Tax",
        "children": [{"id": "3", "name": "Child", "children": []}] if expected_id == "2" else [],
    }
    predicate = "Id = '2'" if reference.isdigit() else f"Name LIKE '%{reference}%'"
    assert client.query.call_args_list[0].args[0].endswith(predicate)


def test_missing_account(capsys: pytest.CaptureFixture[str]) -> None:
    """Stop before querying descendants if the account name has no match."""
    client = Mock()
    client.query.return_value = []
    with pytest.raises(SystemExit) as error:
        gl._discover_account_tree(client, "Missing")
    assert error.value.code == 1
    assert capsys.readouterr().err == "Error: No account found matching 'Missing'\n"
    client.query.assert_called_once()


def test_list_all_accounts_data(capsys: pytest.CaptureFixture[str]) -> None:
    """Group roots by type and count descendants across multiple levels."""
    client = Mock()
    client.query.return_value = [
        {"Id": "1", "Name": "Sales", "AccountType": "Income"},
        {"Id": "2", "Name": "Bank", "AccountType": "Bank"},
        {"Id": "3", "SubAccount": True, "ParentRef": {"value": "1"}},
        {"Id": "4", "SubAccount": True, "ParentRef": {"value": "3"}},
    ]

    data = gl._list_all_accounts_data(client)

    assert data == {
        "groups": [
            {"type": "Bank", "accounts": [{"id": "2", "name": "Bank", "sub_account_count": 0}]},
            {"type": "Income", "accounts": [{"id": "1", "name": "Sales", "sub_account_count": 2}]},
        ],
        "top_level_count": 2,
        "total_count": 4,
    }
    with patch.object(gl, "_list_all_accounts_data", return_value=data):
        gl._list_all_accounts(client)
    assert capsys.readouterr().out == (
        "── Bank ──\n                2  Bank\n\n── Income ──\n                1  Sales  (2 sub-accounts)\n"
        "\n2 top-level accounts, 4 total\n"
    )


def test_facade_exports() -> None:
    """Keep every legacy GL symbol accessible through the command module."""
    for name in (
        "_ZERO_PAIR",
        "GLTransaction",
        "GLSection",
        "_direct_pair",
        "_total_pair",
        "_parse_txn_from_row",
        "_accumulate_direct_txns",
        "_absorb_direct_placeholders",
        "_parse_gl_rows",
        "_build_section_index",
        "_find_gl_section",
        "_extract_dates_from_gl",
        "_discover_account_tree",
        "_list_all_accounts_data",
        "_list_all_accounts",
        "_print_account_tree",
        "_resolve_customer",
        "_compute_subtotal",
        "_RenderCtx",
        "_format_txn_lines",
        "_render_node_lines",
        "_build_report_lines",
        "_build_txns_report",
        "_collapse_tree",
        "_customer_group_key",
        "_group_txns_by_customer",
        "_sort_customer_groups",
        "_build_by_customer_report",
        "_serialize_txn",
        "_handle_list_accounts_mode",
        "_resolve_gl_date_window",
        "_fetch_gl_data",
        "_serialize_section_tree",
        "cmd_gl_report",
    ):
        assert hasattr(gl, name), name


def test_fetch_gl_data_accepts_mixed_case_basis() -> None:
    """Compare trimmed basis values case-insensitively without changing the response."""
    client = Mock()
    client.report.return_value = {"Header": {"ReportBasis": " cAsH "}}

    result = gl._fetch_gl_data(client, "2026-01-01", "2026-01-31", "Cash", None)

    assert result is client.report.return_value
    assert result["Header"]["ReportBasis"] == " cAsH "
