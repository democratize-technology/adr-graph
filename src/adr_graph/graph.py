"""Graph analyses over a parsed ADR corpus.

Topology-as-signal: every "incomplete" finding is dispositioned as either an
intentional frontier (signal) or genuine rot (defect). `ok` fails only on rot.
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Policy, load_policy, sibling_root_index
from .parser import ADR, catalog_index_files, parse_dir, resolve_aliases

_SAFE_GIT_REF = re.compile(r"^[A-Za-z0-9._/@~^{}-]+$")
_GIT_ENV_SCRUB = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_COMMON_DIR",
        "GIT_CEILING_DIRECTORIES",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CONFIG",
    }
)
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 10_000


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_SCRUB}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _validate_git_ref(ref: str) -> str:
    if not isinstance(ref, str):
        raise ValueError(f"Invalid baseline git ref: {ref!r}")
    cleaned = ref.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
        or not _SAFE_GIT_REF.match(cleaned)
    ):
        raise ValueError(f"Invalid baseline git ref: {ref!r}")
    return cleaned


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def _safe_extract_tar(data: bytes, dest: Path) -> None:
    if len(data) > _MAX_ARCHIVE_BYTES:
        raise ValueError(f"Baseline git archive exceeds {_MAX_ARCHIVE_BYTES} bytes")
    state = {"bytes": 0, "count": 0}

    def _member_filter(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo | None:
        state["count"] += 1
        if state["count"] > _MAX_ARCHIVE_MEMBERS:
            raise ValueError(f"Baseline git archive exceeds {_MAX_ARCHIVE_MEMBERS} entries")
        if member.issym() or member.islnk():
            raise ValueError(f"Symlink/hardlink refused in baseline archive: {member.name}")
        filtered = tarfile.data_filter(member, dest_path)
        if filtered is None:
            return None
        state["bytes"] += max(0, filtered.size)
        if state["bytes"] > _MAX_ARCHIVE_BYTES:
            raise ValueError(f"Extracted baseline exceeds {_MAX_ARCHIVE_BYTES} bytes")
        return filtered

    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        tf.extractall(path=str(dest), filter=_member_filter)


@dataclass
class Graph:
    adrs: dict[str, ADR]
    root: Path = field(default_factory=Path.cwd)
    out: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    inn: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    policy: Policy = field(default_factory=Policy)
    sibling_ids: frozenset[str] = frozenset()
    sibling_index: dict[str, list[str]] = field(default_factory=dict)
    missing_sibling_roots: list[str] = field(default_factory=list)
    duplicate_ids: dict[str, list[Path]] = field(default_factory=dict)
    catalog_indexes: list[Path] = field(default_factory=list)
    _cross_root: list[tuple[str, str]] = field(default_factory=list)

    @classmethod
    def build(
        cls,
        root: Path,
        progress_cb: Callable[[int, int, str], None] | None = None,
        log_cb: Callable[[str, str], None] | None = None,
        *,
        sibling_base: Path | None = None,
    ) -> Graph:
        dups: dict[str, list[Path]] = {}
        adrs = parse_dir(root, progress_cb=progress_cb, log_cb=log_cb, duplicates=dups)
        pol = load_policy(root)
        sib_index, sib_missing = sibling_root_index(root, pol, base_root=sibling_base)
        g = cls(
            adrs=adrs,
            root=root,
            policy=pol,
            sibling_ids=frozenset(sib_index),
            sibling_index=sib_index,
            missing_sibling_roots=sib_missing,
            duplicate_ids=dups,
            catalog_indexes=catalog_index_files(root),
        )
        resolve_aliases(adrs, frozenset(sib_index))
        nodes = set(adrs)
        for nid, adr in adrs.items():
            refs = set(adr.body_refs)
            for key in ("supersedes", "superseded_by", "related"):
                refs.update(adr.fm.get(key, []))
            for r in refs:
                if r in nodes and r != nid:
                    g.out[nid].add(r)
                    g.inn[r].add(nid)
        return g

    # -- dispositioning ---------------------------------------------------
    def _intentional_singleton(self, adr: ADR) -> bool:
        return (
            adr.standalone
            or adr.status in self.policy.seed_statuses
            or bool(set(adr.tags) & self.policy.seed_tags)
        )

    def subject_scopes(self) -> tuple[list[dict], list[dict]]:
        """Returns (discharged_signals, undischarged_defects).

        A node declaring a `subject_scope` whose truth does not live in the tree
        (per policy: per-machine, deployment) must also declare `discharged_by`
        — how that subject becomes observable. Declared-and-discharged is a
        signal; declared-without-discharge is a defect, structurally identical
        to a broken dead link: a claim whose referent cannot be resolved.

        An undeclared scope is treated as `commit`, the sound default, and is
        neither signal nor defect. This is a disposition over a DECLARED field;
        it never evaluates a requirement predicate.
        """
        discharged: list[dict] = []
        undischarged: list[dict] = []
        for nid, adr in self.adrs.items():
            scope = adr.subject_scope
            if not scope or scope not in self.policy.scopes_requiring_discharge:
                continue
            row = {"adr": nid, "scope": scope, "discharged_by": adr.discharged_by}
            if adr.discharged_by in self.policy.discharge_forms:
                discharged.append(row)
            else:
                undischarged.append(row)
        key = lambda r: self._k(r["adr"])
        return sorted(discharged, key=key), sorted(undischarged, key=key)

    def singletons(self) -> tuple[list[str], list[str]]:
        """Returns (intentional_frontier, orphan_suspects).

        When policy has disallow_singletons=True (default), all singletons are
        treated as orphan defects and none as intentional frontiers.
        """
        intentional, suspect = [], []
        for nid, adr in self.adrs.items():
            if not self.out[nid] and not self.inn[nid]:
                if not self.policy.disallow_singletons and self._intentional_singleton(adr):
                    intentional.append(nid)
                else:
                    suspect.append(nid)
        return sorted(intentional, key=self._k), sorted(suspect, key=self._k)

    def dead_links(self) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """Returns (planned_signals, broken_defects). Cross-repo refs are excluded."""
        nodes = set(self.adrs)
        planned, broken = [], []
        for nid, adr in self.adrs.items():
            refs: set[str] = set(adr.body_refs)
            for key in ("supersedes", "superseded_by", "related"):
                refs.update(adr.fm.get(key, []))
            cross = adr.fm_cross | adr.body_cross
            for r in refs:
                if r in nodes or r in cross:
                    continue
                if r in adr.planned:
                    planned.append((nid, r))
                elif r in self.sibling_ids:
                    # Resolves in a declared sibling root. A corpus is per-repo;
                    # this is a documented coverage edge, not a dangling link.
                    self._cross_root.append((nid, r))
                else:
                    broken.append((nid, r))
        self._cross_root = sorted(set(self._cross_root))
        return sorted(planned), sorted(broken)

    def cross_root_refs(self) -> list[tuple[str, str]]:
        """References resolving in a declared sibling root (signal, not defect).

        Empty until `dead_links()` has run; `report()` calls it after.
        """
        return list(self._cross_root)

    def reciprocity_breaks(self) -> list[tuple[str, str, str]]:
        nodes = set(self.adrs)
        breaks = []
        for a, adr in self.adrs.items():
            for b in adr.fm.get("supersedes", []):
                if b in nodes and a not in self.adrs[b].fm.get("superseded_by", []):
                    breaks.append((a, b, f"{b}.superseded_by missing {a}"))
            for b in adr.fm.get("superseded_by", []):
                if b in nodes and a not in self.adrs[b].fm.get("supersedes", []):
                    breaks.append((a, b, f"{b}.supersedes missing {a}"))
        return sorted(breaks)

    def drift(self) -> list[tuple[str, list[str], list[str]]]:
        """Nodes where frontmatter typed edges and body links disagree."""
        nodes = set(self.adrs)
        result = []
        for nid, adr in self.adrs.items():
            fm_local = set()
            for key in ("supersedes", "superseded_by", "related"):
                fm_local.update(adr.fm.get(key, []))
            fm_local &= nodes
            body_local = adr.body_refs & nodes
            only_fm = sorted(fm_local - body_local, key=self._k)
            only_body = sorted(body_local - fm_local, key=self._k)
            if only_fm or only_body:
                result.append((nid, only_fm, only_body))
        return result

    def neighbors(self, adr_id: str, depth: int = 1) -> dict:
        start = canonify(adr_id)
        if start not in self.adrs:
            return {"error": f"{start} not found"}
        seen = {start: 0}
        q = deque([(start, 0)])
        while q:
            node, d = q.popleft()
            if d >= depth:
                continue
            for nbr in self.out[node] | self.inn[node]:
                if nbr not in seen:
                    seen[nbr] = d + 1
                    q.append((nbr, d + 1))
        seen.pop(start, None)
        return {
            "adr": start,
            "title": self.adrs[start].title,
            "depth": depth,
            "outbound": sorted(self.out[start], key=self._k),
            "inbound": sorted(self.inn[start], key=self._k),
            "reached": sorted(seen, key=self._k),
        }

    def okf_violations(self) -> list[tuple[str, str]]:
        """OKF v0.1 §9 conformance: every non-reserved file MUST have a non-empty `type`."""
        violations = []
        for nid, adr in self.adrs.items():
            if getattr(adr, "unparseable_yaml", False):
                violations.append((nid, "Unparseable YAML frontmatter (OKF §9 Rule 1)"))
            if not adr.type:
                violations.append((nid, "Missing required 'type' field in frontmatter (OKF §4.1)"))
        return violations

    def okf_conformance(self) -> dict:
        """OKF v0.1 conformance report per §9: violations, warnings, and field coverage."""
        violations = self.okf_violations()
        warnings = []
        for nid, adr in self.adrs.items():
            if not adr.title or adr.title == adr.path.stem:
                warnings.append((nid, "Missing or defaulted 'title' field (OKF §4.1)"))
            if not adr.description:
                warnings.append((nid, "Missing recommended 'description' field (OKF §4.1)"))
            if not adr.timestamp:
                warnings.append((nid, "Missing recommended 'timestamp' field (OKF §4.1)"))
        n = len(self.adrs)
        has_type = sum(1 for a in self.adrs.values() if a.type)
        has_title = sum(1 for a in self.adrs.values() if a.title and a.title != a.path.stem)
        has_desc = sum(1 for a in self.adrs.values() if a.description)
        has_ts = sum(1 for a in self.adrs.values() if a.timestamp)
        has_resource = sum(1 for a in self.adrs.values() if a.resource)
        pct = round(100 * has_type / n, 1) if n else 0.0
        return {
            "okf_version": "0.1",
            "conformant": not violations,
            "conformance_pct": pct,
            "violations": [{"adr": a, "detail": d} for a, d in violations],
            "warnings": [{"adr": a, "detail": d} for a, d in warnings],
            "coverage": {
                "type": f"{has_type}/{n}",
                "title": f"{has_title}/{n}",
                "description": f"{has_desc}/{n}",
                "timestamp": f"{has_ts}/{n}",
                "resource": f"{has_resource}/{n}",
            },
        }

    def dark_nodes(self) -> list[tuple[str, str, str]]:
        """Returns (adr_id, reference, resolves_to) for LINKS that Obsidian cannot resolve.

        A "dark" link is a wikilink or markdown link whose text canonicalises to an ADR id
        (or to nothing) but does not match any file name or alias exactly, so the vault
        shows it as an unresolved link although this tool resolves it. `resolves_to` is the
        ADR the tool resolved it to, or "unresolved" when it matches no ADR.

        Plain-text mentions are NOT links and never appear here; see `unlinked_mentions`
        and `foreign_mentions`.
        """
        alias_map = {}
        for nid, adr in self.adrs.items():
            for a in adr.aliases:
                alias_map[a] = nid

        dark = []
        import posixpath

        from .parser import _FILENUM, _ids_derived_from, canon, link_stem

        stems = {a.path.stem for a in self.adrs.values()}
        stems |= {p.stem for paths in self.duplicate_ids.values() for p in paths}
        for nid, adr in self.adrs.items():
            for raw in adr.raw_refs:
                if raw.startswith(("http://", "https://", "file://", "mailto:", "#")):
                    continue
                if link_stem(raw) in stems:
                    continue  # names an existing file: Obsidian resolves it
                target_path = raw.split("|", 1)[0].split("#", 1)[0].strip()
                if posixpath.normpath(target_path).startswith("../") and (
                    _ids_derived_from(raw) & self.sibling_ids
                ):
                    continue  # leaves this root for a declared sibling's document: cross-root, not dark
                # raw is a markdown href or the contents of a wikilink ('target|display')
                text_to_check = raw.split("|")[0].split("#")[0].strip()  # [[x#Heading]] resolves to x
                c = canon(raw)
                m = _FILENUM.match(text_to_check)

                intended_id = None
                if c and c in self.adrs:
                    intended_id = c
                elif m and f"ADR-{int(m.group(1))}" in self.adrs:
                    intended_id = f"ADR-{int(m.group(1))}"

                resolved_in_obsidian = False
                if intended_id:
                    target_adr = self.adrs[intended_id]
                    clean_text = text_to_check.split("/")[-1]
                    if (clean_text == target_adr.path.stem or
                        clean_text == target_adr.path.name or
                        text_to_check in target_adr.aliases):
                        resolved_in_obsidian = True

                if not resolved_in_obsidian:
                    if text_to_check in alias_map:
                        dark.append((nid, raw, alias_map[text_to_check]))
                    elif intended_id:
                        dark.append((nid, raw, intended_id))
                    elif "adr" in raw.lower():
                        dark.append((nid, raw, "unresolved"))
        return sorted(set(dark))

    def unlinked_mentions(self, include_linked: bool = False) -> list[tuple[str, str, str]]:
        """Returns (adr_id, mention, target_id): plain-text mentions of an ADR in this corpus
        that the mentioning ADR has no edge to (no wikilink, no frontmatter relation).

        A signal, not a defect: the prose is accurate, it just draws no edge in the graph.
        A mention of an ADR the document already links elsewhere is redundant and silent,
        unless `include_linked` (remediation links every local mention, ADR-3460 NOROT).
        """
        from .parser import canon
        out = []
        for nid, adr in self.adrs.items():
            for raw in adr.unlinked_refs:
                c = canon(raw)
                if c and c != nid and c in self.adrs and (include_linked or c not in self.out[nid]):
                    out.append((nid, raw, c))
        return sorted(set(out), key=lambda t: (self._k(t[0]), self._k(t[2]), t[1]))

    def foreign_mentions(self) -> list[tuple[str, str, str]]:
        """Returns (adr_id, mention, where): plain-text ADR ids that are not in this corpus.

        `where` is "declared sibling root" when the id resolves in a configured sibling root,
        otherwise "not in this corpus". The tool cannot tell a platform/other-repo ADR from a
        typo, so this is a signal for the reader, never a defect. Wikilinks to missing ADRs
        are still reported as broken_dead_links.
        """
        from .parser import canon
        out = []
        for nid, adr in self.adrs.items():
            for raw in adr.unlinked_refs:
                c = canon(raw)
                if c and c != nid and c not in self.adrs:
                    where = "declared sibling root" if c in self.sibling_ids else "not in this corpus"
                    out.append((nid, raw, where))
        return sorted(set(out), key=lambda t: (self._k(t[0]), t[1]))

    def scaffold_todos(self) -> tuple[list[dict], list[dict]]:
        """Returns (in_progress_signals, unfilled_defects) for `TODO(adr-graph)` scaffold markers.

        `propose_adr` writes the marker for every section it was not given. An ADR still in a
        seed status (policy.seed_statuses, default proposed/draft/seed) is work in progress: a
        signal. Any other status with markers left is a decision shipped as a template: a defect.
        """
        signals: list[dict] = []
        defects: list[dict] = []
        for nid in sorted(self.adrs, key=self._k):
            adr = self.adrs[nid]
            if adr.todo_markers:
                row = {"adr": nid, "status": adr.status, "markers": adr.todo_markers}
                (signals if adr.status in self.policy.seed_statuses else defects).append(row)
        return signals, defects

    def cross_repo_bleeds(self) -> list[tuple[str, str]]:
        """Returns list of (adr_id, raw_ref) where a wikilink points outside the vault, or is nested inside an external markdown link."""
        import re
        bleeds = []
        for nid, adr in self.adrs.items():
            try:
                text = adr.path.read_text(encoding="utf-8", errors="replace")
                
                # 1. Wikilinks containing paths (../)
                for m in re.finditer(r'\[\[(\.\.[^\]]*)\]\]', text):
                    bleeds.append((nid, m.group(0)))
                
                # 2. Markdown links that are external/cross-repo but contain wikilinks inside the text
                for m in re.finditer(r'\[(.*?)\]\(([^)]+)\)', text):
                    link_text, href = m.groups()
                    if href.startswith('../'): # cross repo
                        if '[[' in link_text and ']]' in link_text:
                            bleeds.append((nid, m.group(0)))
            except Exception:
                pass
                        
        return sorted(list(set(bleeds)))

    def _report_all(self) -> dict:
        n = len(self.adrs)
        edges = sum(len(v) for v in self.out.values())
        intentional, suspect = self.singletons()
        planned, broken = self.dead_links()
        recip = self.reciprocity_breaks()
        okf_viol = self.okf_violations()
        dark = self.dark_nodes()
        unlinked = self.unlinked_mentions()
        foreign = self.foreign_mentions()
        bleeds = self.cross_repo_bleeds()
        todo_wip, todo_unfilled = self.scaffold_todos()
        scoped, undischarged = self.subject_scopes()
        connected = sum(1 for nid in self.adrs if self.out[nid] or self.inn[nid])
        ok = (
            not broken
            and not recip
            and not okf_viol
            and not dark
            and not bleeds
            and not todo_unfilled
            and not undischarged
            and (not self.policy.disallow_singletons or not suspect)
        )
        return {
            "ok": ok,
            "meta": {
                "adrs": n,
                "edges": edges,
                "connected": connected,
                "completeness_pct": round(100 * connected / n, 1) if n else 0.0,
                "intentional_frontier": len(intentional) + len(planned),
                "policy_source": self.policy.source,
            },
            "defects": {
                "broken_dead_links": [{"from": s, "to": t} for s, t in broken],
                "reciprocity_breaks": [{"a": a, "b": b, "detail": d} for a, b, d in recip],
                "okf_violations": [{"adr": a, "detail": d} for a, d in okf_viol],
                "orphan_suspects": suspect,
                "dark_nodes": [
                    {
                        "adr": a,
                        "reference": r,
                        "resolves_to": i,
                        "detail": (
                            f"link '{r}' matches no ADR"
                            if i == "unresolved"
                            else f"link '{r}' resolves to {i} here, but is not that file's name or an alias, so Obsidian shows it unresolved"
                        ),
                    }
                    for a, r, i in dark
                ],
                "cross_repo_bleeds": [{"adr": a, "raw_ref": r} for a, r in bleeds],
                "undischarged_scopes": undischarged,
                "unfilled_scaffolds": todo_unfilled,
            },
            "signals": {
                "intentional_singletons": intentional,
                "planned_forward_refs": [{"from": s, "to": t} for s, t in planned],
                "discharged_scopes": scoped,
                "cross_root_refs": [{"from": s, "to": t} for s, t in self.cross_root_refs()],
                "scaffold_todos_in_progress": todo_wip,
                "unlinked_mentions": [
                    {"adr": a, "mention": m, "target": t, "detail": f"{a} names {t} in prose but has no link or related entry to it"}
                    for a, m, t in unlinked
                ],
                "foreign_mentions": [
                    {"adr": a, "mention": m, "where": w, "detail": f"{a} names {m} in prose; {w} (other repo or typo)"}
                    for a, m, w in foreign
                ],
            },
        }

    # Defect classes that count as rot for `ok` (ADR-3460). Singletons join when
    # the policy disallows them.
    _ROT = (
        "broken_dead_links", "reciprocity_breaks", "okf_violations", "dark_nodes",
        "cross_repo_bleeds", "undischarged_scopes", "duplicate_id",
        "sibling_root_missing", "unfilled_scaffolds", "catalog_index",
    )

    def sibling_collisions(self) -> list[tuple[str, list[str]]]:
        """Local ids that also exist in a declared sibling root. A signal, not
        a defect: id bands are per repository (ADR-3452), so sharing a number
        with a sibling is normal; ADR-3507 is satisfied by prefixing cross-repo
        references, and an unprefixed reference always means this corpus."""
        return sorted((nid, self.sibling_index[nid]) for nid in self.adrs if nid in self.sibling_index)

    def _defects_at_ref(self, ref: str) -> dict:
        """Defects of this root as it was at a git ref, built from `git archive`."""
        cleaned_ref = _validate_git_ref(ref)
        env = _clean_git_env()
        try:
            top = subprocess.run(
                ["git", "-C", str(self.root), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
                timeout=15,
            ).stdout.strip()
            tree_oid = subprocess.run(
                [
                    "git",
                    "-C",
                    top,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    "--end-of-options",
                    f"{cleaned_ref}^{{tree}}",
                ],
                capture_output=True,
                text=True,
                check=True,
                env=env,
                timeout=15,
            ).stdout.strip()
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip() or f"exit status {exc.returncode}"
            raise ValueError(f"Cannot resolve baseline git ref {cleaned_ref!r}: {detail}") from exc

        rel = self.root.resolve().relative_to(Path(top).resolve())
        if str(rel) != ".":
            exists = subprocess.run(
                ["git", "-C", top, "cat-file", "-e", f"{tree_oid}:{rel.as_posix()}"],
                capture_output=True,
                env=env,
                timeout=15,
            )
            if exists.returncode != 0:
                return {}

        archive_cmd = ["git", "-C", top, "archive", "--format=tar", tree_oid]
        if str(rel) != ".":
            archive_cmd.extend(["--", rel.as_posix()])
        try:
            data = subprocess.run(
                archive_cmd,
                capture_output=True,
                check=True,
                env=env,
                timeout=30,
            ).stdout
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise ValueError(f"Failed archiving baseline ref {cleaned_ref!r}: {detail}") from exc

        with tempfile.TemporaryDirectory() as td:
            _safe_extract_tar(data, Path(td))
            snap_root = Path(td) if str(rel) == "." else (Path(td) / rel)
            if not snap_root.is_dir():
                return {}
            return Graph.build(snap_root, sibling_base=self.root)._report_with_new_classes()["defects"]

    def _report_with_new_classes(self) -> dict:
        rep = self._report_all()
        d = rep["defects"]
        d["duplicate_id"] = [
            {"id": k, "paths": sorted(_rel_posix(p, self.root) for p in v)}
            for k, v in sorted(self.duplicate_ids.items())
        ]
        d["sibling_root_missing"] = list(self.missing_sibling_roots)
        d["catalog_index"] = [
            {"path": _rel_posix(p, self.root)} for p in self.catalog_indexes
        ]
        rep["signals"]["shared_ids_with_sibling_roots"] = [
            {"id": n, "paths": paths} for n, paths in self.sibling_collisions()
        ]
        rep["meta"]["documents_on_disk"] = len(self.adrs) + sum(
            max(0, len(v) - 1) for v in self.duplicate_ids.values()
        )
        return rep

    @staticmethod
    def _baseline_key(kind: str) -> Callable[[Any], str]:
        """Identity of a defect row across revisions. Most rows are their whole content.
        An unfilled scaffold is one defect per ADR: filling some of its markers changes the
        count, which must not turn a pre-existing defect into a new one."""
        if kind == "unfilled_scaffolds":
            return lambda x: str(x["adr"])
        return lambda x: json.dumps(x, sort_keys=True, default=str)

    def report(self, baseline: str | None = None) -> dict:
        """Topology report. With ``baseline`` (a git ref), every defect is split
        into ``new_since`` and ``pre_existing`` and ``ok`` is computed on
        ``new_since`` alone — a control that is red forever is not installed
        (ADR-9970). Without a baseline everything is new."""
        rep = self._report_with_new_classes()
        d = rep["defects"]
        if baseline is not None:
            cleaned_baseline = _validate_git_ref(baseline)
            base = self._defects_at_ref(cleaned_baseline)
        else:
            cleaned_baseline = None
            base = {}
        new_since: dict[str, list] = {}
        pre_existing: dict[str, list] = {}
        for k, v in d.items():
            key = self._baseline_key(k)
            seen = {key(x) for x in base.get(k, [])}
            new_since[k] = [x for x in v if key(x) not in seen]
            pre_existing[k] = [x for x in v if key(x) in seen]
        rep["new_since"] = new_since
        rep["pre_existing"] = pre_existing
        rep["meta"]["baseline"] = cleaned_baseline
        rep["ok"] = not any(new_since.get(k) for k in self._ROT) and (
            not self.policy.disallow_singletons or not new_since.get("orphan_suspects")
        )
        return rep

    def list_adrs(self, status: str = "", tag: str = "", limit: int = 100, offset: int = 0) -> list[ADR]:
        res = list(self.adrs.values())
        if status:
            s_val = status.strip().lower()
            res = [a for a in res if a.status == s_val]
        if tag:
            t_val = tag.strip().lower()
            res = [a for a in res if t_val in a.tags]
        sorted_res = sorted(res, key=lambda a: self._k(a.id))
        return sorted_res[offset : offset + limit]

    def search_adrs(self, query: str, status: str = "", limit: int = 100, offset: int = 0) -> list[ADR]:
        q_val = query.lower()
        res = [a for a in self.adrs.values() if q_val in a.title.lower()]
        if status:
            s_val = status.strip().lower()
            res = [a for a in res if a.status == s_val]
        sorted_res = sorted(res, key=lambda a: self._k(a.id))
        return sorted_res[offset : offset + limit]

    def get_governing_adrs(self, file_path: str) -> list[ADR]:
        """Find all ADRs whose `code_paths` globs match the given file_path.

        Returns [] for BOTH "nothing governs this path" and "no ADR in this
        corpus declares code_paths at all". Callers that report to a human or an
        agent must use `governing_adrs_with_provenance` instead — an empty list
        is not evidence of absence.
        """
        return [m[0] for m in self._match_governing(file_path)]

    def _match_governing(self, file_path: str) -> list[tuple[ADR, str]]:
        matches: list[tuple[ADR, str]] = []
        for adr in self.adrs.values():
            for pat in adr.paths:
                if fnmatch.fnmatch(file_path, pat):
                    matches.append((adr, pat))
                    break
        return sorted(matches, key=lambda m: self._k(m[0].id))

    def governing_adrs_with_provenance(self, file_path: str) -> dict:
        """Resolve a file path to its governing ADRs, with the provenance of the answer.

        `null` is a first-class provenant result. An empty match and an absent
        index are different facts, and a lookup that cannot tell them apart is
        how a confident false statement gets made — "nothing governs this file"
        asserted by a tool with no index to answer from.

        provenance:
          "matched"                -> at least one code_paths glob matched
          "no_explicit_match"      -> an index exists; this path is not in it
          "no_code_paths_declared" -> NO ADR declares code_paths; the tool
                                      cannot answer, and absence of a match
                                      carries no information whatsoever
        `matched_via` reports the pattern that matched each ADR. Patterns are
        fnmatch, where `*` crosses `/` — so `src/*` governs the whole subtree.
        Surfacing the pattern is what makes an over-broad glob visible at the
        call site instead of silently widening a decision's reach.
        """
        declaring = sum(1 for adr in self.adrs.values() if adr.paths)
        pairs = self._match_governing(file_path)
        if not declaring:
            provenance = "no_code_paths_declared"
        elif pairs:
            provenance = "matched"
        else:
            provenance = "no_explicit_match"
        return {
            "query": file_path,
            "provenance": provenance,
            "result": [a for a, _ in pairs] or None,
            "matched_via": {a.id: pat for a, pat in pairs},
            "index_size": declaring,
            "corpus_size": len(self.adrs),
        }

    def find_path(self, from_adr: str, to_adr: str) -> dict:
        start = canonify(from_adr)
        end = canonify(to_adr)
        if start not in self.adrs:
            return {"error": f"Start ADR {start} not found"}
        if end not in self.adrs:
            return {"error": f"End ADR {end} not found"}
        if start == end:
            return {"path": [start]}

        q = deque([[start]])
        visited = {start}
        while q:
            path = q.popleft()
            node = path[-1]
            for nbr in sorted(self.out[node], key=self._k):
                if nbr == end:
                    return {"path": path + [end]}
                if nbr not in visited:
                    visited.add(nbr)
                    q.append(path + [nbr])
        return {"path": None}

    def blast_radius(self, adr_id: str) -> dict:
        start = canonify(adr_id)
        if start not in self.adrs:
            return {"error": f"ADR {start} not found"}

        visited = set()
        q = deque([start])
        while q:
            curr = q.popleft()
            for parent in self.inn[curr]:
                if parent not in visited:
                    visited.add(parent)
                    q.append(parent)

        return {
            "adr": start,
            "blast_radius": sorted(visited, key=self._k),
            "count": len(visited)
        }

    @staticmethod
    def _k(nid: str) -> int:
        part = nid.split("-")[-1]
        return int(part) if part.isdigit() else 0


def canonify(adr_id: str) -> str:
    from .parser import canon

    return canon(adr_id) or adr_id
