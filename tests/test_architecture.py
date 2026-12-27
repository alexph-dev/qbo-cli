"""Package structure, accounting guard wiring, and CLI regression tests."""

from __future__ import annotations

import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from unittest.mock import Mock, call, patch

import pytest

from qbo_cli.auth import TokenManager
from qbo_cli.cli_options import _parse_date
from qbo_cli.client import QBOClient
from qbo_cli.config import Config
from qbo_cli.staff_cash import GUARDED_ENTITIES

ROOT = Path(__file__).resolve().parents[1]
Modules = dict[str, ast.Module]


@pytest.fixture(scope="module")
def modules() -> Modules:
    """Return parsed source trees keyed by fully qualified module name."""
    trees = {}
    for path in (ROOT / "qbo_cli").rglob("*.py"):
        name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        trees[name.removesuffix(".__init__")] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return trees


def _imports(node: ast.Import | ast.ImportFrom, package: str) -> set[str]:
    """Return possible module targets for an import in the given package."""
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names}
    base = resolve_name("." * node.level + (node.module or ""), package)
    return {base, *(f"{base}.{alias.name}" for alias in node.names)}


@pytest.mark.parametrize(
    "statement,expected",
    [
        ("import qbo_cli.gl.parse as parser", {"qbo_cli.gl.parse"}),
        ("from qbo_cli.gl import parse", {"qbo_cli.gl", "qbo_cli.gl.parse"}),
        ("from . import parse", {"qbo_cli.gl", "qbo_cli.gl.parse"}),
        ("from ..gl import parse", {"qbo_cli.gl", "qbo_cli.gl.parse"}),
    ],
)
def test_import_targets(statement: str, expected: set[str]) -> None:
    """Resolve package and submodule targets from inside a nested package."""
    node = ast.parse(statement).body[0]
    assert isinstance(node, (ast.Import, ast.ImportFrom))
    assert _imports(node, "qbo_cli.gl") == expected


def test_acyclic_imports(modules: Modules) -> None:
    """Check all local imports, including those inside functions and packages."""
    graph: dict[str, set[str]] = {}
    for name, tree in modules.items():
        package = name if (ROOT / name.replace(".", "/")).is_dir() else name.rpartition(".")[0]
        graph[name] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                graph[name].update(target for target in _imports(node, package) if target in modules)

    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        pytest.fail(f"Import cycle: {' -> '.join(reversed(error.args[1]))}")


def test_static_hygiene(modules: Modules) -> None:
    """Report unsafe calls and mutable defaults with their source locations."""
    violations = []
    for name, tree in modules.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                callee = ast.unparse(node.func)
                if callee in {"eval", "exec", "os.system"}:
                    violations.append(f"{name}:{node.lineno} calls {callee}")
                if callee == "subprocess.run" and any(
                    kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                    for kw in node.keywords
                ):
                    violations.append(f"{name}:{node.lineno} uses shell=True")
            elif isinstance(node, ast.arguments):
                violations.extend(
                    f"{name}:{default.lineno} mutable default"
                    for default in (*node.defaults, *node.kw_defaults)
                    if isinstance(default, (ast.List, ast.Dict))
                )
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize("handler", ["cmd_create", "cmd_update", "cmd_raw"])
def test_write_guard_calls(modules: Modules, handler: str) -> None:
    """Require each write handler to call the staff-cash guard."""
    functions = {node.name: node for node in modules["qbo_cli.commands"].body if isinstance(node, ast.FunctionDef)}
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "guard_write"
        for node in ast.walk(functions[handler])
    ), f"{handler} must call guard_write"


def test_guarded_entities() -> None:
    """Keep cash, payment, and credit transactions covered by the guard."""
    assert {
        "purchase",
        "salesreceipt",
        "refundreceipt",
        "deposit",
        "transfer",
        "journalentry",
        "payment",
        "billpayment",
        "bill",
        "creditcardpayment",
        "vendorcredit",
    } <= GUARDED_ENTITIES


def test_non_json_success(
    fake_config: Config, fake_token_mgr: TokenManager, capsys: pytest.CaptureFixture[str]
) -> None:
    """Report an invalid gateway response with its status and bounded body."""
    client = QBOClient(fake_config, fake_token_mgr)
    response = Mock(ok=True, status_code=200, text="<html>" + "x" * 500)
    response.json.side_effect = ValueError

    with patch("qbo_cli.client.requests.request", return_value=response), pytest.raises(SystemExit) as error:
        client.request("GET", "invoice/42")

    assert error.value.code == 1
    assert capsys.readouterr().err == f"Error: Invalid JSON in QBO API response (HTTP 200): {response.text[:500]}\n"


@pytest.mark.parametrize("operation,wrapper,entity_id", [("delete", "Invoice", "42"), ("void", "SalesReceipt", "7")])
def test_lowercase_mutation(mock_client: QBOClient, operation: str, wrapper: str, entity_id: str) -> None:
    """Post the unwrapped record including its SyncToken for lowercase input."""
    entity = wrapper.lower()
    record = {"Id": entity_id, "SyncToken": "3"}
    request = mock_client.request
    assert isinstance(request, Mock)
    request.side_effect = [{wrapper: record}, {"status": "ok"}]

    result = getattr(mock_client, operation)(entity, entity_id)

    assert result == {"status": "ok"}
    assert request.call_args_list == [
        call("GET", f"{entity}/{entity_id}"),
        call("POST", entity, params={"operation": operation}, json_body=record),
    ]


@pytest.mark.parametrize("value", ["2025-02-28", "28.02.2025", "28/02/2025"])
def test_valid_date(value: str) -> None:
    """Normalize each supported input format to ISO."""
    assert _parse_date(value) == "2025-02-28"


@pytest.mark.parametrize("value", ["2025-02-30", "2025-13-01", "not-a-date"])
def test_invalid_date(value: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Report invalid calendar dates and malformed input through die()."""
    with pytest.raises(SystemExit) as error:
        _parse_date(value)

    assert error.value.code == 1
    assert f"Cannot parse date '{value}'. Use YYYY-MM-DD or DD.MM.YYYY." in capsys.readouterr().err
