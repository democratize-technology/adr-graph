"""propose_adr scaffolding, prose-mention dispositioning, and the validate exit contract."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from adr_graph import mutate
from adr_graph.__main__ import _cli
from adr_graph.graph import Graph


def _adr(path: Path, n: int, status: str = "accepted", extra: str = "", body: str = "Body.") -> None:
    pad = str(n).zfill(3)
    path.joinpath(f"{pad}-x{n}.md").write_text(
        f"---\nid: ADR-{n}\ntype: adr\ntitle: \"T{n}\"\ndescription: \"d{n}\"\nstatus: {status}\n"
        f"aliases: [ADR-{n}, ADR-{pad}]\ntimestamp: 2026-11-08\n{extra}---\n\n# {n}. T{n}\n\n{body}\n",
        encoding="utf-8",
    )


@pytest.fixture
def pair(tmp_path: Path) -> Path:
    """ADR-1 and ADR-2 linked by wikilink; no defects."""
    _adr(tmp_path, 1, extra="related:\n  - ADR-2\n", body="[[ADR-2]]")
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]]")
    return tmp_path


# -- dark nodes / prose mentions ---------------------------------------------------------

def test_related_without_mirror_is_not_a_defect(tmp_path):
    """`related` is directional; only supersedes/superseded_by must be reciprocal."""
    _adr(tmp_path, 1, body="Body.")
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]]")
    rep = Graph.build(tmp_path).report()
    assert rep["ok"] is True
    assert rep["defects"]["reciprocity_breaks"] == []
    assert rep["defects"]["dark_nodes"] == []


def test_alias_wikilink_is_not_dark(pair):
    assert Graph.build(pair).dark_nodes() == []


def test_prose_mention_of_existing_adr_is_signal_not_defect(tmp_path):
    _adr(tmp_path, 1, body="Body.")
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]] and also ADR-3.")
    _adr(tmp_path, 3, extra="related:\n  - ADR-2\n", body="[[ADR-2]]")
    rep = Graph.build(tmp_path).report()
    assert rep["ok"] is True
    assert rep["defects"]["dark_nodes"] == []
    assert [(m["adr"], m["target"]) for m in rep["signals"]["unlinked_mentions"]] == [("ADR-2", "ADR-3")]


def test_prose_mention_already_covered_by_an_edge_is_silent(tmp_path):
    _adr(tmp_path, 1, body="Body.")
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="Read-only (ADR-1).\n\n[[ADR-1]]")
    rep = Graph.build(tmp_path).report()
    assert rep["signals"]["unlinked_mentions"] == []
    assert rep["signals"]["foreign_mentions"] == []


def test_prose_mention_of_foreign_adr_is_signal_not_defect(pair):
    p = pair / "002-x2.md"
    p.write_text(p.read_text().replace("[[ADR-1]]", "[[ADR-1]] the platform ADR-9964 says so"))
    rep = Graph.build(pair).report()
    assert rep["ok"] is True
    assert rep["defects"]["dark_nodes"] == []
    assert rep["signals"]["foreign_mentions"][0]["mention"] == "ADR-9964"
    assert rep["signals"]["foreign_mentions"][0]["where"] == "not in this corpus"


def test_foreign_mention_in_declared_sibling_root_is_named(pair, tmp_path_factory):
    sib = tmp_path_factory.mktemp("sib")
    _adr(sib, 9964)
    (pair / "policy.md").write_text(f"---\ntype: policy\nsibling_roots:\n  - {sib}\n---\n")
    p = pair / "002-x2.md"
    p.write_text(p.read_text().replace("[[ADR-1]]", "[[ADR-1]] platform ADR-9964"))
    g = Graph.build(pair)
    assert g.foreign_mentions() == [("ADR-2", "ADR-9964", "declared sibling root")]


def test_wikilink_that_matches_no_name_or_alias_is_a_dark_node_with_plain_detail(tmp_path):
    _adr(tmp_path, 1, body="Body.")
    (tmp_path / "001-x1.md").write_text(
        (tmp_path / "001-x1.md").read_text().replace("aliases: [ADR-1, ADR-001]\n", "")
    )
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]]")
    rep = Graph.build(tmp_path).report()
    assert rep["ok"] is False
    node = rep["defects"]["dark_nodes"][0]
    assert set(node) == {"adr", "reference", "resolves_to", "detail"}
    assert node["resolves_to"] == "ADR-1"
    assert "Obsidian" in node["detail"]


def test_remediate_links_unlinked_mentions(tmp_path):
    import asyncio

    _adr(tmp_path, 1, body="Body.")
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]] and ADR-3.")
    _adr(tmp_path, 3, extra="related:\n  - ADR-2\n", body="[[ADR-2]]")
    asyncio.run(mutate.remediate_dark_nodes(tmp_path, dry_run=False))
    assert "[[003-x3|ADR-3]]" in (tmp_path / "002-x2.md").read_text()
    assert Graph.build(tmp_path).unlinked_mentions() == []


# -- validate exit contract ----------------------------------------------------------------

def test_validate_exit_code_matches_ok(pair, tmp_path_factory, capsys):
    assert _cli(["validate", str(pair)]) == 0
    assert '"ok": true' in capsys.readouterr().out
    bad = tmp_path_factory.mktemp("bad")
    _adr(bad, 1, body="[[ADR-99]]")
    assert _cli(["validate", str(bad)]) == 1
    assert '"ok": false' in capsys.readouterr().out


# -- propose scaffold ----------------------------------------------------------------------

def _front(path: Path) -> dict:
    text = path.read_text()
    return yaml.safe_load(text.split("---\n")[1])


def test_propose_house_shape(pair):
    title = "LT on a building: the lowest-priority target, isn't it? " + "very long " * 20
    res = mutate.propose(
        pair, title, context="First sentence here. Second sentence.", tags=["a", "b"],
        related=["ADR-1"], code_paths=["server/x.ts"], decision="Do X.",
    )
    path = Path(res["path"])
    raw = path.read_text()
    fm = _front(path)
    assert fm["id"] == "ADR-3"
    assert fm["aliases"] == ["ADR-3", "ADR-003"]
    assert fm["title"] == " ".join(title.split())
    assert fm["description"] == "First sentence here."
    assert fm["related"] == ["ADR-1"] and fm["code_paths"] == ["server/x.ts"]
    assert str(fm["timestamp"]) == fm["timestamp"].isoformat()  # a date, not a datetime
    assert "T" not in raw.split("timestamp:")[1].split("\n")[0]
    assert raw.count("title:") == 1 and "\ntitle: \"" in raw  # quoted, single line
    assert "[[ADR-1]]" in raw and "Do X." in raw
    assert len(path.name) <= 3 + 1 + 60 + 3
    assert "[Option 1]" not in raw and "[Driver 1]" not in raw


def test_propose_description_param_wins_and_is_never_cut_mid_word(pair):
    res = mutate.propose(pair, "T", context="word " * 100, description="Explicit.")
    assert _front(Path(res["path"]))["description"] == "Explicit."
    res = mutate.propose(pair, "T2", context="supercalifragilistic " * 20)
    d = _front(Path(res["path"]))["description"]
    assert len(d) <= 160 and not d.endswith("...") and d.split(" ")[-1] == "supercalifragilistic"


def test_propose_slug_caps_at_word_boundary():
    s = mutate.slugify("alpha beta gamma " * 10)
    assert len(s) <= 60 and not s.endswith("-") and s.split("-")[-1] in {"alpha", "beta", "gamma"}


def test_propose_minimal_call_still_works_and_marks_todos(pair):
    res = mutate.propose(pair, "Just a title")
    assert res["ok"] and res["todo_sections"] >= 3
    raw = Path(res["path"]).read_text()
    assert "TODO(adr-graph)" in raw and "[explanation]" not in raw


def test_propose_rejects_unknown_related(pair):
    assert mutate.propose(pair, "T", related=["ADR-77"])["ok"] is False


def test_scaffold_todo_is_signal_while_proposed_and_defect_once_accepted(pair):
    res = mutate.propose(pair, "Todo me", related=["ADR-1"])
    rep = Graph.build(pair).report()
    assert rep["defects"]["unfilled_scaffolds"] == []
    assert rep["signals"]["scaffold_todos_in_progress"][0]["adr"] == "ADR-3"
    mutate.set_status(pair, "ADR-3", "accepted")
    rep = Graph.build(pair).report()
    assert rep["ok"] is False
    assert rep["defects"]["unfilled_scaffolds"][0]["adr"] == "ADR-3"
    assert Path(res["path"]).exists()
