"""Defects recorded by platform ADR-3460 (adr-graph correctness), 2026-12-10.

Each test is ``xfail(strict=True)``: it documents a measured defect and turns into a
hard failure the moment the defect is fixed, so the marker must be removed in the
same change. Plane: PLATFORM (see the ADR's References).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from adr_graph.graph import Graph

FM = "---\nid: {id}\ntitle: t\ntype: adr\ntimestamp: 2026-09-06\nstatus: accepted\n{extra}---\n\n# {id}\n{body}"


def _write(root: Path, name: str, id_: str, extra: str = "", body: str = "") -> None:
    (root / name).write_text(FM.format(id=id_, extra=extra, body=body), encoding="utf-8")


@pytest.mark.xfail(
    strict=True,
    reason="ADR-3460 3460-IDS: canon() truncates ADR-9906-READINESS to ADR-9906; the dict drops one document",
)
def test_ids_with_suffix_are_distinct_nodes(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "9906-decision.md", "ADR-9906")
    _write(
        root, "adr-9906-plan.md", "ADR-9906-READINESS", extra="related:\n  - ADR-9906\n", body="\nCites [[ADR-9906]].\n"
    )
    g = Graph.build(root)
    assert "ADR-9906" in g.adrs and "ADR-9906-READINESS" in g.adrs, "both documents must survive parsing"
    assert "ADR-9906" in g.out["ADR-9906-READINESS"], "the plan relates to the decision, not to itself"
    assert "duplicate_id" not in g.report()["defects"] or not g.report()["defects"]["duplicate_id"]


@pytest.mark.xfail(
    strict=True,
    reason="ADR-3460 3460-IDS: two documents with one canonical id are silently merged instead of reported as duplicate_id",
)
def test_two_documents_one_id_is_a_defect(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0042-a.md", "ADR-42")
    _write(root, "0042-b.md", "ADR-42")
    rep = Graph.build(root).report()
    assert rep["defects"].get("duplicate_id"), "same id twice must be reported, never overwritten"


@pytest.mark.xfail(
    strict=True,
    reason="ADR-3460 3460-SIBLING: sibling_ids is used only to label references; a local id colliding with a sibling root's id is not reported",
)
def test_local_id_colliding_with_sibling_root_is_reported(tmp_path: Path):
    root = tmp_path / "platform" / "docs" / "adr"
    sib = tmp_path / "build" / "docs" / "adr"
    root.mkdir(parents=True)
    sib.mkdir(parents=True)
    _write(sib, "3533-elsewhere.md", "ADR-3533")
    (root / "0000-policy.md").write_text(
        "---\ntype: policy\ntitle: Policy\ntimestamp: 2026-09-06\nstandalone: true\n"
        "sibling_roots:\n  - ../../../build/docs/adr\n---\n\n# Policy\n",
        encoding="utf-8",
    )
    _write(root, "3533-local.md", "ADR-3533")
    rep = Graph.build(root).report()
    assert rep["defects"].get("sibling_collision"), "ADR-3533 exists in a declared sibling root (ADR-3507)"


@pytest.mark.xfail(
    strict=True, reason="ADR-3460 3460-SIBLING: a declared sibling root that does not exist is skipped silently"
)
def test_missing_sibling_root_is_a_defect(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    (root / "0000-policy.md").write_text(
        "---\ntype: policy\ntitle: Policy\ntimestamp: 2026-09-06\nstandalone: true\n"
        "sibling_roots:\n  - ../../job/docs/adr\n---\n\n# Policy\n",
        encoding="utf-8",
    )
    _write(root, "0001-a.md", "ADR-1", extra="standalone: true\n")
    rep = Graph.build(root).report()
    assert rep["defects"].get("sibling_root_missing"), (
        "a policy naming a root that is not there is the ADR-9970 failure"
    )


@pytest.mark.xfail(
    strict=True,
    reason="ADR-3460 3460-BASELINE: validate has no baseline; ok is computed on all defects, so it is false forever on a corpus with old rot",
)
def test_report_splits_defects_against_a_baseline(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", body="\nCites [[ADR-999]] which exists nowhere.\n")
    g = Graph.build(root)
    rep = g.report(baseline=None)  # signature per 3460-BASELINE
    assert "new_since" in rep["defects"] and "pre_existing" in rep["defects"]
