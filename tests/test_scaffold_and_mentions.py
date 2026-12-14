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
        f'---\nid: ADR-{n}\ntype: adr\ntitle: "T{n}"\ndescription: "d{n}"\nstatus: {status}\n'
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


def test_foreign_mention_in_declared_sibling_root_is_named(tmp_path):
    """The sibling must sit inside the workspace ceiling (ADR-3460 3460-SIBLING bounds)."""
    root = tmp_path / "platform" / "docs" / "adr"
    sib = tmp_path / "infra" / "docs" / "adr"
    root.mkdir(parents=True)
    sib.mkdir(parents=True)
    _adr(sib, 9964)
    (root / "policy.md").write_text("---\ntype: policy\nsibling_roots:\n  - ../../../infra/docs/adr\n---\n")
    _adr(root, 1, extra="related:\n  - ADR-2\n", body="[[ADR-2]]")
    _adr(root, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]] platform ADR-9964")
    g = Graph.build(root)
    assert g.foreign_mentions() == [("ADR-2", "ADR-9964", "declared sibling root")]


def test_wikilink_that_matches_no_name_or_alias_is_a_dark_node_with_plain_detail(tmp_path):
    _adr(tmp_path, 1, body="Body.")
    (tmp_path / "001-x1.md").write_text((tmp_path / "001-x1.md").read_text().replace("aliases: [ADR-1, ADR-001]\n", ""))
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
        pair,
        title,
        context="First sentence here. Second sentence.",
        tags=["a", "b"],
        related=["ADR-1"],
        code_paths=["server/x.ts"],
        decision="Do X.",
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
    assert raw.count("title:") == 1 and '\ntitle: "' in raw  # quoted, single line
    assert "[[001-x1|ADR-1]]" in raw and "Do X." in raw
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


# -- UUID-keyed corpora ------------------------------------------------------------------

_NS = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
_EXISTING = "e491aa8e-3205-4c1e-9b2a-0f1d2c3b4a59"


def _uuid_corpus(root: Path, namespace: str | None = _NS, seed: bool = True) -> Path:
    """Policy node at 0000-policy.md (parses as integer node ADR-0) plus one UUID-keyed ADR."""
    ns_line = f"id_namespace: {namespace}\n" if namespace is not None else ""
    root.joinpath("0000-policy.md").write_text(
        f"---\ntype: policy\ntitle: Policy\ntimestamp: 2026-11-08\nstandalone: true\n{ns_line}---\n\n# Policy\n",
        encoding="utf-8",
    )
    if seed:
        root.joinpath(f"{_EXISTING}.md").write_text(
            f"---\nid: {_EXISTING}\ntype: adr\ntitle: Seed\nstatus: accepted\ntimestamp: 2026-11-08\n---\n\n# Seed\n",
            encoding="utf-8",
        )
    return root


def test_propose_uuid_corpus_mints_uuid5_even_with_numbered_policy_file(tmp_path):
    import uuid

    _uuid_corpus(tmp_path)
    res = mutate.propose(tmp_path, "Adopt Event Sourcing")
    assert res["ok"] is True, res
    expected = str(uuid.uuid5(uuid.UUID(_NS), "adopt-event-sourcing"))
    assert res["adr_id"] == expected and res["filename"] == f"{expected}.md"
    fm = _front(tmp_path / res["filename"])
    assert fm["id"] == expected and fm["aliases"] == ["adopt-event-sourcing"]
    assert not list(tmp_path.glob("0001-*.md")), "no integer ADR may be minted in a UUID corpus"


def test_propose_uuid_corpus_with_no_prior_adrs_uses_namespace(tmp_path):
    _uuid_corpus(tmp_path, seed=False)
    res = mutate.propose(tmp_path, "First")
    assert res["ok"] is True and not res["adr_id"].startswith("ADR-"), res


def test_propose_uuid_duplicate_title_is_refused_not_duplicated(tmp_path):
    _uuid_corpus(tmp_path)
    first = mutate.propose(tmp_path, "Same Title")
    second = mutate.propose(tmp_path, "Same Title")
    assert first["ok"] is True
    assert second["ok"] is False and first["adr_id"] in second["error"]
    assert len(list(tmp_path.glob(f"{first['adr_id']}*.md"))) == 1


def test_propose_uuid_corpus_without_namespace_is_refused(tmp_path):
    _uuid_corpus(tmp_path, namespace=None)
    res = mutate.propose(tmp_path, "T")
    assert res["ok"] is False and "id_namespace" in res["error"]
    assert sorted(p.name for p in tmp_path.glob("*.md")) == ["0000-policy.md", f"{_EXISTING}.md"]


def test_propose_invalid_namespace_is_refused(tmp_path):
    _uuid_corpus(tmp_path, namespace="not-a-uuid")
    res = mutate.propose(tmp_path, "T")
    assert res["ok"] is False and "not-a-uuid" in res["error"] and "0000-policy.md" in res["error"]


def test_propose_tags_and_code_paths_quote_only_when_needed(pair):
    res = mutate.propose(pair, "Q", tags=["plain-tag", "needs: quote"], code_paths=["src/a.py", "dir with space/b.py"])
    raw = (pair / res["filename"]).read_text(encoding="utf-8")
    assert 'tags: [plain-tag, "needs: quote"]' in raw
    assert "  - src/a.py\n" in raw and '  - "dir with space/b.py"\n' in raw
    fm = _front(pair / res["filename"])
    assert fm["tags"] == ["plain-tag", "needs: quote"] and fm["code_paths"] == ["src/a.py", "dir with space/b.py"]


@pytest.mark.parametrize("argv_tail", [["--description"], ["--decision", "--related", "ADR-1"]])
def test_cli_propose_option_without_value_fails_and_writes_nothing(pair, capsys, argv_tail):
    before = sorted(p.name for p in pair.glob("*.md"))
    rc = _cli(["propose", "Title", "ctx", str(pair), *argv_tail])
    assert rc == 2
    assert "without a value" in capsys.readouterr().err
    assert sorted(p.name for p in pair.glob("*.md")) == before


# -- review findings: UUID link forms, YAML safety, scheme guards ------------------------

_DIGIT_UUID = "12345678-1234-4abc-9def-0123456789ab"


def _uuid_adr(root: Path, uid: str, body: str = "Body.", status: str = "accepted") -> None:
    root.joinpath(f"{uid}.md").write_text(
        f"---\nid: {uid}\ntype: adr\ntitle: T\nstatus: {status}\ntimestamp: 2026-11-08\n---\n\n# T\n\n{body}\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "link",
    [
        f"[[{_DIGIT_UUID}]]",
        f"[[{_DIGIT_UUID}|ADR Alpha]]",
        f"[[{_DIGIT_UUID}#Decision|see]]",
        f"[x](./{_DIGIT_UUID}.md)",
    ],
)
def test_uuid_link_forms_draw_an_edge_and_are_not_dark(tmp_path, link):
    """A digit-leading UUID must never be read as an integer file number either."""
    _uuid_adr(tmp_path, _DIGIT_UUID)
    _uuid_adr(tmp_path, _EXISTING, body=link)
    g = Graph.build(tmp_path)
    assert _DIGIT_UUID in g.out[_EXISTING], link
    rep = g.report()
    assert not rep["defects"]["dark_nodes"] and not rep["defects"]["broken_dead_links"], rep["defects"]


def test_uuid_filename_without_id_is_keyed_by_uuid_not_leading_digits(tmp_path):
    tmp_path.joinpath(f"{_DIGIT_UUID}.md").write_text("---\ntype: adr\ntitle: T\n---\n\n# T\n", encoding="utf-8")
    assert list(Graph.build(tmp_path).adrs) == [_DIGIT_UUID]


def test_display_text_adr_number_cannot_retarget_a_uuid_link():
    from adr_graph.parser import canon

    assert canon(f"{_EXISTING}|replaces ADR-5") == _EXISTING


def test_propose_related_link_resolves_in_obsidian_without_target_alias(tmp_path):
    """The target has no `ADR-1` alias; the scaffold must still validate clean."""
    tmp_path.joinpath("001-a.md").write_text(
        "---\nid: ADR-1\ntype: adr\ntitle: A\nstatus: accepted\ntimestamp: 2026-11-08\n---\n\n# A\n", encoding="utf-8"
    )
    res = mutate.propose(tmp_path, "B", context="C.", decision="D.", related=["ADR-1"])
    assert "[[001-a|ADR-1]]" in (tmp_path / res["filename"]).read_text()
    rep = Graph.build(tmp_path).report()
    assert not rep["defects"]["dark_nodes"], rep["defects"]["dark_nodes"]


def test_remediated_uuid_link_round_trips(tmp_path):
    import asyncio

    _uuid_adr(tmp_path, _DIGIT_UUID)
    _uuid_adr(tmp_path, _EXISTING, body=f"Already [[{_DIGIT_UUID}|{_DIGIT_UUID}]].")
    g = Graph.build(tmp_path)
    assert _DIGIT_UUID in g.out[_EXISTING]
    assert asyncio.run(mutate.remediate_dark_nodes(tmp_path, dry_run=True))["changes"] == []


@pytest.mark.parametrize(("old", "new"), [("ADR-1", _DIGIT_UUID), (_EXISTING, "ADR-9")])
def test_rename_across_id_schemes_is_refused_and_changes_nothing(tmp_path, old, new):
    _adr(tmp_path, 1)
    _uuid_adr(tmp_path, _EXISTING)
    before = {p.name: p.read_text() for p in tmp_path.glob("*.md")}
    res = mutate.rename(tmp_path, old, new, dry_run=False)
    assert res["ok"] is False and "scheme" in res["error"]
    assert {p.name: p.read_text() for p in tmp_path.glob("*.md")} == before


@pytest.mark.parametrize("status", ["[draft", "proposed: x", "draft # c", "two words", ""])
def test_propose_rejects_non_keyword_status(pair, status):
    before = sorted(p.name for p in pair.glob("*.md"))
    res = mutate.propose(pair, "T", status=status)
    assert res["ok"] is False and "status" in res["error"]
    assert sorted(p.name for p in pair.glob("*.md")) == before


@pytest.mark.parametrize("title", ["Bad\x7fchar", "Bad\x9bchar", 'He said "no" \\ really', "a: b # c [d] {e}"])
def test_propose_title_round_trips_through_yaml(pair, title):
    res = mutate.propose(pair, title)
    assert _front(pair / res["filename"])["title"] == title


def test_propose_scalars_that_yaml_would_retype_stay_strings(pair, tmp_path_factory):
    res = mutate.propose(pair, "Null", tags=["yes", "null", "on", "123", "1e5"], code_paths=["true", "123", "null"])
    fm = _front(pair / res["filename"])
    assert fm["tags"] == ["yes", "null", "on", "123", "1e5"]
    assert fm["code_paths"] == ["true", "123", "null"]
    uuid_root = _uuid_corpus(tmp_path_factory.mktemp("u"))
    for title in ("Null", "Yes", "Off"):
        r = mutate.propose(uuid_root, title)
        assert _front(uuid_root / r["filename"])["aliases"] == [title.lower()]


def test_propose_title_without_slug_characters_is_refused(tmp_path):
    _uuid_corpus(tmp_path)
    res = mutate.propose(tmp_path, "!!!")
    assert res["ok"] is False and "file name" in res["error"]


def test_propose_wide_number_has_no_duplicate_alias(tmp_path):
    _adr(tmp_path, 999)
    res = mutate.propose(tmp_path, "T")
    assert res["adr_id"] == "ADR-1000"
    assert _front(tmp_path / res["filename"])["aliases"] == ["ADR-1000"]


def test_cli_propose_repeated_option_fails_and_writes_nothing(pair, capsys):
    before = sorted(p.name for p in pair.glob("*.md"))
    rc = _cli(["propose", "T", "--description", "one", "--description", "wrongdir", str(pair)])
    assert rc == 2 and "more than once" in capsys.readouterr().err
    assert sorted(p.name for p in pair.glob("*.md")) == before
    assert not Path("wrongdir").exists()


def test_todo_marker_in_code_is_documentation_not_a_scaffold(tmp_path):
    _adr(tmp_path, 1, body="Scaffolds carry `TODO(adr-graph)` markers.\n\n```\nTODO(adr-graph): example\n```")
    rep = Graph.build(tmp_path).report()
    assert not rep["defects"]["unfilled_scaffolds"]
    _adr(tmp_path, 2, body="TODO(adr-graph): fill me")
    assert [r["adr"] for r in Graph.build(tmp_path).report()["defects"]["unfilled_scaffolds"]] == ["ADR-2"]


def test_uppercase_uuid_href_still_draws_an_edge(tmp_path):
    _uuid_adr(tmp_path, _DIGIT_UUID)
    _uuid_adr(tmp_path, _EXISTING, body=f"[x]({_DIGIT_UUID.upper()}.md)")
    assert _DIGIT_UUID in Graph.build(tmp_path).out[_EXISTING]


def test_heading_wikilink_to_integer_adr_file_is_not_dark(pair):
    p = pair / "002-x2.md"
    p.write_text(p.read_text().replace("[[ADR-1]]", "[[ADR-1]] [[001-x1#Decision|see]]"))
    assert not Graph.build(pair).report()["defects"]["dark_nodes"]


def test_link_naming_an_existing_file_resolves_to_its_declared_id(tmp_path):
    """Obsidian follows the file name; display text that spells a dead id must not win."""
    uid = "3f2b8c1e-9a4d-4e2b-8f1a-0c9d7e6b5a42"
    tmp_path.joinpath("005-store.md").write_text(
        f"---\nid: {uid}\ntype: adr\ntitle: S\nstatus: accepted\ntimestamp: 2026-11-08\n---\n\n# S\n", encoding="utf-8"
    )
    _adr(tmp_path, 6, body="[[005-store|ADR-5]] and [x](./005-store.md)")
    g = Graph.build(tmp_path)
    assert g.out["ADR-6"] == {uid}
    rep = g.report()
    assert not rep["defects"]["broken_dead_links"] and not rep["defects"]["dark_nodes"], rep["defects"]


def test_remediate_links_sentence_final_mention_but_not_a_file_name(tmp_path):
    import asyncio

    _adr(tmp_path, 1, extra="related:\n  - ADR-2\n", body="[[ADR-2]]")
    _adr(tmp_path, 2, extra="related:\n  - ADR-1\n", body="[[ADR-1]]. Per ADR-1. File ADR-1.md stays.")
    asyncio.run(mutate.remediate_dark_nodes(tmp_path, dry_run=False))
    text = (tmp_path / "002-x2.md").read_text()
    assert "Per [[001-x1|ADR-1]]." in text and "File ADR-1.md stays." in text
