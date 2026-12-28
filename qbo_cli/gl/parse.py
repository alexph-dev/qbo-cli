"""Parse General Ledger rows and compute account totals."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Optional


class GLTransaction:
    """A single GL transaction."""

    __slots__ = ("date", "txn_type", "txn_id", "num", "customer", "memo", "account", "amount")

    def __init__(
        self,
        date: str = "",
        txn_type: str = "",
        txn_id: str = "",
        num: str = "",
        customer: str = "",
        memo: str = "",
        account: str = "",
        amount: float = 0.0,
    ) -> None:
        """Store the report columns and signed transaction amount."""
        self.date = date
        self.txn_type = txn_type
        self.txn_id = txn_id
        self.num = num
        self.customer = customer
        self.memo = memo
        self.account = account
        self.amount = amount


class GLSection:
    """Parsed GL account section with amounts and sub-sections."""

    def __init__(self, name: str, acct_id: str = "") -> None:
        """Start an empty section for the given account name and optional ID."""
        self.name = name
        self.id = acct_id
        self.direct_amount = 0.0
        self.direct_count = 0
        self.children: list[GLSection] = []
        self.transactions: list[GLTransaction] = []

    @functools.cached_property
    def total_amount(self) -> float:
        """Return the amount including descendants."""
        return self.direct_amount + sum(c.total_amount for c in self.children)

    @functools.cached_property
    def total_count(self) -> int:
        """Return the transaction count including descendants."""
        return self.direct_count + sum(c.total_count for c in self.children)

    @functools.cached_property
    def all_transactions(self) -> list[GLTransaction]:
        """All transactions including from sub-sections."""
        txns = list(self.transactions)
        for c in self.children:
            txns.extend(c.all_transactions)
        return txns

    def direct_pair(self) -> tuple[float, int]:
        """(direct_amount, direct_count) — Tell, Don't Ask helper."""
        return self.direct_amount, self.direct_count

    def total_pair(self) -> tuple[float, int]:
        """(total_amount, total_count) — Tell, Don't Ask helper."""
        return self.total_amount, self.total_count


_ZERO_PAIR: tuple[float, int] = (0.0, 0)


def _direct_pair(section: GLSection | None) -> tuple[float, int]:
    """None-safe direct totals — collapses ``if section else`` ladders."""
    return section.direct_pair() if section else _ZERO_PAIR


def _total_pair(section: GLSection | None) -> tuple[float, int]:
    """None-safe rolled-up totals."""
    return section.total_pair() if section else _ZERO_PAIR


def _parse_txn_from_row(cols: list[dict]) -> GLTransaction | None:
    """Parse a Data row's ColData into a GLTransaction."""
    if not cols or cols[0].get("value", "") == "Beginning Balance":
        return None
    amt_str = cols[6].get("value", "") if len(cols) > 6 else ""
    if not amt_str:
        return None
    try:
        amount = float(amt_str)
    except ValueError:
        return None
    return GLTransaction(
        date=cols[0].get("value", "") if len(cols) > 0 else "",
        txn_type=cols[1].get("value", "") if len(cols) > 1 else "",
        txn_id=cols[1].get("id", "") if len(cols) > 1 else "",
        num=cols[2].get("value", "") if len(cols) > 2 else "",
        customer=cols[3].get("value", "") if len(cols) > 3 else "",
        memo=cols[4].get("value", "") if len(cols) > 4 else "",
        account=cols[5].get("value", "") if len(cols) > 5 else "",
        amount=amount,
    )


def _accumulate_direct_txns(section: GLSection, inner_rows: dict) -> None:
    """Append direct Data-row transactions from inner_rows onto section."""
    if not inner_rows or "Row" not in inner_rows:
        return
    for inner_row in inner_rows["Row"]:
        if inner_row.get("type") != "Data":
            continue
        txn = _parse_txn_from_row(inner_row.get("ColData", []))
        if txn is None:
            continue
        section.direct_amount += txn.amount
        section.direct_count += 1
        section.transactions.append(txn)


def _absorb_direct_placeholders(section: GLSection) -> None:
    """Fold any unnamed `__direct__` child sections into their parent."""
    kept: list[GLSection] = []
    for child in section.children:
        if child.name == "__direct__":
            section.direct_amount += child.direct_amount
            section.direct_count += child.direct_count
            section.transactions.extend(child.transactions)
        else:
            kept.append(child)
    section.children = kept


def _parse_gl_rows(rows_obj: dict) -> list[GLSection]:
    """Parse GL Rows object into list of GLSection."""
    sections: list[GLSection] = []
    if not rows_obj or "Row" not in rows_obj:
        return sections

    for row in rows_obj["Row"]:
        if row.get("type") != "Section":
            continue

        header_cols = row.get("Header", {}).get("ColData", [])
        name = header_cols[0].get("value", "").strip() if header_cols else ""
        acct_id = header_cols[0].get("id", "") if header_cols else ""
        inner_rows = row.get("Rows", {})

        if not name:
            placeholder = GLSection("__direct__", acct_id)
            _accumulate_direct_txns(placeholder, inner_rows)
            sections.append(placeholder)
            continue

        section = GLSection(name, acct_id)
        _accumulate_direct_txns(section, inner_rows)
        section.children = _parse_gl_rows(inner_rows)
        _absorb_direct_placeholders(section)
        sections.append(section)

    return sections


class _SectionIndex(dict[str, GLSection]):
    """Name lookup with a separate namespace for account IDs."""

    def __init__(self) -> None:
        super().__init__()
        self.by_id: dict[str, GLSection] = {}


def _build_section_index(sections: list[GLSection]) -> _SectionIndex:
    """Index all nested sections by name and account ID in one traversal."""
    index = _SectionIndex()

    def walk(items: list[GLSection]) -> None:
        for section in items:
            index[section.name] = section
            if section.id:
                index.by_id[section.id] = section
            walk(section.children)

    walk(sections)
    return index


def _id_conflicts(section: GLSection, acct_id: str) -> bool:
    """Return True when both account IDs are present and differ."""
    return bool(acct_id and section.id and section.id != acct_id)


def _find_gl_section(
    section_idx: dict[str, GLSection], name: str, acct_id: str = ""
) -> GLSection | None:
    """Find a GL section by ID, or by exact/suffix name without conflicting IDs."""
    if acct_id and isinstance(section_idx, _SectionIndex):
        match = section_idx.by_id.get(acct_id)
        if match is not None:
            return match

    match = section_idx.get(name)
    if match is not None and not _id_conflicts(match, acct_id):
        return match

    suffix = f" {name}"
    for key, section in section_idx.items():
        if key.endswith(suffix) and not _id_conflicts(section, acct_id):
            return section
    return None


def _extract_dates_from_gl(gl_data: dict) -> tuple[str | None, str | None]:
    """Extract earliest and latest transaction dates from raw GL data."""
    dates: list[str] = []

    def walk(rows_obj: dict) -> None:
        """Collect date-shaped values from nested report rows."""
        if not rows_obj or "Row" not in rows_obj:
            return
        for row in rows_obj["Row"]:
            if row.get("type") == "Data":
                cols = row.get("ColData", [])
                if cols:
                    val = cols[0].get("value", "")
                    if len(val) == 10 and val[4] == "-" and val[7] == "-":
                        dates.append(val)
            elif row.get("type") == "Section":
                walk(row.get("Rows", {}))

    walk(gl_data.get("Rows", {}))
    if not dates:
        return None, None
    dates.sort()
    return dates[0], dates[-1]


def _collapse_tree(node: dict) -> dict:
    """Collapse a tree to a single node (no children) for --no-sub mode."""
    return {"name": node["name"], "id": node["id"], "children": []}


_FindSection = Callable[[dict[str, GLSection], str, str], Optional[GLSection]]


def _compute_subtotal(
    section_idx: dict[str, GLSection], node: dict, *, find_section: _FindSection = _find_gl_section
) -> tuple[float, int]:
    """Compute total for a tree node (own + children, recursively)."""
    section = find_section(section_idx, node["name"], node.get("id", ""))
    if not node["children"]:
        return _total_pair(section)

    total_amt, total_cnt = _direct_pair(section)
    for child in node["children"]:
        c_amt, c_cnt = _compute_subtotal(section_idx, child, find_section=find_section)
        total_amt += c_amt
        total_cnt += c_cnt
    return total_amt, total_cnt
