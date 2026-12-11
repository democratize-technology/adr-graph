"""Correctness tests for platform ADR-3460 (adr-graph correctness).

Covers all four requirement groups:
- 3460-IDS: suffixed ids preserved whole; duplicate canonical ids reported, never dropped.
- 3460-SIBLING: missing declared sibling roots reported as defects; shared per-repo ids reported as signals.
- 3460-BASELINE: git-ref baseline splits defects into new_since / pre_existing (including relative sibling roots and CLI --baseline).
- 3460-NOROT: remediate_dark_nodes and remediate_drift never write unresolved links, leave cross-root mentions as prose, and emit unified diffs in dry runs.
"""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from adr_graph.__main__ import _cli
from adr_graph.graph import Graph
from adr_graph.mutate import remediate_dark_nodes, remediate_drift

FM = "---\nid: {id}\ntitle: t\ntype: {doc_type}\ntimestamp: 2026-09-06\nstatus: accepted\n{extra}---\n\n# {id}\n{body}"


def _write(
    root: Path,
    name: str,
    id_: str,
    extra: str = "",
    body: str = "",
    doc_type: str = "adr",
) -> Path:
    p = root / name
    p.write_text(FM.format(id=id_, doc_type=doc_type, extra=extra, body=body), encoding="utf-8")
    return p


# --- 3460-IDS ---


def test_ids_with_suffix_are_distinct_nodes(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "9906-decision.md", "ADR-9906", body="\nLinks [[adr-9906-readiness-epic|ADR-9906-READINESS]].\n")
    _write(root, "adr-9906-readiness-epic.md", "ADR-9906-READINESS", body="\nLinks [[9906-decision|ADR-9906]].\n")
    g = Graph.build(root)
    assert set(g.adrs) == {"ADR-9906", "ADR-9906-READINESS"}
    assert not g.report()["defects"].get("duplicate_id")


def test_ids_duplicate_two_documents_one_id_is_a_defect(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0100-first.md", "ADR-100")
    _write(root, "0100-second.md", "ADR-100")
    rep = Graph.build(root).report()
    dups = rep["defects"].get("duplicate_id")
    assert dups and len(dups) == 1
    assert dups[0]["id"] == "ADR-100"
    assert len(dups[0]["paths"]) == 2
    assert rep["ok"] is False


# --- 3460-SIBLING ---


def test_sibling_shared_id_is_a_signal_not_a_defect(tmp_path: Path):
    root = tmp_path / "platform" / "docs" / "adr"
    sib = tmp_path / "build" / "docs" / "adr"
    root.mkdir(parents=True)
    sib.mkdir(parents=True)
    _write(sib, "3533-in-build.md", "ADR-3533")
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../build/docs/adr\ndisallow_singletons: false\n",
    )
    _write(root, "3533-local.md", "ADR-3533")
    rep = Graph.build(root).report()
    assert "sibling_collision" not in rep["defects"]
    assert [x["id"] for x in rep["signals"]["shared_ids_with_sibling_roots"]] == ["ADR-3533"]
    assert "sibling_collision" not in Graph._ROT
    assert rep["ok"] is True


def test_sibling_missing_root_is_a_defect(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../does-not-exist/docs/adr\ndisallow_singletons: false\n",
    )
    rep = Graph.build(root).report()
    assert rep["defects"].get("sibling_root_missing") == ["../../does-not-exist/docs/adr"]
    assert rep["ok"] is False


# --- 3460-BASELINE ---


def test_baseline_none_marks_all_defects_new(tmp_path: Path):
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", body="\nCites [[ADR-999]] which exists nowhere.\n")
    rep = Graph.build(root).report(baseline=None)
    assert rep["new_since"]["broken_dead_links"]
    assert rep["pre_existing"]["broken_dead_links"] == []
    assert rep["ok"] is False


def test_baseline_git_ref_splits_pre_existing_and_new_defects(tmp_path: Path):
    sib = tmp_path / "build" / "docs" / "adr"
    sib.mkdir(parents=True)
    _write(sib, "0622-edge.md", "ADR-622")

    repo = tmp_path / "platform"
    root = repo / "docs" / "adr"
    root.mkdir(parents=True)
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../build/docs/adr\ndisallow_singletons: false\n",
    )
    # Pre-existing broken dead link + valid cross-repo sibling link
    _write(
        root,
        "0001-legacy.md",
        "ADR-1",
        extra="related:\n  - ADR-622\n",
        body="\nOld dead link [[ADR-888]].\n",
    )

    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "baseline"], check=True, capture_output=True)

    # At HEAD with no new defects: pre-existing broken link is isolated, ok is True
    rep_clean = Graph.build(root).report(baseline="HEAD")
    assert rep_clean["ok"] is True
    assert rep_clean["new_since"]["broken_dead_links"] == []
    assert len(rep_clean["pre_existing"]["broken_dead_links"]) == 1
    assert rep_clean["new_since"]["sibling_root_missing"] == []
    assert _cli(["validate", "--baseline", "HEAD", str(root)]) == 0

    # Introduce a new defect after HEAD: ok flips to False
    _write(root, "0002-new.md", "ADR-2", body="\nIntroduces [[ADR-777]] dead link.\n")
    rep_dirty = Graph.build(root).report(baseline="HEAD")
    assert rep_dirty["ok"] is False
    assert rep_dirty["new_since"]["broken_dead_links"] == [{"from": "ADR-2", "to": "ADR-777"}]
    assert len(rep_dirty["pre_existing"]["broken_dead_links"]) == 1
    assert _cli(["validate", "--baseline", "HEAD", str(root)]) == 1


def test_baseline_invalid_git_ref_fails_closed(tmp_path: Path):
    repo = tmp_path / "repo"
    root = repo / "docs" / "adr"
    root.mkdir(parents=True)
    _write(root, "0001-a.md", "ADR-1")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    with pytest.raises(subprocess.CalledProcessError):
        Graph.build(root).report(baseline="nonexistent-ref-xyz")


# --- 3460-NOROT ---


def test_norot_remediate_dark_nodes_skips_cross_root_and_unresolved_and_emits_diff(tmp_path: Path):
    sib = tmp_path / "infra" / "docs" / "adr"
    sib.mkdir(parents=True)
    _write(sib, "0046-alb.md", "ADR-46")
    _write(sib, "0100-shared.md", "ADR-100")

    root = tmp_path / "platform" / "docs" / "adr"
    root.mkdir(parents=True)
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../infra/docs/adr\ndisallow_singletons: false\n",
    )
    _write(root, "0100-local.md", "ADR-100")
    src = _write(
        root,
        "0200-caller.md",
        "ADR-200",
        body=(
            "\nLocal prose mention ADR-100 should link.\n"
            "Sibling-only prose mention ADR-046 must stay prose.\n"
            "Prefixed cross-root mention infrastructure-ADR-100 must NOT rewrite to local ADR-100.\n"
            "Unknown prose mention ADR-999 must stay prose.\n"
        ),
    )
    before = src.read_text(encoding="utf-8")

    # Dry run: emits unified diff, writes nothing to disk, reports skipped mentions
    dry = asyncio.run(remediate_dark_nodes(root, dry_run=True))
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert src.read_text(encoding="utf-8") == before
    assert "0200-caller.md" in dry["diffs"]
    diff_txt = dry["diffs"]["0200-caller.md"]
    assert "--- a/0200-caller.md" in diff_txt
    assert "+Local prose mention [[0100-local|ADR-100]] should link." in diff_txt
    assert "[[ADR-046]]" not in diff_txt
    assert "infrastructure-[[" not in diff_txt
    assert "[[ADR-999]]" not in diff_txt

    skipped_refs = {(s["raw_ref"], s["reason"]) for s in dry["skipped_unresolved"] if s["adr"] == "ADR-200"}
    assert ("ADR-046", "cross_root") in skipped_refs
    assert ("infrastructure-ADR-100", "cross_root") in skipped_refs
    assert ("ADR-999", "unresolved") in skipped_refs

    # Apply: writes local link only, creates zero broken dead links
    applied = asyncio.run(remediate_dark_nodes(root, dry_run=False))
    assert applied["ok"] is True
    after = src.read_text(encoding="utf-8")
    assert "[[0100-local|ADR-100]]" in after
    assert "Sibling-only prose mention ADR-046 must stay prose." in after
    assert "Prefixed cross-root mention infrastructure-ADR-100 must NOT rewrite" in after
    assert "Unknown prose mention ADR-999 must stay prose." in after
    assert Graph.build(root).report()["defects"]["broken_dead_links"] == []


def test_norot_remediate_drift_never_writes_unresolved_wikilink_and_emits_diff(tmp_path: Path):
    sib = tmp_path / "build" / "docs" / "adr"
    sib.mkdir(parents=True)
    _write(sib, "0622-edge.md", "ADR-622")

    root = tmp_path / "platform" / "docs" / "adr"
    root.mkdir(parents=True)
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../build/docs/adr\ndisallow_singletons: false\n",
    )
    _write(root, "0010-target.md", "ADR-10")
    src = _write(
        root,
        "0020-drifted.md",
        "ADR-20",
        extra="related:\n  - ADR-10\n  - ADR-622\n  - ADR-999\n",
        body="\nBody without links yet.\n",
    )
    before = src.read_text(encoding="utf-8")

    dry = asyncio.run(remediate_drift(root, dry_run=True))
    assert dry["ok"] is True
    assert src.read_text(encoding="utf-8") == before
    assert "0020-drifted.md" in dry["diffs"]
    diff_txt = dry["diffs"]["0020-drifted.md"]
    assert "+- [[0010-target|ADR-10]]" in diff_txt
    assert "ADR-622]]" not in diff_txt
    assert "ADR-999]]" not in diff_txt
    skipped_targets = {(s["target"], s["reason"]) for s in dry["skipped_unresolved"]}
    assert ("ADR-622", "cross_root") in skipped_targets
    assert ("ADR-999", "unresolved") in skipped_targets

    asyncio.run(remediate_drift(root, dry_run=False))
    after = src.read_text(encoding="utf-8")
    assert "- [[0010-target|ADR-10]]" in after
    assert "[[ADR-622]]" not in after
    assert "[[ADR-999]]" not in after
