#!/usr/bin/env python3
"""Validate the structure and traceability floor of SolenOS constitutional governance.

This is a documentation-integrity gate only. It does not certify application behavior.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from validate_quality_contracts import validate_registry

ROOT = Path(__file__).resolve().parents[2]
GOVERNANCE = ROOT / "docs" / "governance"
MASTER = ROOT / "docs" / "SOLENOS_MASTER_VALUES.md"
REGISTER = GOVERNANCE / "CONSTITUTIONAL_COMPLIANCE_REGISTER.md"
MATRIX = GOVERNANCE / "CONSTITUTIONAL_ENFORCEMENT_MATRIX.md"
COVERAGE = GOVERNANCE / "CONSTITUTIONAL_TEST_COVERAGE.md"
RELEASE = GOVERNANCE / "CONSTITUTIONAL_RELEASE_REPORT.md"

VALID_STATUSES = {
    "Verified", "Implemented", "Partial", "Documentation-only",
    "Missing", "Not applicable", "Blocked",
}


def fail(message: str) -> None:
    print(f"CONSTITUTIONAL REGISTER INVALID: {message}", file=sys.stderr)
    raise SystemExit(1)


def read(path: Path) -> str:
    if not path.is_file():
        fail(f"required governance file is missing: {path.relative_to(ROOT)}")
    return path.read_text(encoding="utf-8")


def markdown_table_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def main() -> None:
    master = read(MASTER)
    register = read(REGISTER)
    matrix = read(MATRIX)
    coverage = read(COVERAGE)
    release = read(RELEASE)

    values = re.findall(r"^\s*- \*\*V(\d{2}) [^*]+\*\*", master, re.MULTILINE)
    if len(values) != 40 or sorted(values) != [f"{n:02d}" for n in range(1, 41)]:
        fail(f"Master Values Registry must define V01–V40 exactly once; found {len(values)} entries")

    if not re.search(r"\*\*Backend baseline:\*\* `[0-9a-f]{40}`", register):
        fail("register must identify an exact 40-character backend SHA")
    if not re.search(r"\*\*Frontend baseline:\*\* `[0-9a-f]{40}`", register):
        fail("register must identify an exact 40-character frontend SHA")

    # The working 100-rule index must cover each number exactly once. It is
    # intentionally a traceability index, not a second policy authority.
    covered: list[int] = []
    range_rows = 0
    for line in register.splitlines():
        if not line.startswith("|"):
            continue
        cells = markdown_table_cells(line)
        if len(cells) < 6 or not re.fullmatch(r"\d{2}[–-]\d{2,3}", cells[0]):
            continue
        start, end = map(int, re.split("[–-]", cells[0]))
        if start > end or start < 1 or end > 100:
            fail(f"invalid working rule range: {cells[0]}")
        covered.extend(range(start, end + 1))
        range_rows += 1
        status_cell = cells[3]
        if status_cell not in VALID_STATUSES and not all(
            status in VALID_STATUSES for status in re.split(r"\s*/\s*", status_cell)
        ):
            fail(f"unknown status in range {cells[0]}: {status_cell}")
    if range_rows == 0 or sorted(covered) != list(range(1, 101)):
        fail("working rule ranges must cover 01–100 exactly once with no gaps or overlaps")

    # The matrix is expected to have a header plus concrete policy rows. This
    # catches accidental truncation, not whether the described controls work.
    matrix_rows = [
        markdown_table_cells(line)
        for line in matrix.splitlines()
        if line.startswith("|") and not re.match(r"^\|\s*[-:| ]+\s*\|?$", line)
    ]
    if len(matrix_rows) < 12:
        fail("enforcement matrix has too few rows; expected its header and policy families")
    for row in matrix_rows[1:]:
        if len(row) < 7:
            fail(f"enforcement matrix row has fewer than seven columns: {row[0] if row else '(empty)'}")
        if not row[0] or not row[1] or not row[4] or not row[5]:
            fail("enforcement matrix row is missing policy, authority, enforcement, or failure behavior")

    for heading in (
        "## 2. Existing test anchors found in source",
        "## 3. Required negative-test suites",
        "## 4. Exact-main CI baseline observed",
        "## 6. Required continuous gate",
    ):
        if heading not in coverage:
            fail(f"test coverage document is missing required section: {heading}")

    if "NOT CERTIFIED" not in release:
        fail("initial release report must explicitly state NOT CERTIFIED")

    quality_errors = validate_registry(ROOT)
    if quality_errors:
        for error in quality_errors:
            fail(f"quality contract register: {error}")

    print(
        "PASS: constitutional governance documents are structurally complete "
        "(40 canonical values; working rules 01–100 covered once; enforcement "
        "matrix, test coverage and executable quality contract mappings present). "
        "This is not a behavioral compliance certification."
    )


if __name__ == "__main__":
    main()
