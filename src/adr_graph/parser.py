"""Parse a directory of ADR markdown files into a typed, in-memory graph model.

Captures three reference channels:
  * frontmatter typed edges: supersedes / superseded_by / related
  * body wikilinks:  [[ADR-123]] or [[123-slug|ADR-123]]
  * body markdown links: [ADR-123](./123-slug.md) or [text](./123-slug.md)

And intent markers that turn "incomplete" into "intentional":
  * status (see config.SEED_STATUSES)
  * tags (see config.SEED_TAGS)
  * standalone: true            -> deliberate singleton
  * planned / forward_refs: []  -> intentional dead links (planned ADRs)
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_NUM = re.compile(r"ADR-0*(\d+)", re.IGNORECASE)
# A suffixed id (ADR-9906-READINESS) is a distinct document, never the bare number.
# Suffix tokens must span to a non-identifier boundary so lower-case slugs
# (ADR-3521-2fa-auth, ADR-3521-KMS-key) still normalise to ADR-3521.
_NUM_SUFFIX = re.compile(r"(?:ADR|adr)-0*(\d+)((?:-[A-Z0-9]+)+)(?![A-Za-z0-9_-])")
_EXPLICIT_ID = re.compile(r"^(?:ADR|adr)-0*(\d+)(-[A-Za-z0-9_-]+)?$")
_FILENUM = re.compile(r"^0*(\d+)\b")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_WIKI = re.compile(r"\[\[([^\[\]]+)\]\]")
_MDLINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
_CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)
_FM_SPLIT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


def canon(text: object) -> str | None:
    """Normalise any reference to a canonical id: 'ADR-<int>' (zero padding dropped),
    a suffixed 'ADR-<int>-SUFFIX' kept whole (ADR-3460), or a bare UUID, which corpora
    may use instead of integers."""
    if text is None:
        return None
    s = str(text).strip()
    if s.isdigit():
        return f"ADR-{int(s)}"
    # A UUID link target wins over everything else: checked before `_NUM`, so an
    # `ADR-n` in the display text cannot retarget it.
    uid = _uuid_target(s)
    if uid:
        return uid
    ms = _NUM_SUFFIX.search(s)
    if ms and ms.group(2):
        return f"ADR-{int(ms.group(1))}{ms.group(2)}"
    m = _NUM.search(s)
    if m:
        return f"ADR-{int(m.group(1))}"
    return None


def _uuid_target(s: str) -> str | None:
    """The UUID that a reference targets, in any link form: `uuid`, `uuid|display`,
    `uuid#heading`, `./dir/uuid.md`. Lowercased; None when the target is not a UUID."""
    target = s.split("|", 1)[0].split("#", 1)[0].strip().rsplit("/", 1)[-1]
    if target.lower().endswith(".md"):
        target = target[:-3]
    return target.lower() if _UUID.match(target) else None


def _canon_explicit_id(val: object) -> str | None:
    """Preserve explicit frontmatter ``id:`` suffixes verbatim (ADR-3460 3460-IDS)."""
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.isdigit():
        return f"ADR-{int(s)}"
    m = _EXPLICIT_ID.match(s)
    if m:
        suffix = m.group(2) or ""
        return f"ADR-{int(m.group(1))}{suffix}"
    return canon(s)


def _canon_from_href(href: str) -> tuple[str | None, bool]:
    """Resolve a markdown link href to an ADR id. Returns (id, is_cross_repo)."""
    cross = posixpath.normpath(href).startswith("../")
    direct = canon(href)
    if direct:
        return direct, cross
    base = href.split("/")[-1]
    m = _FILENUM.match(base)
    return (f"ADR-{int(m.group(1))}", cross) if m else (None, cross)


@dataclass
class ADR:
    id: str
    num: int
    path: Path
    title: str = ""
    type: str = ""
    description: str = ""
    timestamp: str = ""
    status: str = ""
    tags: list[str] = field(default_factory=list)
    resource: str = ""
    paths: list[str] = field(default_factory=list)
    subject_scope: str = ""    # "" (undeclared, treated as commit) | commit | deployment | per-machine
    discharged_by: str = ""    # how a non-commit scope is observed; see config.Policy.discharge_forms
    aliases: list[str] = field(default_factory=list)
    raw_refs: set[str] = field(default_factory=set)
    unlinked_refs: set[str] = field(default_factory=set)
    todo_markers: int = 0      # count of `TODO(adr-graph)` scaffold markers left in the file
    fm: dict[str, list[str]] = field(default_factory=dict)  # typed edges -> [ids]
    fm_cross: set[str] = field(default_factory=set)
    body_refs: set[str] = field(default_factory=set)
    body_cross: set[str] = field(default_factory=set)
    planned: set[str] = field(default_factory=set)
    standalone: bool = False
    unparseable_yaml: bool = False
    raw_fm: dict[str, Any] = field(default_factory=dict)


def _fm_refs(val: object) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    if val is None:
        return out
    items = val if isinstance(val, list) else [val]
    for it in items:
        s = str(it).strip()
        cid = canon(s)
        if cid:
            out.append((cid, "/" in s.split("ADR-")[0] or s.startswith("../")))
    return out


def parse_file(path: Path, log_cb: Callable[[str, str], None] | None = None) -> ADR:
    text = path.read_text(encoding="utf-8")
    meta: dict = {}
    m = _FM_SPLIT.match(text)
    body = text
    unparseable = False
    if m:
        try:
            meta = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError as e:
            meta = {}
            unparseable = True
            if log_cb:
                log_cb("warning", f"Unparseable YAML frontmatter in {path.name}: {e}")
        body = text[m.end():]
    if not isinstance(meta, dict):
        meta = {}

    nid = _canon_explicit_id(meta.get("id")) or _uuid_target(path.name)
    fnum = _FILENUM.match(path.name)
    if not nid and fnum:
        nid = f"ADR-{int(fnum.group(1))}"
    nid = nid or canon(path.stem) or path.stem
    num = int(nid.split("-")[1]) if nid.startswith("ADR-") and nid.split("-")[1].isdigit() else -1

    adr = ADR(id=nid, num=num, path=path)
    # Code fences and spans are excluded: an ADR may document the marker convention itself.
    adr.todo_markers = _CODE.sub("", text).count("TODO(adr-graph)")
    adr.unparseable_yaml = unparseable
    adr.raw_fm = meta
    adr.title = str(meta.get("title") or path.stem)
    adr.type = str(meta.get("type") or "").strip()
    adr.description = str(meta.get("description") or "").strip()
    adr.timestamp = str(meta.get("timestamp") or meta.get("date") or "").strip()
    adr.status = str(meta.get("status") or "").strip().lower()
    tags = meta.get("tags") or []
    adr.tags = [str(t).strip().lower() for t in (tags if isinstance(tags, list) else [tags])]
    aliases = meta.get("aliases") or meta.get("alias") or []
    adr.aliases = [str(a).strip() for a in (aliases if isinstance(aliases, list) else [aliases]) if str(a).strip()]
    paths = meta.get("code_paths") or []
    adr.paths = [str(p).strip() for p in (paths if isinstance(paths, list) else [paths])]
    adr.resource = str(meta.get("resource") or "").strip()
    adr.standalone = bool(meta.get("standalone", False))
    adr.subject_scope = str(meta.get("subject_scope") or "").strip().lower()
    discharged = meta.get("discharged_by") or ""
    # `heartbeat: <signal>` is the common form; keep only the form token.
    adr.discharged_by = str(discharged).strip().split(":", 1)[0].strip().lower()

    for key in ("supersedes", "superseded_by", "related"):
        ids: list[str] = []
        for cid, cross in _fm_refs(meta.get(key)):
            ids.append(cid)
            if cross:
                adr.fm_cross.add(cid)
        adr.fm[key] = ids

    for key in ("planned", "forward_refs"):
        for cid, _ in _fm_refs(meta.get(key)):
            adr.planned.add(cid)

    for raw in _WIKI.findall(body):
        raw = raw.replace("\\|", "|")  # `\|` is the separator inside table cells
        adr.raw_refs.add(raw)
        cid = canon(raw)
        if not cid:
            fn = _FILENUM.match(raw.split("|")[0].strip())
            cid = f"ADR-{int(fn.group(1))}" if fn else None
        if cid and cid != nid:
            adr.body_refs.add(cid)
            if "/" in raw.split("ADR-")[0]:
                adr.body_cross.add(cid)
    for href in _MDLINK.findall(body):
        is_rs_url = href.startswith(("http://", "https://")) and "reasoning-services" in href and "docs/adr" in href
        if href.startswith(("http://", "https://", "#", "mailto:")) and not is_rs_url:
            continue
        adr.raw_refs.add(href)
        cid, cross = _canon_from_href(href)
        if is_rs_url:
            cross = True
        if cid and cid != nid:
            adr.body_refs.add(cid)
            if cross:
                adr.body_cross.add(cid)

    # Detect unlinked/dark references in plain text
    clean_body = _WIKI.sub("", body)
    clean_body = _MDLINK.sub("", clean_body)
    # Remove HTML links just in case
    clean_body = re.sub(r'<a[^>]*>.*?</a>', '', clean_body, flags=re.IGNORECASE)
    
    for m in re.finditer(r"(?<![A-Za-z0-9_-])(?:ADR|adr)-\d+(?:-[A-Z0-9]+)*\b", clean_body):
        adr.unlinked_refs.add(m.group(0))

    return adr


_NOT_ADR_NAMES = {"readme.md", "index.md", "log.md", "policy.md"}
# A flat catalog is not a decision. The graph is the ADR files.
_CATALOG_INDEX_NAMES = {"index.md"}


def catalog_index_files(root: Path) -> list[Path]:
    """Every ``index.md`` under ``root``. These files are not nodes."""
    try:
        paths = sorted(root.rglob("*.md"))
    except OSError:
        return []
    return [p for p in paths if p.is_file() and p.name.lower() in _CATALOG_INDEX_NAMES]


def parse_dir(
    root: Path,
    progress_cb: Callable[[int, int, str], None] | None = None,
    log_cb: Callable[[str, str], None] | None = None,
    duplicates: dict[str, list[Path]] | None = None,
) -> dict[str, ADR]:
    """Parse every ADR under ``root``.

    Two documents resolving to one canonical id is a defect, never a silent
    overwrite: the first keeps the key, every later one is recorded in
    ``duplicates`` (id -> [all paths]) for the graph to report (ADR-3460).
    """
    adrs: dict[str, ADR] = {}
    stem_ids: dict[str, str] = {}  # every parsed file, duplicates included
    md_files = []
    for path in sorted(root.rglob("*.md")):
        if path.name.lower() in _NOT_ADR_NAMES:
            continue
        md_files.append(path)
        
    total = len(md_files)
    for i, path in enumerate(md_files):
        if progress_cb:
            progress_cb(i, total, path.name)
        adr = parse_file(path, log_cb=log_cb)
        stem_ids[path.stem] = adr.id
        if adr.id in adrs:
            if duplicates is not None:
                duplicates.setdefault(adr.id, [adrs[adr.id].path]).append(path)
            if log_cb:
                log_cb("warning", f"duplicate id {adr.id}: {path.name} and {adrs[adr.id].path.name}")
            continue
        adrs[adr.id] = adr
    _resolve_references(adrs, stem_ids)
    return adrs


def link_stem(raw: str) -> str | None:
    """The local file a link names, as Obsidian resolves it: `x|display`, `x#heading`,
    `./x.md` -> `x`. None for a link with a directory part (`../repo/x.md`, `dir/x`):
    that names a file elsewhere, which a same-named local file must not stand in for."""
    target = raw.split("|", 1)[0].split("#", 1)[0].strip()
    target = target.removeprefix("./")
    if not target or "/" in target or ":" in target:
        return None
    return target[:-3] if target.lower().endswith(".md") else target


def _ids_derived_from(raw: str) -> set[str]:
    """Every id per-file parsing may have derived from one wikilink or href."""
    out = {canon(raw), _canon_from_href(raw)[0]}
    fn = _FILENUM.match(raw.split("|", 1)[0].strip())
    if fn:
        out.add(f"ADR-{int(fn.group(1))}")
    return {x for x in out if x}


def _resolve_references(adrs: dict[str, ADR], stem_ids: dict[str, str]) -> None:
    """A link naming an existing local file points at THAT file's id (Obsidian follows the
    name), not at an id spelled in its display text or read off its leading digits. Ids such
    a link derived are dropped unless another reference also yields them. Per-file parsing
    cannot do this: it sees one file."""
    for nid, adr in adrs.items():
        kept: set[str] = set()
        dropped: set[str] = set()
        resolved: set[str] = set()
        for raw in adr.raw_refs:
            stem = link_stem(raw)
            target = stem_ids.get(stem) if stem is not None else None
            if target is None:
                kept |= _ids_derived_from(raw)
            else:
                dropped |= _ids_derived_from(raw)
                resolved.add(target)
        stale = dropped - kept - resolved
        adr.body_refs -= stale
        adr.body_cross -= stale
        adr.body_refs |= resolved - {nid}


def resolve_aliases(adrs: dict[str, ADR], foreign_ids: frozenset[str]) -> None:
    """A local reference spelling an id no document has, but that exactly one document
    declares as an alias, points at that document.

    Never applied to a cross-repo reference (`fm_cross`/`body_cross`) or to an id that exists
    in a declared sibling root (`foreign_ids`): those name a document elsewhere, and a local
    alias must not capture them (ADR-3460 3460-SIBLING).
    """
    owners: dict[str, set[str]] = {}
    for nid, adr in adrs.items():
        for a in adr.aliases:
            cid = canon(a)
            if cid and cid not in adrs and cid not in foreign_ids:
                owners.setdefault(cid, set()).add(nid)
    by_alias = {cid: next(iter(ids)) for cid, ids in owners.items() if len(ids) == 1}
    if not by_alias:
        return
    for adr in adrs.values():
        cross = adr.fm_cross | adr.body_cross

        def remap(ids: Iterable[str], cross: set[str] = cross) -> list[str]:
            return [x if x in cross else by_alias.get(x, x) for x in ids]

        adr.fm = {k: remap(v) for k, v in adr.fm.items()}
        adr.planned = set(remap(adr.planned))
        adr.body_refs = set(remap(adr.body_refs)) - {adr.id}
