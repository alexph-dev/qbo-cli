"""Format General Ledger reports and serialize account trees."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

from qbo_cli.constants import REPORT_WIDTH
from qbo_cli.gl.parse import (
    GLSection,
    GLTransaction,
    _compute_subtotal,
    _direct_pair,
    _find_gl_section,
    _FindSection,
    _total_pair,
)
from qbo_cli.output import _format_amount, _pad_line

_ComputeSubtotal = Callable[[dict[str, GLSection], dict], tuple[float, int]]


def _format_all_accounts_lines(account_data: dict) -> list[str]:
    """Format top-level account groups and their counts."""
    lines: list[str] = []
    for index, group in enumerate(account_data["groups"]):
        if index > 0:
            lines.append("")
        lines.append(f"── {group['type']} ──")
        for account in group["accounts"]:
            desc = account["sub_account_count"]
            sub_str = f"  ({desc} sub-accounts)" if desc else ""
            lines.append(f"  {account['id']:>15}  {account['name']}{sub_str}")

    lines.append("")
    lines.append(f"{account_data['top_level_count']} top-level accounts, {account_data['total_count']} total")

    return lines


def _print_account_tree(node: dict, indent: int = 0) -> None:
    """Print account tree."""
    prefix = "  " * indent
    marker = "└─ " if indent > 0 else ""
    print(f"{prefix}{marker}{node['name']} (ID: {node['id']})")
    for child in node["children"]:
        _print_account_tree(child, indent + 1)


@dataclass(frozen=True)
class _RenderCtx:
    """Bundle of values that travel together through the GL render pipeline."""

    section_idx: dict[str, GLSection]
    currency: str
    expanded: bool


def _format_txn_lines(txns: list[GLTransaction], currency: str, indent: int) -> list[str]:
    """Return formatted transaction lines (sorted by date) for ``txns``."""
    prefix = "  " * indent
    return [
        _pad_line(
            f"{t.date}  {t.txn_type:<12s} {(t.memo[:40] + '…') if len(t.memo) > 40 else t.memo}",
            _format_amount(t.amount, currency),
            prefix,
        )
        for t in sorted(txns, key=lambda x: x.date)
    ]


def _render_node_lines(
    ctx: _RenderCtx,
    node: dict,
    indent: int,
    *,
    find_section: _FindSection = _find_gl_section,
    compute_subtotal: _ComputeSubtotal = _compute_subtotal,
) -> list[str]:
    """Pure renderer: return the lines for ``node`` and its descendants."""
    section = find_section(ctx.section_idx, node["name"], node.get("id", ""))
    prefix = "  " * indent

    # Leaf node: emit a single padded line plus optional expanded txns.
    if not node["children"]:
        amt, cnt = _total_pair(section)
        if cnt == 0 and not amt:
            return []
        out = [_pad_line(f"{node['name']} ({cnt})", _format_amount(amt, ctx.currency), prefix)]
        if ctx.expanded and section:
            out.extend(_format_txn_lines(section.all_transactions, ctx.currency, indent + 1))
        return out

    # Branch node: header + recursive children + subtotal footer.
    subtotal_amt, subtotal_cnt = compute_subtotal(ctx.section_idx, node)
    if subtotal_cnt == 0 and not subtotal_amt:
        return []

    own_amt, own_cnt = _direct_pair(section)
    out = []
    if own_cnt > 0:
        out.append(_pad_line(f"{node['name']} ({own_cnt})", _format_amount(own_amt, ctx.currency), prefix))
        if ctx.expanded and section:
            out.extend(_format_txn_lines(section.transactions, ctx.currency, indent + 1))
    else:
        out.append(f"{prefix}{node['name']}")

    for child in node["children"]:
        out.extend(
            _render_node_lines(ctx, child, indent + 1, find_section=find_section, compute_subtotal=compute_subtotal)
        )

    out.append(_pad_line(f"Total for {node['name']}", _format_amount(subtotal_amt, ctx.currency), prefix))
    return out


def _build_report_lines(
    section_idx: dict[str, GLSection],
    node: dict,
    currency: str,
    expanded: bool = False,
    *,
    find_section: _FindSection = _find_gl_section,
    compute_subtotal: _ComputeSubtotal = _compute_subtotal,
) -> list[str]:
    """Render a hierarchical GL report rooted at ``node`` into text lines."""
    ctx = _RenderCtx(section_idx=section_idx, currency=currency, expanded=expanded)
    return _render_node_lines(ctx, node, indent=0, find_section=find_section, compute_subtotal=compute_subtotal)


def _build_txns_report(
    section_idx: dict[str, GLSection], node: dict, currency: str, *, find_section: _FindSection = _find_gl_section
) -> list[str]:
    """Flat list of all transactions sorted by date."""
    section = find_section(section_idx, node["name"], node.get("id", ""))
    if not section:
        return ["(no transactions)"]

    txns = section.all_transactions
    if not txns:
        return ["(no transactions)"]

    txns = sorted(txns, key=lambda t: t.date)

    lines = []
    # Header
    lines.append(f"{'Date':<12s} {'Type':<14s} {'Amount':>14s}  {'Account'}")
    lines.append("─" * REPORT_WIDTH)

    for t in txns:
        acct_short = t.account.split(":")[-1] if t.account else ""
        amt_str = _format_amount(t.amount, currency)
        lines.append(f"{t.date:<12s} {t.txn_type:<14s} {amt_str:>14s}  {acct_short}")
        if t.memo:
            memo = t.memo[:68] + "…" if len(t.memo) > 68 else t.memo
            lines.append(f"{'':12s} {memo}")

    lines.append("─" * REPORT_WIDTH)
    total = sum(t.amount for t in txns)
    lines.append(f"{'TOTAL':<12s} {'':14s} {_format_amount(total, currency):>14s}  ({len(txns)} transactions)")

    return lines


def _customer_group_key(customer: str, prefix: str) -> str:
    """Resolve the bucket key for ``customer`` under an optional ``prefix``.

    With no prefix, customers group by their full name. With a prefix, names
    that descend from it collapse to ``prefix + first_child`` (one level
    below); names that do not descend from it group as-is.
    """
    if not prefix or not customer.startswith(prefix):
        return customer
    first_child = customer[len(prefix) :].split(":", 1)[0]
    return prefix + first_child


def _group_txns_by_customer(
    txns: list[GLTransaction], customer_filter: str
) -> tuple[dict[str, list[GLTransaction]], list[GLTransaction]]:
    """Group transactions by customer key.

    Returns ``(groups, skipped_parent_txns)`` where ``skipped_parent_txns``
    holds transactions whose customer matches ``customer_filter`` exactly
    (the parent itself), so callers can render them in a separate ``direct``
    bucket.
    """
    parent = customer_filter.rstrip(":")
    prefix = parent + ":" if parent else ""

    groups: dict[str, list[GLTransaction]] = defaultdict(list)
    skipped_parent_txns: list[GLTransaction] = []

    for txn in txns:
        customer = txn.customer or "(no customer)"
        if prefix and customer == parent:
            skipped_parent_txns.append(txn)
            continue
        groups[_customer_group_key(customer, prefix)].append(txn)

    return groups, skipped_parent_txns


def _sort_customer_groups(groups: dict[str, list[GLTransaction]], sort_by: str) -> list[str]:
    """Order customer keys alphabetically or by absolute group total."""
    if sort_by == "amount":
        return sorted(
            groups,
            key=lambda customer: abs(sum(txn.amount for txn in groups[customer])),
            reverse=True,
        )
    return sorted(groups)


def _build_by_customer_report(
    section_idx: dict[str, GLSection],
    node: dict,
    currency: str,
    customer_filter: str = "",
    sort_by: str = "alpha",
    *,
    find_section: _FindSection = _find_gl_section,
) -> list[str]:
    """Group all transactions by customer and show per-customer subtotals.

    customer_filter: if set, group at depth=1 below this customer prefix
                     (e.g. "Parent" groups Parent:Team:Leaf → Parent:Team, skips Parent itself)
    sort_by: "alpha" (alphabetical) or "amount" (absolute total descending)
    """

    section = find_section(section_idx, node["name"], node.get("id", ""))
    if not section:
        return ["(no transactions)"]

    txns = section.all_transactions
    if not txns:
        return ["(no transactions)"]

    groups, skipped_parent_txns = _group_txns_by_customer(txns, customer_filter)
    sorted_customers = _sort_customer_groups(groups, sort_by)

    lines = [node["name"], ""]
    for customer in sorted_customers:
        customer_txns = groups[customer]
        customer_total = sum(txn.amount for txn in customer_txns)
        lines.append(_pad_line(f"{customer} ({len(customer_txns)})", _format_amount(customer_total, currency)))

    if skipped_parent_txns:
        parent_total = sum(txn.amount for txn in skipped_parent_txns)
        lines.append("")
        lines.append(
            _pad_line(
                f"({customer_filter} direct) ({len(skipped_parent_txns)})",
                _format_amount(parent_total, currency),
            )
        )

    lines.append("")
    grand_total = sum(txn.amount for txn in txns)
    lines.append(_pad_line(f"TOTAL ({len(txns)})", _format_amount(grand_total, currency)))

    return lines


def _serialize_txn(txn: GLTransaction) -> dict:
    """Serialize a GLTransaction to a plain dict."""
    return {
        "date": txn.date,
        "type": txn.txn_type,
        "id": txn.txn_id,
        "num": txn.num,
        "customer": txn.customer,
        "memo": txn.memo,
        "account": txn.account,
        "amount": txn.amount,
    }


def _serialize_section_tree(
    section_idx: dict[str, GLSection],
    node: dict,
    *,
    find_section: _FindSection = _find_gl_section,
    compute_subtotal: _ComputeSubtotal = _compute_subtotal,
) -> dict:
    """Serialize an account-tree node into a JSON-friendly dict using section_idx."""
    section = find_section(section_idx, node["name"], node.get("id", ""))
    result: dict = {"name": node["name"], "id": node["id"]}
    if not node["children"]:
        result["amount"], result["count"] = _total_pair(section)
        txns = section.all_transactions if section else []
        if txns:
            result["transactions"] = [_serialize_txn(t) for t in sorted(txns, key=lambda x: x.date)]
        return result

    result["direct_amount"], result["direct_count"] = _direct_pair(section)
    result["total_amount"], result["total_count"] = compute_subtotal(section_idx, node)
    result["children"] = [
        _serialize_section_tree(section_idx, c, find_section=find_section, compute_subtotal=compute_subtotal)
        for c in node["children"]
    ]
    if section and section.transactions:
        result["transactions"] = [_serialize_txn(t) for t in sorted(section.transactions, key=lambda x: x.date)]
    return result
