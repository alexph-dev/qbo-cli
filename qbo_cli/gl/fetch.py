"""Resolve QBO accounts, customers and General Ledger report requests."""

from __future__ import annotations

from argparse import Namespace
from collections import defaultdict
from datetime import datetime

from qbo_cli.cli_options import _parse_date
from qbo_cli.client import QBOClient
from qbo_cli.errors import die, err_print
from qbo_cli.qbo_query import _qbo_escape


def _group_accounts_by_parent(accounts: list[dict]) -> dict[str, list[dict]]:
    """Index accounts by the parent ID supplied by QBO."""
    children: dict[str, list[dict]] = defaultdict(list)
    for account in accounts:
        parent = account.get("ParentRef", {})
        if isinstance(parent, dict) and parent.get("value"):
            children[parent["value"]].append(account)
    return children


def _discover_account_tree(client: QBOClient, account_ref: str) -> dict:
    """Build account tree from QBO by fetching sub-accounts under a parent.
    account_ref can be a numeric ID or account name (fuzzy match).
    """
    if account_ref.isdigit():
        parent_id = account_ref
        safe_ref = _qbo_escape(account_ref)
        accts = client.query(f"SELECT Id, Name, FullyQualifiedName FROM Account WHERE Id = '{safe_ref}'")
        parent_name = (
            accts[0].get("FullyQualifiedName", accts[0].get("Name", f"Account {account_ref}"))
            if accts
            else f"Account {account_ref}"
        )
    else:
        safe_ref = _qbo_escape(account_ref)
        accts = client.query(f"SELECT Id, Name, FullyQualifiedName FROM Account WHERE Name LIKE '%{safe_ref}%'")
        if not accts:
            die(f"No account found matching '{account_ref}'")
        match = next((a for a in accts if a["Name"].lower() == account_ref.lower()), accts[0])
        parent_id = match["Id"]
        parent_name = match.get("FullyQualifiedName", match["Name"])

    all_accts = client.query("SELECT Id, Name, FullyQualifiedName, SubAccount, ParentRef FROM Account")

    children_by_parent = _group_accounts_by_parent(all_accts)

    def build_children(pid: str) -> list[dict]:
        """Build child nodes in name order."""
        kids = [
            {"name": a["Name"], "id": a["Id"], "children": build_children(a["Id"])}
            for a in children_by_parent.get(pid, ())
        ]
        kids.sort(key=lambda x: x["name"])
        return kids

    return {
        "name": parent_name.split(":")[-1].strip(),
        "id": parent_id,
        "children": build_children(parent_id),
    }


def _list_all_accounts_data(client: QBOClient) -> dict:
    """Return all top-level accounts grouped by type."""
    all_accts = client.query("SELECT Id, Name, FullyQualifiedName, AccountType, SubAccount, ParentRef FROM Account")

    children_by_parent = _group_accounts_by_parent(all_accts)

    def count_descendants(pid: str) -> int:
        """Count all accounts below the given parent."""
        return sum(1 + count_descendants(a["Id"]) for a in children_by_parent.get(pid, ()))

    top = [a for a in all_accts if not a.get("SubAccount", False)]
    top.sort(key=lambda a: (a.get("AccountType", ""), a.get("Name", "")))

    groups = []
    current_group: dict | None = None
    for a in top:
        atype = a.get("AccountType", "Other")
        desc = count_descendants(a["Id"])
        if current_group is None or current_group["type"] != atype:
            current_group = {"type": atype, "accounts": []}
            groups.append(current_group)
        current_group["accounts"].append(
            {
                "id": a["Id"],
                "name": a["Name"],
                "sub_account_count": desc,
            }
        )

    return {
        "groups": groups,
        "top_level_count": len(top),
        "total_count": len(all_accts),
    }


def _resolve_customer(client: QBOClient, name: str) -> tuple[str, str, str]:
    """Resolve customer display name to (id, full_name, display_name)."""
    if name.isdigit():
        data = client.get("Customer", name)
        customer = data.get("Customer", data)
        display_name = customer.get("DisplayName", name)
        return name, customer.get("FullyQualifiedName", display_name), display_name

    # Exact then fuzzy
    safe_name = _qbo_escape(name)
    customers = client.query(
        f"SELECT Id, DisplayName, FullyQualifiedName FROM Customer WHERE DisplayName = '{safe_name}'"
    )
    if not customers:
        customers = client.query(
            f"SELECT Id, DisplayName, FullyQualifiedName FROM Customer WHERE DisplayName LIKE '%{safe_name}%'"
        )
    if not customers:
        die(f"No customer found matching '{name}'")
    if len(customers) > 1:
        err_print(f"Multiple customers found for '{name}':")
        for customer in customers:
            err_print(f"  ID={customer['Id']}  Name={customer.get('FullyQualifiedName', customer['DisplayName'])}")
        err_print("Using first match.")
    for customer in customers:
        if customer.get("DisplayName", "").lower() == name.lower():
            return (
                customer["Id"],
                customer.get("FullyQualifiedName", customer["DisplayName"]),
                customer["DisplayName"],
            )
    first_match = customers[0]
    return (
        first_match["Id"],
        first_match.get("FullyQualifiedName", first_match["DisplayName"]),
        first_match["DisplayName"],
    )


def _resolve_gl_date_window(args: Namespace) -> tuple[str, str, bool]:
    """Return (start_date, end_date, auto_start_flag) for the GL fetch window."""
    end_date = _parse_date(args.end) if args.end else datetime.now().strftime("%Y-%m-%d")
    start_date = _parse_date(args.start) if args.start else "2000-01-01"
    return start_date, end_date, args.start is None


def _fetch_gl_data(client: QBOClient, start_date: str, end_date: str, method: str, cust_id: str | None) -> dict:
    """Fetch the ledger, raising SystemExit for an invalid basis before checking for empty data."""
    params = {
        "start_date": start_date,
        "end_date": end_date,
        "accounting_method": method,
    }
    if cust_id:
        params["customer"] = cust_id
    gl_data = client.report("GeneralLedger", params)
    report_basis = gl_data.get("Header", {}).get("ReportBasis")
    if not isinstance(report_basis, str) or report_basis.strip().casefold() != method.casefold():
        returned_basis = repr(report_basis) if report_basis is not None else "missing"
        die(f"QBO GeneralLedger basis validation failed: requested {method}, Header.ReportBasis was {returned_basis}.")
    for opt in gl_data.get("Header", {}).get("Option", []):
        if opt.get("Name") == "NoReportData" and opt.get("Value") == "true":
            die("No data found for the specified filters.")
    return gl_data
