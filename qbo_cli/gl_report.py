"""General Ledger command orchestration and compatibility exports."""

from __future__ import annotations

from argparse import Namespace

from qbo_cli.auth import TokenManager
from qbo_cli.cli_options import _make_client, _resolve_fmt
from qbo_cli.client import QBOClient
from qbo_cli.config import Config
from qbo_cli.errors import die, err_print
from qbo_cli.gl import parse, render
from qbo_cli.gl.fetch import (
    _discover_account_tree,
    _fetch_gl_data,
    _list_all_accounts_data,
    _resolve_customer,
    _resolve_gl_date_window,
)
from qbo_cli.gl.parse import _ZERO_PAIR as _ZERO_PAIR
from qbo_cli.gl.parse import GLSection as GLSection
from qbo_cli.gl.parse import GLTransaction as GLTransaction
from qbo_cli.gl.parse import _absorb_direct_placeholders as _absorb_direct_placeholders
from qbo_cli.gl.parse import _accumulate_direct_txns as _accumulate_direct_txns
from qbo_cli.gl.parse import (
    _build_section_index,
    _collapse_tree,
    _extract_dates_from_gl,
    _find_gl_section,
    _parse_gl_rows,
)
from qbo_cli.gl.parse import _direct_pair as _direct_pair
from qbo_cli.gl.parse import _parse_txn_from_row as _parse_txn_from_row
from qbo_cli.gl.parse import _total_pair as _total_pair
from qbo_cli.gl.render import _customer_group_key as _customer_group_key
from qbo_cli.gl.render import _format_all_accounts_lines, _print_account_tree
from qbo_cli.gl.render import _format_txn_lines as _format_txn_lines
from qbo_cli.gl.render import _group_txns_by_customer as _group_txns_by_customer
from qbo_cli.gl.render import _RenderCtx as _RenderCtx
from qbo_cli.gl.render import _serialize_txn as _serialize_txn
from qbo_cli.gl.render import _sort_customer_groups as _sort_customer_groups
from qbo_cli.output import _format_amount, _format_date_range, _pad_line, output


def _compute_subtotal(section_idx: dict[str, GLSection], node: dict) -> tuple[float, int]:
    """Compute total for a tree node (own + children, recursively)."""
    return parse._compute_subtotal(section_idx, node, find_section=_find_gl_section)


def _render_node_lines(ctx: _RenderCtx, node: dict, indent: int) -> list[str]:
    """Pure renderer: return the lines for ``node`` and its descendants."""
    return render._render_node_lines(
        ctx, node, indent, find_section=_find_gl_section, compute_subtotal=_compute_subtotal
    )


def _build_report_lines(
    section_idx: dict[str, GLSection],
    node: dict,
    currency: str,
    expanded: bool = False,
) -> list[str]:
    """Render a hierarchical GL report rooted at ``node`` into text lines."""
    return render._build_report_lines(
        section_idx, node, currency, expanded, find_section=_find_gl_section, compute_subtotal=_compute_subtotal
    )


def _build_txns_report(section_idx: dict[str, GLSection], node: dict, currency: str) -> list[str]:
    """Flat list of all transactions sorted by date."""
    return render._build_txns_report(section_idx, node, currency, find_section=_find_gl_section)


def _build_by_customer_report(
    section_idx: dict[str, GLSection], node: dict, currency: str, customer_filter: str = "", sort_by: str = "alpha"
) -> list[str]:
    """Group all transactions by customer and show per-customer subtotals."""
    return render._build_by_customer_report(
        section_idx, node, currency, customer_filter, sort_by, find_section=_find_gl_section
    )


def _serialize_section_tree(section_idx: dict[str, GLSection], node: dict) -> dict:
    """Serialize an account-tree node into a JSON-friendly dict using section_idx."""
    return render._serialize_section_tree(
        section_idx, node, find_section=_find_gl_section, compute_subtotal=_compute_subtotal
    )


def _list_all_accounts(client: QBOClient) -> None:
    """Print all top-level accounts grouped by type."""
    account_data = _list_all_accounts_data(client)
    for line in _format_all_accounts_lines(account_data):
        print(line)


def _handle_list_accounts_mode(args: Namespace, client: QBOClient, out_mode: str) -> None:
    """Handle the `--list-accounts` branch of `gl-report`."""
    if out_mode not in ("text", "json"):
        die("gl-report --list-accounts supports text or json output only.")
    if args.account:
        tree = _discover_account_tree(client, args.account)
        if out_mode == "json":
            output(tree, out_mode)
        else:
            _print_account_tree(tree)
        return
    if out_mode == "json":
        output(_list_all_accounts_data(client), out_mode)
    else:
        _list_all_accounts(client)


def cmd_gl_report(args: Namespace, config: Config, token_mgr: TokenManager) -> None:
    """Print the ledger or account list selected by the command arguments.

    Use config and token_mgr for the QBO client. Invalid inputs or report
    metadata raise SystemExit through the CLI error handler.
    """
    # Phase 1: setup client and resolve output format.
    client = _make_client(config, token_mgr)
    out_mode = _resolve_fmt(args)

    # Phase 2: short-circuit on --list-accounts (separate, non-report mode).
    if args.list_accounts:
        _handle_list_accounts_mode(args, client, out_mode)
        return

    # Phase 3: resolve inputs (customer, dates, account tree, GL data).
    cust_id, cust_name, cust_display_name = (None, None, None)
    if args.customer:
        cust_id, cust_name, cust_display_name = _resolve_customer(client, args.customer)

    start_date, end_date, auto_start = _resolve_gl_date_window(args)

    if not args.account:
        die("Account is required. Use -a/--account (ID or name). Use --list-accounts to explore.")
    account_tree = _discover_account_tree(client, args.account)

    gl_data = _fetch_gl_data(client, start_date, end_date, args.method, cust_id)

    gl_sections = _parse_gl_rows(gl_data.get("Rows", {}))
    section_idx = _build_section_index(gl_sections)

    # Phase 4: shape the tree and date window for display.
    if args.no_sub:
        account_tree = _collapse_tree(account_tree)

    display_start = start_date
    if auto_start:
        actual_first, _ = _extract_dates_from_gl(gl_data)
        if actual_first:
            display_start = actual_first

    # Phase 5: validate output mode (tsv unsupported for GL).
    if out_mode == "tsv":
        die("gl-report does not support tsv output. Use text, json, txns, or expanded.")

    # Phase 6: compute presentation values shared across renderers.
    title = f"General Ledger Report - {cust_name}" if cust_name else "General Ledger Report"
    date_range = _format_date_range(display_start, end_date)
    currency = args.currency
    total_amt, _ = _compute_subtotal(section_idx, account_tree)

    if args.by_customer and out_mode in ("json", "txns"):
        err_print("Warning: --by-customer is only supported with text/expanded output. Ignoring -g flag.")

    # Phase 7: dispatch on output mode.
    if out_mode == "json":
        report_data: dict = {
            "start_date": display_start,
            "end_date": end_date,
            "method": args.method,
            "report_basis": gl_data["Header"]["ReportBasis"].strip(),
            "report_start_date": gl_data["Header"].get("StartPeriod"),
            "report_end_date": gl_data["Header"].get("EndPeriod"),
            "report_currency": gl_data["Header"].get("Currency"),
            "account": _serialize_section_tree(section_idx, account_tree),
            "total": total_amt,
        }
        if cust_name:
            report_data["customer"] = cust_name
            report_data["customer_id"] = cust_id
            report_data["customer_display_name"] = cust_display_name
        output(report_data, out_mode)
        return

    if out_mode == "txns":
        lines = [title, date_range, ""]
        lines.extend(_build_txns_report(section_idx, account_tree, currency))
        print("\n".join(lines))
        return

    if args.by_customer:
        lines = [title, date_range, ""]
        lines.extend(
            _build_by_customer_report(
                section_idx,
                account_tree,
                currency,
                customer_filter=cust_name or "",
                sort_by=args.sort,
            )
        )
        print("\n".join(lines))
        return

    expanded = out_mode == "expanded"
    lines = [title, date_range, ""]
    lines.extend(_build_report_lines(section_idx, account_tree, currency, expanded=expanded))
    lines.append("")
    lines.append(_pad_line("TOTAL", _format_amount(total_amt, currency)))
    print("\n".join(lines))
