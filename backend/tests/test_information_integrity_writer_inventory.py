"""Guard the canonical CareAssertion write boundary against new bypasses."""
import ast
from pathlib import Path
import re


BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND_ROOT / "app"
ALLOWED_ASSERTION_WRITER = Path("services/care_continuity.py")
RAW_ASSERTION_DML = re.compile(r"\b(?:insert\s+into|update|delete\s+from)\s+care_assertions\b", re.IGNORECASE)


def _is_care_assertion_constructor(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "CareAssertion"
    )


def _is_core_table_dml(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"insert", "update", "delete"}
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "__table__"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "CareAssertion"
    )


def _is_direct_dml_statement(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"insert", "update", "delete"}
        and bool(node.args)
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "CareAssertion"
    )


def test_production_assertion_writes_use_the_canonical_service():
    violations = []
    for path in APP_ROOT.rglob("*.py"):
        relative = path.relative_to(APP_ROOT)
        if relative == ALLOWED_ASSERTION_WRITER or relative == Path("models/care_continuity.py"):
            continue
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            violations.append(f"{relative}: cannot parse for writer audit: {exc}")
            continue
        for node in ast.walk(tree):
            if _is_care_assertion_constructor(node) or _is_core_table_dml(node) or _is_direct_dml_statement(node):
                violations.append(f"{relative}:{getattr(node, 'lineno', '?')}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and RAW_ASSERTION_DML.search(node.value):
                violations.append(f"{relative}:{getattr(node, 'lineno', '?')} raw SQL DML")
    assert not violations, (
        "CareAssertion production writes and mutations must use the canonical "
        "care_continuity service; review and explicitly update this guard before "
        f"adding another writer. Found: {violations}"
    )
