"""Correctness and security tests for platform ADR-3460 (adr-graph correctness).

Covers all four requirement groups across happy, unhappy, edge, and failure modes
(Constitution Article III Section 3.5):
- 3460-IDS: suffixed ids preserved verbatim; lowercase digit/acronym slugs do not truncate
  into false suffixes; duplicate canonical ids reported with root-relative paths, never dropped.
- 3460-SIBLING: missing/out-of-bounds/home-expanded sibling roots reported as defects (CWE-22);
  shared per-repo ids (including suffixed sibling ADRs) reported as signals with relative paths.
- 3460-BASELINE: git-ref baseline splits defects into new_since / pre_existing (including
  pre-existing duplicate_id, relative sibling roots, CLI --baseline, format_validate rendering,
  and CWE-88 git argument-injection rejection).
- 3460-NOROT: remediate_dark_nodes and remediate_drift preserve raw frontmatter bytes, never
  corrupt existing piped wikilinks/code blocks/Markdown links, insert links inside ## References
  before trailing sections, skip unresolved & hyphenated cross-root mentions, and emit unified diffs.
"""

from __future__ import annotations

import asyncio
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

from adr_graph.__main__ import _cli
from adr_graph.config import sibling_root_ids
from adr_graph.formatters import format_mutation, format_validate
from adr_graph.graph import _GIT_ENV_SCRUB, Graph, _safe_extract_tar
from adr_graph.mutate import remediate_dark_nodes, remediate_drift
from adr_graph.parser import canon, parse_file

FM = "---\nid: {id}\ntitle: t\ntype: {doc_type}\ntimestamp: 2026-09-06\nstatus: accepted\n{extra}---\n\n# {id}\n{body}"


@pytest.fixture(autouse=True)
def _isolate_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scrub inherited git hook environment variables so subprocess git calls stay isolated."""
    for var in _GIT_ENV_SCRUB:
        monkeypatch.delenv(var, raising=False)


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


def _git_commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Reasoning∴Services",
            "-c",
            "user.email=contact@reasoning.services",
            "commit",
            "-m",
            message,
        ],
        check=True,
        capture_output=True,
    )


# --- 3460-IDS ---


def test_ids_with_suffix_are_distinct_nodes_and_slugs_do_not_corrupt(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "9906-decision.md", "ADR-9906", body="\nLinks [[adr-9906-readiness-epic|ADR-9906-READINESS]].\n")
    _write(root, "adr-9906-readiness-epic.md", "ADR-9906-READINESS", body="\nLinks [[9906-decision|ADR-9906]].\n")
    _write(root, "9906-v2.md", "ADR-9906-v2", extra="standalone: true\n")
    g = Graph.build(root)
    assert set(g.adrs) == {"ADR-9906", "ADR-9906-READINESS", "ADR-9906-v2"}
    assert not g.report()["defects"].get("duplicate_id")

    # Edge cases: lowercase slugs starting with digits or uppercase acronym prefixes
    assert canon("ADR-3521-2fa-auth") == "ADR-3521"
    assert canon("ADR-3521-12-factor") == "ADR-3521"
    assert canon("ADR-3521-KMS-key") == "ADR-3521"
    assert canon("adr-9906-READINESS") == "ADR-9906-READINESS"


def test_ids_duplicate_two_documents_one_id_is_a_defect_with_relative_paths(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0100-first.md", "ADR-100")
    _write(root, "0100-second.md", "ADR-100")
    rep = Graph.build(root).report()
    dups = rep["defects"].get("duplicate_id")
    assert dups == [{"id": "ADR-100", "paths": ["0100-first.md", "0100-second.md"]}]
    assert rep["meta"]["adrs"] == 1
    assert rep["meta"]["documents_on_disk"] == 2
    assert rep["ok"] is False


def test_ids_invalid_utf8_fails_closed(tmp_path: Path) -> None:
    bad = tmp_path / "0001-bad.md"
    bad.write_bytes(b"---\nid: ADR-1\n---\n\xff\xfeinvalid\n")
    with pytest.raises(UnicodeDecodeError):
        parse_file(bad)


# --- 3460-SIBLING ---


def test_sibling_shared_id_and_suffixed_sibling_are_signals_without_host_path_leak(tmp_path: Path) -> None:
    root = tmp_path / "platform" / "docs" / "adr"
    sib = tmp_path / "build" / "docs" / "adr"
    root.mkdir(parents=True)
    sib.mkdir(parents=True)
    _write(sib, "0000-policy.md", "ADR-0000", doc_type="policy", extra="disallow_singletons: false\n")
    _write(sib, "3533-in-build.md", "ADR-3533")
    _write(sib, "adr-9906-readiness-epic.md", "ADR-9906-READINESS")
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../build/docs/adr\ndisallow_singletons: false\n",
    )
    _write(root, "3533-local.md", "ADR-3533", extra="related:\n  - ADR-9906-READINESS\n")

    g = Graph.build(root)
    assert "ADR-9906-READINESS" in g.sibling_ids
    assert "ADR-0" not in g.sibling_ids
    assert sibling_root_ids(root, g.policy) == g.sibling_ids

    rep = g.report()
    assert "sibling_collision" not in rep["defects"]
    shared = rep["signals"]["shared_ids_with_sibling_roots"]
    assert [x["id"] for x in shared] == ["ADR-3533"]
    assert all(not p.startswith("/") for p in shared[0]["paths"])
    assert rep["ok"] is True


def test_sibling_missing_and_traversal_roots_are_defects(tmp_path: Path) -> None:
    from adr_graph.config import _workspace_ceiling

    # Shallow/container anchor paths must never collapse ceiling to filesystem root '/'
    assert _workspace_ceiling(Path("/adr")) != Path("/")
    assert _workspace_ceiling(Path("/app/docs/adr")) != Path("/")
    assert _workspace_ceiling(Path("/work/platform/docs/adr")) != Path("/")
    deep_anchor = tmp_path / "outer" / "ws" / "platform" / "docs" / "adr"
    deep_anchor.mkdir(parents=True)
    assert _workspace_ceiling(deep_anchor) == (tmp_path / "outer" / "ws").resolve()

    # Exact 3-vs-4 level boundary: 3 levels up (../../../allowed_sib) is inside ws;
    # 4 levels up (../../../../escaped_four_up) is outside ws and MUST be rejected.
    allowed_sib = tmp_path / "outer" / "ws" / "allowed_sib"
    allowed_sib.mkdir(parents=True)
    _write(allowed_sib, "0100-ok.md", "ADR-100")

    escaped_four_up = tmp_path / "outer" / "escaped_four_up"
    escaped_four_up.mkdir(parents=True)
    _write(escaped_four_up, "0999-secret.md", "ADR-999")

    # Escaped file symlink inside an allowed sibling directory must NOT be indexed
    (allowed_sib / "0999-symlink.md").symlink_to(escaped_four_up / "0999-secret.md")

    _write(
        deep_anchor,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra=(
            "sibling_roots:\n"
            "  - ../../../allowed_sib\n"
            "  - ../../../../escaped_four_up\n"
            "  - ../../does-not-exist/docs/adr\n"
            "  - ~/outside-home\n"
            "  - /etc\n"
            "  - ../../../../../../../../../tmp\n"
            "disallow_singletons: false\n"
        ),
    )
    g = Graph.build(deep_anchor)
    assert "ADR-100" in g.sibling_ids
    assert "ADR-999" not in g.sibling_ids
    rep = g.report()
    assert rep["defects"].get("sibling_root_missing") == [
        "../../../../escaped_four_up",
        "../../does-not-exist/docs/adr",
        "~/outside-home",
        "/etc",
        "../../../../../../../../../tmp",
    ]
    assert rep["ok"] is False


# --- 3460-BASELINE ---


def test_baseline_none_marks_all_defects_new(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", body="\nCites [[ADR-999]] which exists nowhere.\n")
    rep = Graph.build(root).report(baseline=None)
    assert rep["new_since"]["broken_dead_links"]
    assert rep["pre_existing"]["broken_dead_links"] == []
    assert rep["ok"] is False


def test_baseline_git_ref_splits_pre_existing_duplicates_and_new_defects(tmp_path: Path) -> None:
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
    _write(
        root,
        "0001-legacy.md",
        "ADR-1",
        extra="related:\n  - ADR-622\n",
        body="\nOld dead link [[ADR-888]].\n",
    )
    # Pre-existing duplicate_id must match across TemporaryDirectory snapshot
    _write(root, "0050-dup-a.md", "ADR-50")
    _write(root, "0050-dup-b.md", "ADR-50")

    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git_commit_all(repo, "baseline")

    rep_clean = Graph.build(root).report(baseline="HEAD")
    assert rep_clean["ok"] is True
    assert rep_clean["new_since"]["broken_dead_links"] == []
    assert rep_clean["new_since"]["duplicate_id"] == []
    assert len(rep_clean["pre_existing"]["broken_dead_links"]) == 1
    assert len(rep_clean["pre_existing"]["duplicate_id"]) == 1
    assert _cli(["validate", "--baseline", "HEAD", str(root)]) == 0
    assert _cli(["validate", "--baseline=HEAD", str(root)]) == 0

    rendered_ok = format_validate(rep_clean)
    assert "Pre-existing Defects (isolated)" in rendered_ok.content[0].text

    # Introduce a new defect after HEAD
    _write(root, "0002-new.md", "ADR-2", body="\nIntroduces [[ADR-777]] dead link.\n")
    rep_dirty = Graph.build(root).report(baseline="HEAD")
    assert rep_dirty["ok"] is False
    assert rep_dirty["new_since"]["broken_dead_links"] == [{"from": "ADR-2", "to": "ADR-777"}]
    assert _cli(["validate", "--baseline", "HEAD", str(root)]) == 1

    rendered_fail = format_validate(rep_dirty)
    assert "New Defects Since `HEAD`" in rendered_fail.content[0].text


def test_baseline_rejects_option_injection_empty_ref_non_git_and_bad_tar(tmp_path: Path) -> None:
    non_git = tmp_path / "plain" / "docs" / "adr"
    non_git.mkdir(parents=True)
    _write(non_git, "0001-a.md", "ADR-1")

    g_non_git = Graph.build(non_git)
    with pytest.raises(ValueError, match="Cannot resolve baseline"):
        g_non_git.report(baseline="HEAD")

    repo = tmp_path / "repo"
    root = repo / "docs" / "adr"
    root.mkdir(parents=True)
    _write(root, "0001-a.md", "ADR-1")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git_commit_all(repo, "init")

    g = Graph.build(root)
    for bad_ref in ("", "   ", "--output=/tmp/pwn.tar", "--exec=sh", "-n", "HEAD;rm", "nonexistent-ref-xyz"):
        with pytest.raises(ValueError):
            g.report(baseline=bad_ref)

    # CLI failure modes fail closed with exit status 2
    assert _cli(["validate", "--baseline"]) == 2
    assert _cli(["validate", "--baseline", "--force", str(root)]) == 2
    assert _cli(["validate", "--baseline=", str(root)]) == 2
    assert _cli(["validate", "--baseline=--output=/tmp/x", str(root)]) == 2

    # Symlink inside tar archive is refused (CWE-59)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name="evil.md")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(ValueError, match="Symlink/hardlink refused"):
        _safe_extract_tar(buf.getvalue(), tmp_path / "extract")


# --- 3460-NOROT ---


def test_norot_remediate_dark_nodes_protects_existing_links_code_and_frontmatter(tmp_path: Path) -> None:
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
    raw_doc = (
        "---\n"
        "id: ADR-200\n"
        "title: 'Quoted title: preserved verbatim'\n"
        "type: adr\n"
        "timestamp: '2026-09-06'\n"
        "status: accepted\n"
        "# frontmatter comment must survive body remediation\n"
        "---\n\n"
        "# ADR-200: Mentions ADR-100 in heading\n\n"
        "Already piped [[0100-local|ADR-100]] and markdown [ADR-100](./0100-local.md).\n"
        "Inline code `ADR-100` and path docs/adr/ADR-100.md stay untouched.\n"
        "```yaml\n"
        "id: ADR-100\n"
        "```\n"
        "Local prose mention ADR-100 should link.\n"
        "Sibling-only prose mention ADR-046 must stay prose.\n"
        "Hyphenated cross-root mention formal-logic-ADR-100 must NOT rewrite.\n"
        "Unknown prose mention ADR-999 must stay prose.\n"
    )
    src = root / "0200-caller.md"
    src.write_text(raw_doc, encoding="utf-8")

    dry = asyncio.run(remediate_dark_nodes(root, dry_run=True))
    assert dry["ok"] is True
    assert src.read_text(encoding="utf-8") == raw_doc
    diff_txt = dry["diffs"]["0200-caller.md"]
    assert "--- a/0200-caller.md" in diff_txt
    assert "+Local prose mention [[0100-local|ADR-100]] should link." in diff_txt
    assert "[[0100-local|[[0100-local|ADR-100]]]]" not in diff_txt

    # Formatter includes filename heading and diff block
    formatted = format_mutation(dry, "Dark Nodes", "desc")
    assert "`0200-caller.md`" in formatted.content[0].text

    skipped_list = [(s["raw_ref"], s["reason"]) for s in dry["skipped_unresolved"] if s["adr"] == "ADR-200"]
    assert skipped_list == [
        ("formal-logic-ADR-100", "cross_root"),
        ("ADR-046", "cross_root"),
        ("ADR-999", "unresolved"),
    ]

    asyncio.run(remediate_dark_nodes(root, dry_run=False))
    after = src.read_text(encoding="utf-8")
    assert "# frontmatter comment must survive body remediation" in after
    assert "title: 'Quoted title: preserved verbatim'" in after
    assert "Already piped [[0100-local|ADR-100]] and markdown [ADR-100](./0100-local.md)." in after
    assert "Inline code `ADR-100` and path docs/adr/ADR-100.md stay untouched." in after
    assert "Local prose mention [[0100-local|ADR-100]] should link." in after
    assert "Hyphenated cross-root mention formal-logic-ADR-100 must NOT rewrite." in after
    assert Graph.build(root).report()["defects"]["broken_dead_links"] == []


def test_norot_remediate_drift_inserts_inside_references_and_skips_unresolved(tmp_path: Path) -> None:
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
        extra="supersedes: null\nrelated:\n  - ADR-10\n  - ADR-622\n  - ADR-999\n",
        body="\n## References\n\n- Existing ref\n\n## Approval\n\nApproved.\n",
    )
    before = src.read_text(encoding="utf-8")

    dry = asyncio.run(remediate_drift(root, dry_run=True))
    assert dry["ok"] is True
    assert src.read_text(encoding="utf-8") == before
    assert [(s["target"], s["reason"]) for s in dry["skipped_unresolved"]] == [
        ("ADR-622", "cross_root"),
        ("ADR-999", "unresolved"),
    ]

    asyncio.run(remediate_drift(root, dry_run=False))
    after = src.read_text(encoding="utf-8")
    assert after.index("- [[0010-target|ADR-10]]") < after.index("## Approval")
    assert "[[ADR-622]]" not in after
    assert "[[ADR-999]]" not in after


# -- integration of ADR-3460 with file-name resolution, scaffolds, and UUID corpora ------


def test_baseline_partly_filled_scaffold_stays_pre_existing(tmp_path: Path) -> None:
    repo = tmp_path
    root = repo / "adr"
    root.mkdir()
    body = "\nTODO(adr-graph): one.\n\nTODO(adr-graph): two.\n"
    p = _write(root, "0001-a.md", "ADR-1", extra="standalone: true\n", body=body)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git_commit_all(repo, "baseline")
    p.write_text(p.read_text(encoding="utf-8").replace("TODO(adr-graph): one.", "Filled."), encoding="utf-8")
    rep = Graph.build(root).report(baseline="HEAD")
    assert rep["new_since"]["unfilled_scaffolds"] == []
    assert rep["pre_existing"]["unfilled_scaffolds"][0]["markers"] == 1
    assert rep["ok"] is True
    _write(root, "0002-b.md", "ADR-2", extra="standalone: true\n", body="\nTODO(adr-graph): new.\n")
    rep = Graph.build(root).report(baseline="HEAD")
    assert [r["adr"] for r in rep["new_since"]["unfilled_scaffolds"]] == ["ADR-2"] and rep["ok"] is False


def test_sibling_cross_repo_link_never_resolves_to_same_named_local_file(tmp_path: Path) -> None:
    root = tmp_path / "platform" / "docs" / "adr"
    root.mkdir(parents=True)
    _write(root, "runbook.md", "ADR-9", extra="standalone: true\n")
    _write(root, "0001-a.md", "ADR-1", extra="standalone: true\n", body="\n[rb](../../../infra/docs/adr/runbook.md)\n")
    g = Graph.build(root)
    assert "ADR-9" not in g.adrs["ADR-1"].body_refs
    assert "ADR-9" not in g.out["ADR-1"]


def test_ids_link_to_duplicate_file_is_not_dark_and_is_never_repointed(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "007-alpha.md", "ADR-7")
    _write(root, "007-beta.md", "ADR-7")
    _write(root, "008-c.md", "ADR-8", body="\nSee [[007-beta|ADR-7]].\n")
    g = Graph.build(root)
    assert g.dark_nodes() == []
    dry = asyncio.run(remediate_dark_nodes(root, dry_run=True))
    assert "008-c.md" not in dry["diffs"]


def test_ids_file_name_link_to_suffixed_id_draws_only_that_edge(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "9906-decision.md", "ADR-9906")
    _write(root, "9906-readiness.md", "ADR-9906-READINESS")
    _write(root, "0009-a.md", "ADR-9", body="\nOnly [[9906-readiness]].\n")
    g = Graph.build(root)
    assert g.adrs["ADR-9"].body_refs == {"ADR-9906-READINESS"}
    assert "ADR-9" not in g.inn["ADR-9906"]


def test_ids_display_text_cannot_add_an_edge_beside_the_named_file(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0005-five.md", "ADR-5")
    _write(root, "0007-seven.md", "ADR-7")
    _write(root, "0001-a.md", "ADR-1", body="\n[[0005-five|ADR-7]] and [[ADR-7]].\n")
    _write(root, "0002-b.md", "ADR-2", body="\n[[0005-five|ADR-7]] only.\n")
    g = Graph.build(root)
    assert g.adrs["ADR-1"].body_refs == {"ADR-5", "ADR-7"}, "ADR-7 is kept: a second link supports it"
    assert g.adrs["ADR-2"].body_refs == {"ADR-5"}


def test_ids_reference_matching_a_declared_alias_resolves(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    uid = "3f2b8c1e-9a4d-4e2b-8f1a-0c9d7e6b5a42"
    _write(root, "005-store.md", uid, extra="aliases: [ADR-5]\nrelated:\n  - ADR-6\n")
    _write(root, "006-api.md", "ADR-6", extra="related:\n  - ADR-5\n", body="\n[[005-store|ADR-5]]\n")
    rep = Graph.build(root).report()
    assert rep["defects"]["broken_dead_links"] == [] and rep["ok"] is True, rep["defects"]


def test_ids_alias_declared_by_two_documents_resolves_to_neither(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", extra="aliases: [ADR-50]\n")
    _write(root, "0002-b.md", "ADR-2", extra="aliases: [ADR-50]\n")
    _write(root, "0003-c.md", "ADR-3", extra="related:\n  - ADR-50\n")
    rep = Graph.build(root).report()
    assert {"from": "ADR-3", "to": "ADR-50"} in rep["defects"]["broken_dead_links"]


@pytest.mark.parametrize(
    "span",
    [
        "~~~yaml\nrelated: ADR-1\n~~~",
        "````\nADR-1\n````",
        "```\nunclosed fence ADR-1",
        "Para.\n\n    indented: ADR-1",
        "<!-- generated: ADR-1 -->",
        '<img alt="ADR-1" src="a.png">',
    ],
)
def test_norot_remediation_never_writes_inside_non_prose(tmp_path: Path, span: str) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", extra="related:\n  - ADR-2\n", body="\n[[0002-b|ADR-2]]\n")
    p = _write(root, "0002-b.md", "ADR-2", extra="related:\n  - ADR-1\n", body=f"\n[[0001-a|ADR-1]]\n\n{span}\n")
    before = p.read_text(encoding="utf-8")
    asyncio.run(remediate_dark_nodes(root, dry_run=False))
    assert p.read_text(encoding="utf-8") == before


def test_norot_remediation_escapes_pipe_inside_table_cells(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", extra="related:\n  - ADR-2\n", body="\n[[0002-b|ADR-2]]\n")
    body = "\n[[0001-a|ADR-1]] then ADR-1 in prose.\n\n| ref | note |\n|---|---|\n| ADR-1 | x |\n"
    p = _write(root, "0002-b.md", "ADR-2", extra="related:\n  - ADR-1\n", body=body)
    asyncio.run(remediate_dark_nodes(root, dry_run=False))
    text = p.read_text(encoding="utf-8")
    assert "| [[0001-a\\|ADR-1]] | x |" in text
    assert "then [[0001-a|ADR-1]] in prose." in text
    assert Graph.build(root).adrs["ADR-2"].body_refs == {"ADR-1"}


def test_norot_escaped_table_link_is_valid_and_remediation_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", extra="related:\n  - ADR-2\n", body="\n[[0002-b|ADR-2]]\n")
    body = "\n[[0001-a|ADR-1]]\n\n| ref | note |\n|---|---|\n| [[0001-a\\|ADR-1]] | pre-escaped |\n| ADR-1 | x |\n"
    p = _write(root, "0002-b.md", "ADR-2", extra="related:\n  - ADR-1\n", body=body)
    assert Graph.build(root).dark_nodes() == []
    first = asyncio.run(remediate_dark_nodes(root, dry_run=False))
    assert first["changes"] == ["Fixed dark nodes in ADR-2"]
    assert "| [[0001-a\\|ADR-1]] | x |" in p.read_text(encoding="utf-8")
    rep = Graph.build(root).report()
    assert rep["defects"]["dark_nodes"] == [] and rep["ok"] is True, rep["defects"]
    second = asyncio.run(remediate_dark_nodes(root, dry_run=True))
    assert second["changes"] == [] and second["diffs"] == {}


def test_sibling_id_is_never_captured_by_a_local_alias(tmp_path: Path) -> None:
    sib = tmp_path / "infra" / "docs" / "adr"
    sib.mkdir(parents=True)
    _write(sib, "005-infra-net.md", "ADR-5")
    root = tmp_path / "platform" / "docs" / "adr"
    root.mkdir(parents=True)
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../infra/docs/adr\ndisallow_singletons: false\n",
    )
    uid = "3f2b8c1e-9a4d-4e2b-8f1a-0c9d7e6b5a42"
    _write(root, "store.md", uid, extra="aliases: [ADR-5]\n")
    _write(
        root,
        "0001-a.md",
        "ADR-1",
        extra="related:\n  - ADR-5\n",
        body="\n[[../../../infra/docs/adr/005-infra-net|infrastructure ADR-5]] [n](../../../infra/docs/adr/005-infra-net.md)\n",
    )
    g = Graph.build(root)
    assert uid not in g.out["ADR-1"]
    assert uid not in g.adrs["ADR-1"].body_cross


def test_sibling_dot_slash_parent_href_is_cross_repo(tmp_path: Path) -> None:
    root = tmp_path / "adr"
    root.mkdir()
    _write(root, "0001-a.md", "ADR-1", extra="standalone: true\n", body="\n[x](./../other/0002-b.md)\n")
    adr = Graph.build(root).adrs["ADR-1"]
    assert "ADR-2" in adr.body_cross


def test_sibling_link_into_declared_root_is_not_a_dark_node(tmp_path: Path) -> None:
    sib = tmp_path / "infra" / "docs" / "adr"
    sib.mkdir(parents=True)
    _write(sib, "005-infra-net.md", "ADR-5")
    root = tmp_path / "platform" / "docs" / "adr"
    root.mkdir(parents=True)
    _write(
        root,
        "0000-policy.md",
        "ADR-0000",
        doc_type="policy",
        extra="sibling_roots:\n  - ../../../infra/docs/adr\ndisallow_singletons: false\n",
    )
    _write(root, "0001-a.md", "ADR-1", body="\n[n](../../../infra/docs/adr/005-infra-net.md)\n")
    _write(root, "0002-b.md", "ADR-2", body="\n[n](../../../infra/docs/adr/099-nothing.md)\n")
    dark = Graph.build(root).dark_nodes()
    assert [d[0] for d in dark] == ["ADR-2"], "a link to a sibling document resolves; one to nothing does not"
