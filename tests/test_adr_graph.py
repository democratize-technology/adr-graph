"""Tests over a small synthetic ADR corpus written to a tmp dir.

Corpus shape:
  ADR-1  accepted, related:[ADR-2], body wikilink [[ADR-2]] + md link [ADR-3](./003-c.md)
  ADR-2  accepted, superseded_by:[ADR-3]            (reciprocal w/ 3 -> no break)
  ADR-3  accepted, supersedes:[ADR-2]
  ADR-4  accepted, supersedes:[ADR-1]               (ADR-1 lacks superseded_by -> break)
  ADR-5  proposed, isolated                          -> intentional singleton (status)
  ADR-6  accepted, isolated                          -> orphan suspect
  ADR-7  standalone:true, isolated                   -> intentional singleton (marker)
  ADR-8  accepted, body [[ADR-1]] + [[ADR-99]] + [[ADR-100]], planned:[ADR-100]
                                                      -> ADR-99 broken, ADR-100 planned signal
"""

from __future__ import annotations

import asyncio
import json
import textwrap
from pathlib import Path

import pytest

from adr_graph import mutate
from adr_graph.graph import Graph
from adr_graph.parser import canon

FILES = {
    "001-a.md": ("ADR-001", "accepted", "related:\n  - ADR-002\n",
                 "# [[001-a|ADR-001]]\n\nSee [[ADR-002]] and [ADR-003](./003-c.md).\n"),
    "002-b.md": ("ADR-002", "accepted", "superseded_by:\n  - ADR-003\n", "# ADR-002\n\nBody.\n"),
    "003-c.md": ("ADR-003", "accepted", "supersedes:\n  - ADR-002\n", "# ADR-003\n\nBody.\n"),
    "004-d.md": ("ADR-004", "accepted", "supersedes:\n  - ADR-001\n", "# ADR-004\n\nBody.\n"),
    "005-e.md": ("ADR-005", "proposed", "", "# ADR-005\n\nNascent, nothing linked yet.\n"),
    "006-f.md": ("ADR-006", "accepted", "", "# ADR-006\n\nAccepted but linked to nothing.\n"),
    "007-g.md": ("ADR-007", "accepted", "standalone: true\n", "# ADR-007\n\nDeliberately standalone.\n"),
    "008-h.md": ("ADR-008", "accepted", "planned:\n  - ADR-100\n",
                 "# ADR-008\n\nRefs [[ADR-1]], [[ADR-99]], and planned [[ADR-100]].\n"),
}


def _clean_pair(root: Path) -> None:
    """Two linked, typed decisions. Valid on its own."""
    (root / "001-one.md").write_text(
        "---\n"
        "id: ADR-1\n"
        "type: adr\n"
        "title: One\n"
        "description: The first decision.\n"
        "status: accepted\n"
        "timestamp: '2026-01-01T00:00:00Z'\n"
        "related:\n"
        "  - ADR-2\n"
        "---\n\n"
        "# One\n\n"
        "See [Two](./002-two.md).\n",
        encoding="utf-8",
    )
    (root / "002-two.md").write_text(
        "---\n"
        "id: ADR-2\n"
        "type: adr\n"
        "title: Two\n"
        "description: The second decision.\n"
        "status: accepted\n"
        "timestamp: '2026-01-01T00:00:00Z'\n"
        "related:\n"
        "  - ADR-1\n"
        "---\n\n"
        "# Two\n\n"
        "See [One](./001-one.md).\n",
        encoding="utf-8",
    )


def _plant_catalogs(root: Path) -> tuple[Path, Path]:
    top = root / "index.md"
    top.write_text("Catalog [One](./001-one.md) and [[ADR-2]].\n", encoding="utf-8")
    sub = root / "sub"
    sub.mkdir()
    nested = sub / "Index.md"
    nested.write_text("Nested [Two](../002-two.md) and [[ADR-1]].\n", encoding="utf-8")
    return top, nested


def _edges(g: Graph) -> set[tuple[str, str]]:
    return {(src, dst) for src, dests in g.out.items() for dst in dests}


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    for name, (adr_id, status, extra, body) in FILES.items():
        fm = f"---\nid: {adr_id}\ntitle: {name}\ntype: adr\ntimestamp: 2026-07-01T00:00:00Z\nstatus: {status}\n{extra}---\n\n{body}"
        (tmp_path / name).write_text(textwrap.dedent(fm), encoding="utf-8")
    return tmp_path


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_canon_normalizes_padding():
    assert canon("ADR-007") == "ADR-7"
    assert canon("infrastructure/ADR-402") == "ADR-402"
    assert canon("nope") is None


def test_parses_both_link_channels(corpus):
    g = Graph.build(corpus)
    # ADR-1 reaches ADR-3 only via a markdown link (not a wikilink)
    assert "ADR-3" in g.out["ADR-1"]
    assert "ADR-2" in g.out["ADR-1"]


def test_singleton_classification_defaults_to_defects(corpus):
    """By default, singletons are not treated as deliberate: all isolated nodes are defects."""
    intentional, suspect = Graph.build(corpus).singletons()
    assert intentional == []
    assert set(suspect) == {"ADR-5", "ADR-6", "ADR-7"}


def test_singleton_classification_policy_opt_in(corpus):
    """Corpus policy node with disallow_singletons: false restores intentional singleton frontiers."""
    (corpus / "policy.md").write_text(
        "---\ntype: policy\ntitle: Policy\nstandalone: true\ndisallow_singletons: false\n---\n\n# Policy\n",
        encoding="utf-8",
    )
    intentional, suspect = Graph.build(corpus).singletons()
    assert set(intentional) == {"ADR-5", "ADR-7"}
    assert suspect == ["ADR-6"]
    (corpus / "policy.md").unlink()


def test_dead_link_disposition(corpus):
    planned, broken = Graph.build(corpus).dead_links()
    assert ("ADR-8", "ADR-100") in planned
    assert ("ADR-8", "ADR-99") in broken
    assert ("ADR-8", "ADR-100") not in broken


def test_reciprocity_breaks(corpus):
    breaks = Graph.build(corpus).reciprocity_breaks()
    pairs = {(a, b) for a, b, _ in breaks}
    assert ("ADR-4", "ADR-1") in pairs          # 1 lacks superseded_by
    assert ("ADR-3", "ADR-2") not in pairs       # reciprocal, fine


def test_drift_detects_body_only_link(corpus):
    drift = {a: (f, b) for a, f, b in Graph.build(corpus).drift()}
    assert "ADR-3" in drift["ADR-1"][1]          # ADR-3 in body, not in YAML related


def test_validate_fails_only_on_rot(corpus):
    rep = Graph.build(corpus).report()
    assert rep["ok"] is False                     # broken link + reciprocity + orphan suspects exist
    assert rep["meta"]["adrs"] == 8
    assert len(rep["signals"]["intentional_singletons"]) == 0   # by default singletons are not intentional
    assert len(rep["defects"]["orphan_suspects"]) == 3          # ADR-5, ADR-6, ADR-7 all defects
    assert rep["meta"]["policy_source"] == "defaults"           # no policy node in this corpus


def test_validate_singletons_fail_when_disallowed(tmp_path: Path):
    """A corpus with only an isolated proposed ADR fails validation by default, but passes if policy allows singletons."""
    (tmp_path / "001-proposed.md").write_text(
        "---\nid: ADR-001\ntitle: One\ntype: adr\ntimestamp: 2026-09-06\nstatus: proposed\n---\n\n# ADR-001\n",
        encoding="utf-8",
    )
    rep_default = Graph.build(tmp_path).report()
    assert rep_default["ok"] is False
    assert rep_default["defects"]["orphan_suspects"] == ["ADR-1"]

    # Now add policy node opting in to allowing singletons
    (tmp_path / "policy.md").write_text(
        "---\ntype: policy\ntitle: Policy\nstandalone: true\ndisallow_singletons: false\n---\n\n# Policy\n",
        encoding="utf-8",
    )
    rep_opt_in = Graph.build(tmp_path).report()
    assert rep_opt_in["ok"] is True
    assert rep_opt_in["defects"]["orphan_suspects"] == []
    assert set(rep_opt_in["signals"]["intentional_singletons"]) == {"ADR-1"}


# --- subject_scope disposition ------------------------------------------------

SCOPE_FILES = {
    "010-commit-scoped.md": ("ADR-010", "", ""),
    "011-per-machine-discharged.md": ("ADR-011", "per-machine", "heartbeat: adr-verify-map-load"),
    "012-per-machine-undischarged.md": ("ADR-012", "per-machine", ""),
    "013-named-unverifiable.md": ("ADR-013", "per-machine", "named-unverifiable"),
    "014-deployment-undischarged.md": ("ADR-014", "deployment", "wishful-thinking"),
}


@pytest.fixture
def scope_corpus(tmp_path: Path) -> Path:
    for name, (adr_id, scope, discharge) in SCOPE_FILES.items():
        extra = ""
        if scope:
            extra += f"subject_scope: {scope}\n"
        if discharge:
            extra += f"discharged_by: '{discharge}'\n"
        fm = (
            f"---\nid: {adr_id}\ntitle: {name}\ntype: adr\n"
            f"timestamp: 2026-09-06T00:00:00Z\nstatus: accepted\nstandalone: true\n{extra}---\n\n# {adr_id}\n\nBody.\n"
        )
        (tmp_path / name).write_text(fm, encoding="utf-8")
    return tmp_path


def test_subject_scope_disposition(scope_corpus):
    discharged, undischarged = Graph.build(scope_corpus).subject_scopes()
    assert {r["adr"] for r in discharged} == {"ADR-11", "ADR-13"}
    assert {r["adr"] for r in undischarged} == {"ADR-12", "ADR-14"}
    # An undeclared scope defaults to `commit` and is neither signal nor defect.
    assert "ADR-10" not in {r["adr"] for r in discharged + undischarged}


def test_undischarged_scope_is_rot(scope_corpus):
    rep = Graph.build(scope_corpus).report()
    assert rep["ok"] is False
    assert len(rep["defects"]["undischarged_scopes"]) == 2
    assert len(rep["signals"]["discharged_scopes"]) == 2


def test_governing_adrs_provenance_distinguishes_absence_from_no_index(tmp_path: Path):
    """An empty match and an absent index are different facts. A lookup that cannot
    tell them apart is how a tool ends up confidently asserting that a file is
    ungoverned when it simply has no index to answer from."""
    (tmp_path / "001-no-paths.md").write_text(
        "---\nid: ADR-001\ntitle: a\ntype: adr\ntimestamp: 2026-09-06\nstatus: accepted\nstandalone: true\n---\n\n# ADR-001\n",
        encoding="utf-8",
    )
    g = Graph.build(tmp_path)
    res = g.governing_adrs_with_provenance("src/anything.ts")
    assert res["provenance"] == "no_code_paths_declared"
    assert res["result"] is None
    assert res["index_size"] == 0

    (tmp_path / "002-with-paths.md").write_text(
        "---\nid: ADR-002\ntitle: b\ntype: adr\ntimestamp: 2026-09-06\nstatus: accepted\nstandalone: true\n"
        "code_paths:\n  - 'src/auth/*'\n---\n\n# ADR-002\n",
        encoding="utf-8",
    )
    g = Graph.build(tmp_path)

    hit = g.governing_adrs_with_provenance("src/auth/token.ts")
    assert hit["provenance"] == "matched"
    assert [a.id for a in hit["result"]] == ["ADR-2"]
    assert hit["matched_via"]["ADR-2"] == "src/auth/*"

    miss = g.governing_adrs_with_provenance("web/unrelated.ts")
    assert miss["provenance"] == "no_explicit_match"
    assert miss["result"] is None
    assert miss["index_size"] == 1


def test_fnmatch_star_crosses_slash_is_reported(tmp_path: Path):
    """`src/*` governs the whole subtree because fnmatch's `*` crosses `/`. That is
    not changed here — it is DISCLOSED, so an over-broad glob is visible at the call
    site rather than silently widening a decision's reach."""
    (tmp_path / "003-broad.md").write_text(
        "---\nid: ADR-003\ntitle: c\ntype: adr\ntimestamp: 2026-09-06\nstatus: accepted\nstandalone: true\n"
        "code_paths:\n  - 'src/*'\n---\n\n# ADR-003\n",
        encoding="utf-8",
    )
    res = Graph.build(tmp_path).governing_adrs_with_provenance("src/deep/nested/leaf.ts")
    assert res["provenance"] == "matched"
    assert res["matched_via"]["ADR-3"] == "src/*"   # the caller can see WHY it matched


def test_sibling_root_refs_are_signal_not_defect(tmp_path: Path):
    """A corpus is per-repo. A reference resolving in a declared sibling root is a
    coverage edge, not a dangling link. Without this, one-root validation calls
    every cross-root reference broken — a validator that cannot say 'outside my
    root' says 'missing' instead."""
    root = tmp_path / "platform" / "docs" / "adr"
    sibling = tmp_path / "infra" / "docs" / "adr"
    root.mkdir(parents=True)
    sibling.mkdir(parents=True)
    (sibling / "1360-alarm-hygiene.md").write_text(
        "---\nid: ADR-1360\ntitle: alarm\ntype: adr\ntimestamp: 2026-09-06\nstatus: accepted\n---\n\n# ADR-1360\n",
        encoding="utf-8",
    )
    (root / "0000-policy.md").write_text(
        "---\ntype: policy\ntitle: Policy\ntimestamp: 2026-09-06\nstandalone: true\n"
        "sibling_roots:\n  - ../../../infra/docs/adr\n---\n\n# Policy\n",
        encoding="utf-8",
    )
    (root / "001-cites-sibling.md").write_text(
        "---\nid: ADR-001\ntitle: a\ntype: adr\ntimestamp: 2026-09-06\nstatus: accepted\nstandalone: true\n---\n\n"
        "# ADR-001\n\nAlarm posture per [[ADR-1360]]. Also cites [[ADR-7777]] which exists nowhere.\n",
        encoding="utf-8",
    )
    g = Graph.build(root)
    assert "ADR-1360" in g.sibling_ids
    _planned, broken = g.dead_links()
    assert ("ADR-1", "ADR-1360") not in broken          # resolves in the sibling root
    assert ("ADR-1", "ADR-7777") in broken              # resolves nowhere — still rot
    assert ("ADR-1", "ADR-1360") in g.cross_root_refs()

    rep = g.report()
    assert {"from": "ADR-1", "to": "ADR-1360"} in rep["signals"]["cross_root_refs"]
    assert {"from": "ADR-1", "to": "ADR-1360"} not in rep["defects"]["broken_dead_links"]


def test_policy_node_overrides_defaults(tmp_path: Path):
    (tmp_path / "0000-policy.md").write_text(
        "---\ntype: policy\ntitle: Policy\ntimestamp: 2026-09-06\nstandalone: true\n"
        "seed_statuses:\n  - incubating\nseed_tags:\n  - sketch\n"
        "scopes_requiring_discharge:\n  - per-machine\n---\n\n# Policy\n",
        encoding="utf-8",
    )
    (tmp_path / "001-incubating.md").write_text(
        "---\nid: ADR-001\ntitle: a\ntype: adr\ntimestamp: 2026-09-06\nstatus: incubating\n---\n\n# ADR-001\n",
        encoding="utf-8",
    )
    (tmp_path / "002-proposed.md").write_text(
        "---\nid: ADR-002\ntitle: b\ntype: adr\ntimestamp: 2026-09-06\nstatus: proposed\n---\n\n# ADR-002\n",
        encoding="utf-8",
    )
    g = Graph.build(tmp_path)
    assert g.policy.source == "0000-policy.md"
    assert g.policy.is_declared is True
    intentional, suspect = g.singletons()
    # The node's seed_statuses REPLACE the defaults: incubating is a frontier, proposed is not.
    assert "ADR-1" in intentional
    assert "ADR-2" in suspect
    # A declared policy that omits discharge_forms keeps the documented default.
    assert "heartbeat" in g.policy.discharge_forms


def test_neighbors(corpus):
    n = Graph.build(corpus).neighbors("ADR-1", depth=1)
    assert set(n["outbound"]) == {"ADR-2", "ADR-3"}
    assert "ADR-4" in n["inbound"]


def test_reconcile_proposes_body_only_links(corpus):
    res = mutate.reconcile_related(corpus, adr_id="ADR-1", apply=False)
    adds = res["proposals"][0]["add_to_related"]
    assert "ADR-3" in adds and "ADR-2" not in adds  # ADR-2 already in related


def test_supersede_writes_both_sides(corpus):
    mutate.supersede(corpus, superseding="ADR-1", superseded="ADR-6")
    g = Graph.build(corpus)
    assert "ADR-6" in g.out["ADR-1"]
    assert not any((a, b) == ("ADR-1", "ADR-6") for a, b, _ in g.reciprocity_breaks())


def test_list_adrs_filtering(corpus):
    g = Graph.build(corpus)
    proposed = g.list_adrs(status="proposed")
    assert [a.id for a in proposed] == ["ADR-5"]
    accepted = g.list_adrs(status="accepted")
    assert len(accepted) == 7


def test_search_adrs(corpus):
    g = Graph.build(corpus)
    results = g.search_adrs("005-e")
    assert [a.id for a in results] == ["ADR-5"]


def test_find_path(corpus):
    g = Graph.build(corpus)
    p = g.find_path("ADR-4", "ADR-3")
    assert p["path"] == ["ADR-4", "ADR-1", "ADR-3"]
    p2 = g.find_path("ADR-5", "ADR-3")
    assert p2["path"] is None


def test_set_status(corpus):
    res = mutate.set_status(corpus, "ADR-6", "deprecated")
    assert res["ok"] is True
    g = Graph.build(corpus)
    assert g.adrs["ADR-6"].status == "deprecated"


def test_cascade_rename(corpus):
    (corpus / "004-d.md").write_text(
        "---\nid: ADR-004\ntitle: 004-d.md\nstatus: accepted\nsupersedes:\n  - ../other-repo/001-a.md\n---\n\nBody.\n",
        encoding="utf-8"
    )
    res = mutate.rename(corpus, "ADR-1", "ADR-10", dry_run=False)
    assert res["ok"] is True
    assert not (corpus / "001-a.md").exists()
    assert (corpus / "010-a.md").exists()
    g = Graph.build(corpus)
    assert "ADR-10" in g.adrs
    assert "ADR-1" not in g.adrs
    adr10_path = g.adrs["ADR-10"].path
    content10 = adr10_path.read_text(encoding="utf-8")
    assert "# [[010-a|ADR-010]]" in content10
    adr4_path = g.adrs["ADR-4"].path
    content4 = adr4_path.read_text(encoding="utf-8")
    assert "../other-repo/010-a.md" in content4


def test_rename_uuid_ids_with_digit_bearing_segments(tmp_path):
    """UUID renames must not misread UUID segments as integer ids.

    The new id's second segment ("3205") is all digits, and the old id's
    filename matches the integer-file-number pattern; neither may be read
    as an 'ADR-<int>' renumbering.
    """
    old_id = "12345678-1234-5678-1234-567812345678"
    new_id = "e491aa8e-3205-5575-b2cb-2cb00916b8c8"
    (tmp_path / f"{old_id}.md").write_text(
        f"---\nid: {old_id}\ntype: adr\ntitle: \"T\"\nstatus: accepted\n---\n\nBody.\n",
        encoding="utf-8",
    )
    res = mutate.rename(tmp_path, old_id, new_id, dry_run=False)
    assert res["ok"] is True
    assert not (tmp_path / f"{old_id}.md").exists()
    assert (tmp_path / f"{new_id}.md").exists()
    g = Graph.build(tmp_path)
    assert new_id in g.adrs
    assert old_id not in g.adrs
    assert f"id: {new_id}" in g.adrs[new_id].path.read_text(encoding="utf-8")


def test_list_adrs_pagination(corpus):
    g = Graph.build(corpus)
    accepted = g.list_adrs(status="accepted", limit=3, offset=1)
    assert len(accepted) == 3
    # First sorted is ADR-1, second is ADR-2, etc. With offset=1, limit=3: we expect ADR-2, ADR-3, ADR-4
    assert [a.id for a in accepted] == ["ADR-2", "ADR-3", "ADR-4"]


def test_propose_adr(corpus):
    res = mutate.propose(corpus, title="Use SQLite for configuration", tags=["db", "config"])
    assert res["ok"] is True
    assert res["adr_id"] == "ADR-9"
    assert (corpus / "009-use-sqlite-for-configuration.md").exists()
    
    g = Graph.build(corpus)
    assert "ADR-9" in g.adrs
    assert g.adrs["ADR-9"].title == "Use SQLite for configuration"
    assert g.adrs["ADR-9"].tags == ["db", "config"]


def test_blast_radius(corpus):
    g = Graph.build(corpus)
    # ADR-4 supersedes ADR-1
    # ADR-1 relates to ADR-2
    # So B referencing A -> A is dependencies, B is dependents.
    # ADR-1 is referenced by ADR-4 (supersedes: ADR-1) and ADR-8 (body refs [[ADR-1]])
    # ADR-2 is referenced by ADR-1 (related: ADR-2) and ADR-3 (supersedes: ADR-2)
    # Let's test blast radius of ADR-2: should include ADR-1 and ADR-3, and since ADR-1 is in it, it also includes ADR-4 and ADR-8!
    br = g.blast_radius("ADR-2")
    # All nodes that transitive-depend on ADR-2:
    assert "ADR-1" in br["blast_radius"]
    assert "ADR-3" in br["blast_radius"]
    assert "ADR-4" in br["blast_radius"]
    assert "ADR-8" in br["blast_radius"]


def test_graph_caching(corpus):
    import asyncio

    from adr_graph.server import _graph
    g1 = asyncio.run(_graph(None, str(corpus)))
    g2 = asyncio.run(_graph(None, str(corpus)))
    assert g1 is g2  # Should return cached instance

    # Modify a file to invalidate cache
    import time
    time.sleep(0.1)  # ensure mtime updates
    (corpus / "006-f.md").write_text("# ADR-006\n\nModified.\n", encoding="utf-8")
    
    g3 = asyncio.run(_graph(None, str(corpus)))
    assert g1 is not g3  # Cache should have invalidated and rebuilt


def test_graph_cache_sees_deleted_catalog(tmp_path: Path):
    """An older catalog deletion misses the cache even when max mtime does not move."""
    import os

    from adr_graph.server import _graph

    _clean_pair(tmp_path)
    top, nested = _plant_catalogs(tmp_path)
    older = (tmp_path / "001-one.md").stat().st_mtime - 100
    os.utime(top, (older, older))
    os.utime(nested, (older, older))

    def max_mtime_ns() -> int:
        return max(p.stat().st_mtime_ns for p in tmp_path.rglob("*.md"))

    before_max = max_mtime_ns()
    g_before = asyncio.run(_graph(None, str(tmp_path)))
    before = g_before.report()
    assert before["ok"] is False
    assert {row["path"] for row in before["defects"]["catalog_index"]} == {"index.md", "sub/Index.md"}

    result = asyncio.run(mutate.migrate_okf(tmp_path, dry_run=False))
    assert result["ok"] is True
    assert not top.exists() and not nested.exists()
    assert max_mtime_ns() == before_max

    g_after = asyncio.run(_graph(None, str(tmp_path)))
    assert g_after is not g_before
    after = g_after.report()
    assert after["ok"] is True
    assert after["defects"]["catalog_index"] == []
    fresh = Graph.build(tmp_path).report()
    assert fresh["ok"] is True
    assert fresh["defects"]["catalog_index"] == []


def test_cli_missing_args():
    from adr_graph.__main__ import _cli
    assert _cli(["neighbors"]) == 2
    assert _cli(["read"]) == 2
    assert _cli(["search"]) == 2
    assert _cli(["path", "ADR-1"]) == 2
    assert _cli(["set-status", "ADR-1"]) == 2
    assert _cli(["rename", "ADR-1"]) == 2
    assert _cli(["blast-radius"]) == 2
    assert _cli(["propose"]) == 2


def test_hover_context(corpus):
    # Add code_paths to an ADR
    (corpus / "011-lsp.md").write_text(
        "---\nid: ADR-11\ntitle: Use LSP\nstatus: accepted\ncode_paths:\n  - src/api/**/*.py\n  - src/middleware.py\n---\n\nBody.\n",
        encoding="utf-8"
    )
    
    import asyncio

    from adr_graph.server import hover_context
    
    # Test file that matches
    ctx = asyncio.run(hover_context(None, "src/api/auth/login.py", root=str(corpus)))
    assert "**[ADR-11] Use LSP**" in ctx
    assert "Status: `accepted`" in ctx
    
    # A match discloses WHICH pattern matched, so an over-broad glob is visible.
    assert "matched via" in ctx

    # A miss against a PARTIAL index says "not indexed", never "unconstrained".
    # The old assertion here expected "No architectural decisions explicitly govern
    # this path." — a confident claim of absence the tool had no standing to make.
    ctx_miss = asyncio.run(hover_context(None, "src/frontend/app.ts", root=str(corpus)))
    assert "No explicit match" in ctx_miss
    assert "not indexed" in ctx_miss
    assert "explicitly govern" not in ctx_miss


# ---------------------------------------------------------------------------
#  OKF v0.1 Standardization Tests
# ---------------------------------------------------------------------------


@pytest.fixture
def okf_corpus(tmp_path: Path) -> Path:
    """Corpus designed to exercise OKF-specific features."""
    # ADR with all OKF fields present
    (tmp_path / "001-full.md").write_text(textwrap.dedent("""\
        ---
        id: ADR-1
        type: adr
        title: Use PostgreSQL
        description: We chose PostgreSQL as our primary relational database.
        resource: https://postgresql.org
        status: accepted
        tags: [database, infrastructure]
        timestamp: 2026-06-01T00:00:00Z
        ---

        # 1. Use PostgreSQL

        PostgreSQL offers mature JSONB support and strong community backing.
    """), encoding="utf-8")

    # ADR missing description, resource — migration target
    (tmp_path / "002-partial.md").write_text(textwrap.dedent("""\
        ---
        id: ADR-2
        type: adr
        title: Use Redis for caching
        status: proposed
        timestamp: 2026-06-15T00:00:00Z
        related:
          - ADR-1
        ---

        # 2. Use Redis for caching

        Redis provides sub-millisecond latency for hot-path queries.

        ## Decision Drivers
        * Performance requirements
    """), encoding="utf-8")

    # ADR with legacy 'date' field instead of 'timestamp'
    (tmp_path / "003-legacy.md").write_text(textwrap.dedent("""\
        ---
        id: ADR-3
        title: Adopt microservices
        status: accepted
        date: 2025-12-01
        ---

        # 3. Adopt microservices

        Breaking the monolith into domain-bounded services improves scalability.
    """), encoding="utf-8")

    # ADR with non-standard type (should be tolerated per OKF §4.1)
    (tmp_path / "004-playbook.md").write_text(textwrap.dedent("""\
        ---
        id: ADR-4
        type: playbook
        title: Incident Response Runbook
        description: Steps for handling production incidents.
        status: accepted
        timestamp: 2026-05-01T00:00:00Z
        ---

        # Incident Response

        Follow these steps when paged for a production incident.
    """), encoding="utf-8")

    # ADR missing everything (no type, no id, no title in frontmatter)
    (tmp_path / "005-bare.md").write_text(textwrap.dedent("""\
        ---
        status: draft
        ---

        # 5. Bare minimum ADR

        This ADR has almost no frontmatter metadata at all.
    """), encoding="utf-8")

    return tmp_path


def test_okf_relaxed_type_validation(okf_corpus):
    """OKF §4.1: type values are freeform. Only MISSING type is a violation."""
    g = Graph.build(okf_corpus)
    violations = g.okf_violations()
    violation_ids = {v[0] for v in violations}
    # ADR-3 (no type) and ADR-5 (no type) should be violations
    assert "ADR-3" in violation_ids
    assert "ADR-5" in violation_ids
    # ADR-4 has type: playbook — NOT a violation per OKF §4.1
    assert "ADR-4" not in violation_ids
    # ADR-1 and ADR-2 have type: adr — fine
    assert "ADR-1" not in violation_ids
    assert "ADR-2" not in violation_ids


def test_okf_description_and_resource_parsing(okf_corpus):
    """New OKF fields are parsed from frontmatter."""
    g = Graph.build(okf_corpus)
    adr1 = g.adrs["ADR-1"]
    assert adr1.description == "We chose PostgreSQL as our primary relational database."
    assert adr1.resource == "https://postgresql.org"
    # ADR-2 has no description or resource
    adr2 = g.adrs["ADR-2"]
    assert adr2.description == ""
    assert adr2.resource == ""


def test_okf_conformance_report(okf_corpus):
    """okf_conformance() returns violations, warnings, and coverage."""
    g = Graph.build(okf_corpus)
    report = g.okf_conformance()
    assert report["okf_version"] == "0.1"
    # ADR-3 and ADR-5 lack type → not conformant
    assert report["conformant"] is False
    assert len(report["violations"]) == 2
    # Warnings for missing description
    warning_adrs = {w["adr"] for w in report["warnings"]}
    assert "ADR-2" in warning_adrs  # no description
    assert "ADR-3" in warning_adrs  # no description
    assert "ADR-5" in warning_adrs  # no description
    # Coverage metrics
    assert report["coverage"]["type"] == "3/5"
    assert report["coverage"]["description"].startswith("2/")


def test_okf_validate_includes_violations(okf_corpus):
    """validate report includes OKF violations as defects."""
    report = Graph.build(okf_corpus).report()
    assert report["ok"] is False
    assert len(report["defects"]["okf_violations"]) == 2


def test_migrate_okf_dry_run(okf_corpus):
    """migrate_okf dry_run=True reports changes without writing."""
    result = asyncio.run(mutate.migrate_okf(okf_corpus, dry_run=True))
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["files_changed"] >= 2  # at least ADR-3 and ADR-5 need changes
    assert "index_md" not in result
    # Verify files were NOT modified
    text = (okf_corpus / "003-legacy.md").read_text()
    assert "date:" in text  # original 'date' field still there
    assert "index.md" not in [f.name for f in okf_corpus.iterdir()]


def test_migrate_okf_apply(okf_corpus):
    """migrate_okf dry_run=False actually writes changes."""
    result = asyncio.run(mutate.migrate_okf(okf_corpus, dry_run=False))
    assert result["ok"] is True
    assert result["dry_run"] is False
    assert result["files_changed"] >= 2

    # ADR-3: date should be converted to timestamp
    text = (okf_corpus / "003-legacy.md").read_text()
    assert "date:" not in text
    assert "timestamp:" in text

    # ADR-3: type should be added
    assert "type:" in text

    # ADR-5: should now have id, title, type
    text5 = (okf_corpus / "005-bare.md").read_text()
    assert "type:" in text5
    assert "id:" in text5

    # The corpus is the ADR files. Migration must not invent a catalog index.
    assert "index.md" not in [f.name for f in okf_corpus.iterdir()]
    assert "index_md" not in result

    # Conformance should improve
    assert result["conformance"]["okf_version"] == "0.1"


def test_migrate_okf_description_synthesis(okf_corpus):
    """Migration synthesizes description from body text when missing."""
    asyncio.run(mutate.migrate_okf(okf_corpus, dry_run=False))
    # ADR-2 had no description but has body text
    g = Graph.build(okf_corpus)
    adr2 = g.adrs["ADR-2"]
    assert adr2.description != ""
    assert "Redis" in adr2.description or "sub-millisecond" in adr2.description


def test_catalog_index_is_rot_and_migration_deletes_it(okf_corpus):
    """index.md is not a node. It fails validate, and migration removes it."""
    planted = okf_corpus / "index.md"
    planted.write_text("---\nokf_version: '0.1'\n---\n# Architecture Decision Records\n", encoding="utf-8")
    nested_dir = okf_corpus / "nested"
    nested_dir.mkdir()
    nested = nested_dir / "Index.md"
    nested.write_text("catalog\n", encoding="utf-8")

    before = Graph.build(okf_corpus).report()
    assert before["ok"] is False
    assert {row["path"] for row in before["defects"]["catalog_index"]} == {"index.md", "nested/Index.md"}
    assert all(adr.path.name.lower() != "index.md" for adr in Graph.build(okf_corpus).adrs.values())

    dry = asyncio.run(mutate.migrate_okf(okf_corpus, dry_run=True))
    assert planted.is_file() and nested.is_file()
    flagged = {c["file"]: c["changes"] for c in dry["changes"] if "index" in c["file"].lower()}
    assert flagged == {
        "index.md": ["pending removal"],
        "nested/Index.md": ["pending removal"],
    }
    assert dry["ok"] is False

    applied = asyncio.run(mutate.migrate_okf(okf_corpus, dry_run=False))
    assert applied["ok"] is True
    assert not planted.exists() and not nested.exists()
    assert Graph.build(okf_corpus).report()["defects"]["catalog_index"] == []


def test_clean_corpus_catalog_index_is_the_only_defect(tmp_path: Path):
    """A valid corpus fails validate only while catalog index files exist."""
    _clean_pair(tmp_path)
    clean = Graph.build(tmp_path)
    clean_report = clean.report()
    assert clean_report["ok"] is True
    assert clean_report["defects"]["catalog_index"] == []
    edges = _edges(clean)

    top, nested = _plant_catalogs(tmp_path)
    top_bytes, nested_bytes = top.read_bytes(), nested.read_bytes()
    g = Graph.build(tmp_path)
    report = g.report()
    assert report["ok"] is False
    assert {row["path"] for row in report["defects"]["catalog_index"]} == {"index.md", "sub/Index.md"}
    for kind, rows in report["defects"].items():
        if kind != "catalog_index":
            assert rows == [], kind
    assert set(g.adrs) == {"ADR-1", "ADR-2"}
    assert _edges(g) == edges

    from adr_graph.formatters import format_validate

    rendered = format_validate(report)
    text = rendered.content[0].text
    assert "`index.md`" in text and "`sub/Index.md`" in text
    assert rendered.structured_content is not None

    dry = asyncio.run(mutate.migrate_okf(tmp_path, dry_run=True))
    assert dry["ok"] is False and dry["dry_run"] is True
    assert "index_md" not in dry
    assert top.read_bytes() == top_bytes and nested.read_bytes() == nested_bytes
    pending = {c["file"]: c["changes"] for c in dry["changes"]}
    assert pending["index.md"] == ["pending removal"]
    assert pending["sub/Index.md"] == ["pending removal"]
    assert all("removed" not in " ".join(c["changes"]) for c in dry["changes"])

    applied = asyncio.run(mutate.migrate_okf(tmp_path, dry_run=False))
    assert applied["ok"] is True
    assert "index_md" not in applied
    assert not top.exists() and not nested.exists()
    assert not any(p.name.lower() == "index.md" for p in tmp_path.rglob("*"))
    after = Graph.build(tmp_path).report()
    assert after["defects"]["catalog_index"] == []
    assert after["ok"] is True
    assert "index.md" not in format_validate(after).content[0].text


def test_migrate_apply_unsuccessful_when_delete_raises(tmp_path: Path, monkeypatch):
    _clean_pair(tmp_path)
    top, nested = _plant_catalogs(tmp_path)
    real_unlink = Path.unlink

    def refuse_catalog(self, *args, **kwargs):
        if self.name.lower() == "index.md":
            raise OSError("denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_catalog)
    result = asyncio.run(mutate.migrate_okf(tmp_path, dry_run=False))
    assert result["ok"] is False
    assert top.is_file() and nested.is_file()
    assert {err["file"] for err in result["removal_errors"]} == {"index.md", "sub/Index.md"}


def test_cli_catalog_index_exits_and_usage(tmp_path: Path, capsys):
    from adr_graph.__main__ import _cli, main

    assert main(["-h"]) == 0
    usage = capsys.readouterr().out
    assert "--apply" in usage
    assert "does not delete" in usage

    _clean_pair(tmp_path)
    _plant_catalogs(tmp_path)
    assert _cli(["validate", str(tmp_path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert {row["path"] for row in report["defects"]["catalog_index"]} == {"index.md", "sub/Index.md"}

    assert _cli(["migrate-okf", str(tmp_path)]) == 1
    dry = json.loads(capsys.readouterr().out)
    assert dry["ok"] is False
    assert "pending removal" in json.dumps(dry)
    assert (tmp_path / "index.md").is_file() and (tmp_path / "sub" / "Index.md").is_file()

    assert _cli(["migrate-okf", "--apply", str(tmp_path)]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["ok"] is True
    assert not (tmp_path / "index.md").exists()
    assert not (tmp_path / "sub" / "Index.md").exists()
    assert _cli(["validate", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_migrate_okf_field_ordering(okf_corpus):
    """OKF migration writes frontmatter with spec-recommended field order."""
    asyncio.run(mutate.migrate_okf(okf_corpus, dry_run=False))
    text = (okf_corpus / "003-legacy.md").read_text()
    # Extract frontmatter
    import yaml
    lines = text.split("---")
    meta = yaml.safe_load(lines[1])
    keys = list(meta.keys())
    # OKF field order: id, type, title, description, resource, status, tags, timestamp
    # 'id' should come before 'status', 'type' should come before 'timestamp'
    if "id" in keys and "status" in keys:
        assert keys.index("id") < keys.index("status")
    if "type" in keys and "timestamp" in keys:
        assert keys.index("type") < keys.index("timestamp")


def test_okf_export_format(okf_corpus):
    """export(fmt='okf') returns OKF bundle metadata summary."""
    from adr_graph.exports import render
    g = Graph.build(okf_corpus)
    bundle = render(g, "okf")
    assert bundle["okf_version"] == "0.1"
    assert bundle["bundle"]["concepts"] == 5
    assert len(bundle["concepts"]) == 5
    # Each concept should have the full OKF shape
    concept = bundle["concepts"][0]
    assert "concept_id" in concept
    assert "type" in concept
    assert "title" in concept
    assert "description" in concept
    assert "resource" in concept
    assert "links" in concept


def test_mermaid_export_includes_titles(okf_corpus):
    """Mermaid export now includes titles in node labels."""
    from adr_graph.exports import render
    g = Graph.build(okf_corpus)
    mermaid = render(g, "mermaid")
    assert "Use PostgreSQL" in mermaid


def test_okf_conformance_cli(okf_corpus):
    """okf-conformance CLI command runs without error."""
    from adr_graph.__main__ import _cli
    # Should return 0 (always succeeds, it's a report)
    assert _cli(["okf-conformance", str(okf_corpus)]) == 0

@pytest.mark.anyio
async def test_mcp_resources_list(corpus, monkeypatch):
    """Test that the ADRProvider lists resources correctly via the FastMCP client."""
    monkeypatch.setenv("ADR_GRAPH_ROOT", str(corpus))
    
    from fastmcp import Client

    from adr_graph.server import mcp
    
    async with Client(mcp) as client:
        resources = await client.list_resources()
        assert len(resources) > 0
        
        # Verify names and URIs
        uris = {str(r.uri) for r in resources}
        assert "adr://ADR-1" in uris
