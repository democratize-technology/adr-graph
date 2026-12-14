"""Mutating operations. These edit ADR frontmatter on disk.

Kept deliberately small and reciprocity-safe: `supersede` always writes both
sides of the edge, so a reciprocity break can never be introduced by the tool.
"""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

import re
import yaml

from .parser import _FILENUM, _UUID, canon, parse_dir
from .config import get_ctx_callbacks, load_policy

_FM_PREFIX = "---\n"
_PREFIXED_CROSS_REF = re.compile(
    r"(?<![A-Za-z0-9_-])([A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*-(?:ADR|adr)-\d+(?:-[A-Z0-9]+)*)(?![A-Za-z0-9_-])"
)
# Text that is not prose and must never be rewritten (ADR-3460 NOROT): fenced code with
# backticks or tildes (an unclosed fence runs to end of document), indented code lines,
# inline code, HTML comments and HTML tags (attribute values included).
_NON_PROSE = (
    r"(?ms:^[ ]{0,3}(?P<fence>`{3,}|~{3,}).*?(?:^[ ]{0,3}(?P=fence)[`~]*[ \t]*$|\Z))"
    r"|(?m:^(?:[ ]{4}|\t).*$)"
    r"|`[^`\n]+`"
    r"|<!--[\s\S]*?-->"
    r"|<a\b[^>]*>[\s\S]*?</a>"
    r"|</?[A-Za-z][^>\n]*>"
)
_CODE_SPANS_RE = re.compile(_NON_PROSE)
_PROTECTED_SPANS_RE = re.compile(
    _NON_PROSE
    + r"|\[\[[^\[\]]+\]\]"
    r"|\[[^\]]*\]\([^)]+\)"
    r"|https?://\S+"
    r"|(?:\w[\w.-]*/)+[\w.-]+"
    r"|\b[\w.-]+\.(?:md|py|ya?ml|json|toml|tf|sh)\b"
    r"|(?m:^#+\s+.*$)"
)


def _escape_inserted_pipes_in_tables(before: str, after: str, inserted: set[str]) -> str:
    """A `|` inside a wikilink splits a Markdown table cell; Obsidian reads `\\|` there.
    Rewrites never add or remove lines, so rows are compared line by line and only the
    links this remediation inserted, on rows it changed, are escaped."""
    old_lines, new_lines = before.split("\n"), after.split("\n")
    if len(old_lines) != len(new_lines):
        raise ValueError("remediation changed the line count; refusing to post-process tables")
    out = []
    for old, new in zip(old_lines, new_lines):
        if new != old and new.lstrip().startswith("|"):
            for link in inserted:
                new = new.replace(link, link.replace("|", "\\|"))
        out.append(new)
    return "\n".join(out)


def _split_raw_frontmatter(text: str) -> tuple[str | None, str]:
    """Return ``(raw_frontmatter_with_delimiters, body)`` without re-serializing YAML."""
    if not text.startswith(_FM_PREFIX):
        return None, text
    end = text.find("\n---", len(_FM_PREFIX))
    if end == -1:
        raise ValueError("Unclosed YAML frontmatter delimiter")
    raw_yaml = text[len(_FM_PREFIX) : end]
    parsed = yaml.safe_load(raw_yaml)
    if parsed is not None and not isinstance(parsed, dict):
        raise ValueError("YAML frontmatter must parse to a mapping")
    close_end = end + 4
    if close_end < len(text) and text[close_end] == "\n":
        close_end += 1
    return text[:close_end], text[close_end:]


def _load(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    if text.startswith(_FM_PREFIX):
        end = text.find("\n---", len(_FM_PREFIX))
        if end == -1:
            raise ValueError(f"Unclosed YAML frontmatter in {path}")
        meta = yaml.safe_load(text[len(_FM_PREFIX) : end]) or {}
        if not isinstance(meta, dict):
            raise ValueError(f"YAML frontmatter in {path} is not a mapping")
        body = text[end + 4 :]
        if body.startswith("\n"):
            body = body[1:]
        return meta, body
    return {}, text


def _render_doc(meta: dict, body: str) -> str:
    fm = yaml.safe_dump(meta, sort_keys=False, default_flow_style=False, allow_unicode=True, width=10**6).strip()
    reparsed = yaml.safe_load(fm) or {}
    if reparsed != meta:
        raise ValueError("YAML frontmatter failed round-trip verification")
    return f"---\n{fm}\n---\n\n{body.lstrip()}"


def _reassemble_preserving_frontmatter(raw_fm: str | None, meta: dict, body: str) -> str:
    if raw_fm is None:
        return _render_doc(meta, body)
    sep = "" if raw_fm.endswith("\n\n") or body.startswith("\n") else "\n"
    return f"{raw_fm}{sep}{body.lstrip()}" if not body.startswith("\n") else f"{raw_fm}{body}"


def _replace_outside_spans(
    text: str,
    protected_re: re.Pattern[str],
    target_re: re.Pattern[str],
    replacement: str,
) -> str:
    out: list[str] = []
    pos = 0
    for match in protected_re.finditer(text):
        if match.start() > pos:
            out.append(target_re.sub(replacement, text[pos : match.start()]))
        out.append(match.group(0))
        pos = match.end()
    if pos < len(text):
        out.append(target_re.sub(replacement, text[pos:]))
    return "".join(out)


def _insert_into_references_section(body: str, added_links: list[str]) -> str:
    block = "\n".join(added_links)
    for heading in ("## References", "## Related"):
        m = re.search(rf"(?m)^{re.escape(heading)}\s*$", body)
        if m:
            next_h = re.search(r"(?m)^##\s+", body[m.end() :])
            if next_h:
                insert_at = m.end() + next_h.start()
                prefix = body[:insert_at].rstrip("\n")
                suffix = body[insert_at:]
                return f"{prefix}\n{block}\n\n{suffix}"
            return f"{body.rstrip()}\n{block}\n"
    return f"{body.rstrip()}\n\n## References\n\n{block}\n"


def _unified_diff(path: Path, old_text: str, new_text: str) -> str:
    return "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{path.name}",
            tofile=f"b/{path.name}",
        )
    )


def _write(path: Path, meta: dict, body: str) -> None:
    path.write_text(_render_doc(meta, body), encoding="utf-8")


def _append_unique(meta: dict, key: str, value: str) -> bool:
    cur = meta.get(key)
    items = [] if cur is None else (list(cur) if isinstance(cur, list) else [cur])
    if any(canon(x) == value for x in items):
        return False
    items.append(value)
    meta[key] = items
    return True


def supersede(root: Path, superseding: str, superseded: str) -> dict:
    a, b = canon(superseding), canon(superseded)
    if not a or not b:
        return {"ok": False, "error": "could not parse ADR ids"}
    paths = {adr.id: adr.path for adr in parse_dir(root).values()}
    if a not in paths or b not in paths:
        missing = [x for x in (a, b) if x not in paths]
        return {"ok": False, "error": f"unknown ADR(s): {missing}"}
    changed = []
    ma, ba = _load(paths[a])
    if _append_unique(ma, "supersedes", b):
        _write(paths[a], ma, ba)
        changed.append(f"{a}.supersedes += {b}")
    mb, bb = _load(paths[b])
    if _append_unique(mb, "superseded_by", a):
        _write(paths[b], mb, bb)
        changed.append(f"{b}.superseded_by += {a}")
    return {"ok": True, "changed": changed}


def reconcile_related(root: Path, adr_id: str | None = None, apply: bool = False) -> dict:
    adrs = parse_dir(root)
    nodes = set(adrs)
    targets = [canon(adr_id)] if adr_id else list(adrs)
    proposals = []
    for nid in targets:
        adr = adrs.get(nid)
        if not adr:
            continue
        typed = set(adr.fm.get("supersedes", [])) | set(adr.fm.get("superseded_by", []))
        existing = set(adr.fm.get("related", []))
        body_local = (adr.body_refs & nodes) - typed - {nid}
        additions = sorted(body_local - existing, key=lambda x: int(x.split("-")[-1]))
        if not additions:
            continue
        proposals.append({"adr": nid, "add_to_related": additions})
        if apply:
            meta, body = _load(adr.path)
            for cid in additions:
                _append_unique(meta, "related", cid)
            _write(adr.path, meta, body)
    return {"ok": True, "applied": apply, "proposals": proposals}


def set_status(root: Path, adr_id: str, status: str) -> dict[str, Any]:
    a = canon(adr_id)
    if not a:
        return {"ok": False, "error": "could not parse ADR id"}
    paths = {adr.id: adr.path for adr in parse_dir(root).values()}
    if a not in paths:
        return {"ok": False, "error": f"unknown ADR: {a}"}

    meta, body = _load(paths[a])
    status = status.strip().lower()
    meta["status"] = status
    _write(paths[a], meta, body)
    return {"ok": True, "changed": f"{a}.status = {status}"}


def rename(root: Path, old: str, new: str, dry_run: bool = True) -> dict[str, Any]:
    old_id = canon(old)
    new_id = canon(new)
    if not old_id or not new_id:
        return {"ok": False, "error": "Invalid ADR ID format"}

    adrs = parse_dir(root)
    if old_id not in adrs:
        return {"ok": False, "error": f"ADR {old_id} not found"}
    if new_id in adrs:
        return {"ok": False, "error": f"Target ADR {new_id} already exists"}
    if old_id.startswith("ADR-") != new_id.startswith("ADR-"):
        # References are rewritten per scheme (integer pattern vs UUID stem); a cross-scheme
        # rename would move the file and leave every `ADR-n` reference and the id itself behind.
        return {"ok": False, "error": f"cannot rename {old_id} to {new_id}: integer and UUID ids are different schemes"}

    old_adr = adrs[old_id]
    old_path = old_adr.path
    old_num = old_adr.num
    # Only an 'ADR-' prefix denotes an integer id: a UUID's second segment can
    # be all digits (e.g. e491aa8e-3205-...) and must not be misread as one.
    _seg = new_id.split("-")[1] if new_id.startswith("ADR-") else ""
    new_num = int(_seg) if _seg.isdigit() else None  # None for UUID-keyed corpora

    m = _FILENUM.match(old_path.name)
    if m and new_num is not None:
        old_num_str = m.group(0)
        new_num_str = str(new_num).zfill(len(old_num_str))
        new_name = old_path.name.replace(old_num_str, new_num_str, 1)
    else:
        new_name = old_path.name.replace(old_id, new_id)
        if new_name == old_path.name:
            new_name = f"{new_id.lower()}-{old_path.name}"

    new_path = old_path.parent / new_name
    if new_path.exists() and new_path != old_path:
        return {"ok": False, "error": f"Target file {new_name} already exists"}

    changes = []
    if new_num is not None:
        pattern = re.compile(rf"\bADR-0*{old_num}\b", re.IGNORECASE)
    else:
        # UUID-keyed corpora: ids are rewritten via stem replacement below.
        pattern = re.compile(r"(?!)")

    def repl(match):
        orig = match.group(0)
        digits = [c for c in orig if c.isdigit()]
        prefix = "ADR-" if orig.startswith("ADR") else "adr-"
        return f"{prefix}{str(new_num).zfill(len(digits))}"

    old_stem = old_path.stem
    new_stem = new_path.stem
    stem_pattern = re.compile(rf"\b{re.escape(old_stem)}\b")

    def replace_id_in_str(s: str) -> str:
        res = pattern.sub(repl, s)
        res = stem_pattern.sub(new_stem, res)
        return res

    for nid, adr in adrs.items():
        meta, body = _load(adr.path)
        file_changed = False

        for key in ["id", "supersedes", "superseded_by", "related", "planned", "forward_refs"]:
            if key in meta:
                val = meta[key]
                if isinstance(val, list):
                    new_list = []
                    changed_list = False
                    for item in val:
                        s_orig = str(item)
                        s_new = replace_id_in_str(s_orig)
                        new_list.append(s_new)
                        if s_new != s_orig:
                            changed_list = True
                    if changed_list:
                        meta[key] = new_list
                        file_changed = True
                else:
                    s_orig = str(val)
                    s_new = replace_id_in_str(s_orig)
                    if s_new != s_orig:
                        meta[key] = s_new
                        file_changed = True

        new_body = pattern.sub(repl, body)
        new_body = stem_pattern.sub(new_stem, new_body)
        if new_body != body:
            file_changed = True

        if nid == old_id:
            changes.append(f"rename file: {adr.path.name} -> {new_name}")
            changes.append(f"update content in {new_name}")
            if not dry_run:
                _write(new_path, meta, new_body)
                if old_path != new_path:
                    old_path.unlink()
        else:
            if file_changed:
                changes.append(f"update references in {adr.path.name}")
                if not dry_run:
                    _write(adr.path, meta, new_body)

    return {"ok": True, "dry_run": dry_run, "changes": changes}


_SLUG_MAX = 60
TODO_MARKER = "TODO(adr-graph)"
# `status` is written bare and read back as a keyword, so only keyword shapes are accepted.
_STATUS = re.compile(r"[a-z][a-z0-9_-]*")
# A scalar is written unquoted only if it has this shape AND reads back as the same string
# (bare `null`, `yes`, `123` would load as None/True/int).
_BARE = re.compile(r"[\w./-]+")


def slugify(text: str, max_len: int = _SLUG_MAX) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    if len(text) > max_len:
        cut = text[:max_len]
        # end on a word boundary unless the first word alone exceeds the cap
        text = cut.rsplit("-", 1)[0] if "-" in cut and text[max_len] != "-" else cut
        text = text.strip("-")
    return text


def _first_sentence(text: str, max_len: int = 160) -> str:
    """First sentence of `text`, whitespace-collapsed; cut at a word boundary, never mid-word."""
    flat = " ".join(text.split())
    if not flat:
        return ""
    m = re.search(r"[.!?](?=\s|$)", flat)
    sentence = flat[: m.end()] if m else flat
    if len(sentence) > max_len:
        sentence = sentence[:max_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return sentence


def _q(value: str) -> str:
    """A double-quoted YAML scalar, whitespace-collapsed. PyYAML does the escaping, so quotes,
    backslashes and characters YAML forbids raw (DEL, C1 controls) round-trip intact."""
    return yaml.safe_dump(" ".join(value.split()), default_style='"', allow_unicode=True, width=10**6).rstrip("\n")


def _scalar(value: str) -> str:
    """`value` bare when that reads back as the same string, otherwise double-quoted."""
    if _BARE.fullmatch(value) and yaml.safe_load(value) == value:
        return value
    return _q(value)


def _scaffold_frontmatter(meta: dict) -> str:
    """Render frontmatter in the corpus house shape: quoted free text, flow aliases, block code_paths."""
    lines = ["---"]
    lines.append(f"id: {meta['id']}")
    lines.append(f"type: {meta['type']}")
    lines.append(f"title: {_q(meta['title'])}")
    lines.append(f"description: {_q(meta['description'])}")
    lines.append(f"status: {meta['status']}")
    lines.append(f"aliases: [{', '.join(_scalar(a) for a in meta['aliases'])}]")
    if meta.get("tags"):
        lines.append(f"tags: [{', '.join(_scalar(t) for t in meta['tags'])}]")
    if meta.get("code_paths"):
        lines.append("code_paths:")
        lines.extend(f"  - {_scalar(p)}" for p in meta["code_paths"])
    lines.append(f"timestamp: {meta['timestamp']}")
    if meta.get("related"):
        lines.append("related:")
        lines.extend(f"  - {r}" for r in meta["related"])
    lines.append("---")
    return "\n".join(lines) + "\n"


def propose(
    root: Path,
    title: str,
    status: str = "proposed",
    context: str = "",
    tags: list[str] | None = None,
    description: str = "",
    decision: str = "",
    related: list[str] | None = None,
    code_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Scaffold the next ADR in the corpus.

    Anything not supplied is written as a `TODO(adr-graph)` marker, never as plausible-looking
    placeholder text; `validate` flags the markers (a defect once the ADR leaves seed status).
    """
    import datetime
    import uuid

    adrs = parse_dir(root)
    policy = load_policy(root)
    # Id scheme is decided by declaration, not inferred from the files: a policy node
    # parses as an integer-numbered node (0000-policy.md -> ADR-0), so inference misfires.
    namespace: uuid.UUID | None = None
    if policy.id_namespace:
        try:
            namespace = uuid.UUID(policy.id_namespace)
        except ValueError:
            return {
                "ok": False,
                "error": f"policy {policy.source}: id_namespace {policy.id_namespace!r} is not a UUID",
            }
    elif any(_UUID.match(adr.id) for adr in adrs.values()):
        return {
            "ok": False,
            "error": "corpus contains UUID-keyed ADRs but its policy declares no id_namespace; "
            "declare one so new ids derive from it instead of starting an integer sequence",
        }

    next_num: int | None
    if namespace is not None:
        next_num = None
    else:
        next_num = max([adr.num for adr in adrs.values()] + [0]) + 1

    related_ids: list[str] = []
    for r in related or []:
        cid = canon(r)
        if not cid:
            return {"ok": False, "error": f"could not parse related ADR id: {r!r}"}
        if cid not in adrs:
            return {"ok": False, "error": f"unknown related ADR: {cid}"}
        if cid not in related_ids:
            related_ids.append(cid)

    status = status.strip().lower()
    if not _STATUS.fullmatch(status):
        return {"ok": False, "error": f"status must be a single keyword such as 'proposed', got {status!r}"}
    slug = slugify(title)
    if not slug:
        return {"ok": False, "error": f"title {title!r} has no letters or digits to build a file name from"}
    if namespace is not None:
        new_id = str(uuid.uuid5(namespace, slug))
        if new_id in adrs:
            return {
                "ok": False,
                "error": f"{new_id} (uuid5 of slug {slug!r}) already exists in {adrs[new_id].path.name}; "
                "titles must be unique in a UUID-keyed corpus",
            }
        filename = f"{new_id}.md"
    else:
        new_id = f"ADR-{next_num}"
        padding = 3
        for adr in adrs.values():
            m = _FILENUM.match(adr.path.name)
            if m:
                padding = max(padding, len(m.group(0)))
        filename = f"{str(next_num).zfill(padding)}-{slug}.md"
    file_path = root / filename

    if file_path.exists():
        if next_num is None:
            filename = f"{new_id}-{int(datetime.datetime.now().timestamp())}.md"
        else:
            filename = f"{str(next_num).zfill(padding)}-{slug}-{int(datetime.datetime.now().timestamp())}.md"
        file_path = root / filename

    meta = {
        "id": new_id,
        "type": "adr",
        "title": title,
        "description": " ".join(description.split()) or _first_sentence(context) or f"{TODO_MARKER}: one-sentence description",
        "status": status,
        "aliases": [slug] if next_num is None else list(dict.fromkeys([new_id, f"ADR-{str(next_num).zfill(padding)}"])),
        "tags": [t.strip().lower() for t in tags or [] if t.strip()],
        "code_paths": [p.strip() for p in code_paths or [] if p.strip()],
        "timestamp": datetime.date.today().isoformat(),
        "related": related_ids,
    }

    heading = title if next_num is None else f"{next_num}. {title}"
    body = f"""# {heading}

## Context and Problem Statement

{context.strip() or f"{TODO_MARKER}: describe the context and the problem."}

## Decision Drivers

{TODO_MARKER}: list the forces behind this decision.

## Considered Options

{TODO_MARKER}: list the options weighed.

## Decision Outcome

{decision.strip() or f"{TODO_MARKER}: state the chosen option and why."}
"""
    if related_ids:
        # [[stem|id]]: Obsidian resolves the file name, whatever aliases the target declares.
        body += "\n## Related\n\n" + ", ".join(f"[[{adrs[r].path.stem}|{r}]]" for r in related_ids) + "\n"

    file_path.write_text(_scaffold_frontmatter(meta) + "\n" + body, encoding="utf-8")
    return {
        "ok": True,
        "adr_id": new_id,
        "filename": filename,
        "path": str(file_path),
        "todo_sections": body.count(TODO_MARKER) + (1 if TODO_MARKER in meta["description"] else 0),
    }


_OKF_FIELD_ORDER = ["id", "type", "title", "description", "resource", "status", "tags", "timestamp"]


def _ordered_meta(meta: dict) -> dict:
    """Return meta dict with OKF-recommended field ordering."""
    ordered = {}
    for key in _OKF_FIELD_ORDER:
        if key in meta:
            ordered[key] = meta[key]
    for key, val in meta.items():
        if key not in ordered:
            ordered[key] = val
    return ordered


def _write_okf(path: Path, meta: dict, body: str) -> None:
    """Write frontmatter with OKF field ordering."""
    _write(path, _ordered_meta(meta), body)


def _synthesize_description(body: str) -> str:
    """Extract a one-line description from the first substantive body paragraph.

    Skips headings, list items, table rows, blockquotes, and horizontal rules.
    """
    for line in body.strip().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Skip headings, list items, blockquotes, table rows/separators, horizontal rules
        if stripped[0] in "#*->+|" or re.match(r'^\d+\.\s', stripped) or re.match(r'^-{3,}$|^\*{3,}$|^_{3,}$', stripped):
            continue
        # Strip markdown links and emphasis
        desc = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', stripped)
        desc = re.sub(r'[*_`]+', '', desc)
        desc = desc.strip()
        if len(desc) > 10:
            return desc[:160] + ("..." if len(desc) > 160 else "")
    return ""


def _generate_index(root: Path, adrs: dict) -> str:
    """Generate an OKF §6 index.md with §11 version declaration.

    Per §11 the root index.md is the one place frontmatter is permitted
    in an index file, specifically to declare okf_version.
    """
    parts = ["---\nokf_version: '0.1'\n---\n"]
    parts.append("# Architecture Decision Records\n")
    by_status: dict[str, list] = {}
    for adr in sorted(adrs.values(), key=lambda a: a.num):
        s = adr.status or "uncategorized"
        by_status.setdefault(s, []).append(adr)
    status_order = ["accepted", "proposed", "draft", "deprecated", "superseded", "rejected"]
    for status in status_order:
        group = by_status.pop(status, [])
        if group:
            parts.append(f"\n## {status.title()}\n")
            for a in group:
                desc = f" - {a.description}" if a.description else ""
                # Convert path to POSIX style for markdown links
                rel_path = a.path.relative_to(root).as_posix()
                parts.append(f"* [{a.title}](./{rel_path}){desc}")
    for status, group in sorted(by_status.items()):
        if group:
            parts.append(f"\n## {status.title()}\n")
            for a in group:
                desc = f" - {a.description}" if a.description else ""
                rel_path = a.path.relative_to(root).as_posix()
                parts.append(f"* [{a.title}](./{rel_path}){desc}")
    parts.append("")
    return "\n".join(parts)


async def migrate_okf(root: Path, dry_run: bool = True, ctx: Any = None) -> dict[str, Any]:
    """Migrate ADR corpus to OKF v0.1 conformance.

    Ensures type fields, converts date→timestamp, synthesizes missing
    descriptions, generates index.md. Dry-run by default.
    """
    progress_cb, log_cb = get_ctx_callbacks(ctx)
    adrs = parse_dir(root, progress_cb=progress_cb, log_cb=log_cb)
    file_changes: list[dict[str, Any]] = []

    total = len(adrs)
    for i, (nid, adr) in enumerate(sorted(adrs.items(), key=lambda x: x[1].num)):
        if ctx:
            await ctx.report_progress(i, total)
        meta, body = _load(adr.path)
        changes: list[str] = []

        # Ensure type field (don't overwrite existing non-empty types per OKF §4.1)
        if not meta.get("type"):
            meta["type"] = "adr"
            changes.append("added type: adr")

        # Convert legacy date → timestamp
        if "date" in meta and "timestamp" not in meta:
            meta["timestamp"] = meta.pop("date")
            changes.append("converted date → timestamp")

        # Ensure id field
        if "id" not in meta:
            meta["id"] = adr.id
            changes.append(f"added id: {adr.id}")

        # Ensure title field
        if not meta.get("title"):
            meta["title"] = adr.title
            changes.append(f"added title: {adr.title}")

        # Synthesize description if missing
        if not meta.get("description"):
            desc = _synthesize_description(body)
            if desc:
                meta["description"] = desc
                changes.append("synthesized description")

        if changes:
            if ctx:
                await ctx.info(f"[{nid}] " + ", ".join(changes))
            if not dry_run:
                _write_okf(adr.path, meta, body)
            file_changes.append({"adr": nid, "file": adr.path.name, "changes": changes})

    if ctx:
        await ctx.report_progress(total, total)

    # Generate index.md
    index_path = root / "index.md"
    index_existed = index_path.exists()
    if not dry_run:
        # Re-parse to pick up any written changes
        adrs = parse_dir(root, progress_cb=progress_cb, log_cb=log_cb)
    index_content = _generate_index(root, adrs)
    if not dry_run:
        index_path.write_text(index_content, encoding="utf-8")

    # Build conformance summary
    from .graph import Graph
    g = Graph.build(root, progress_cb=progress_cb, log_cb=log_cb)
    conformance = g.okf_conformance()

    return {
        "ok": True,
        "dry_run": dry_run,
        "files_changed": len(file_changes),
        "changes": file_changes,
        "index_md": "would update" if dry_run else ("updated" if index_existed else "created"),
        "conformance": conformance,
    }


async def remediate_dark_nodes(root: Path, dry_run: bool = True, ctx: Any = None) -> dict[str, Any]:
    """Find plain-text ADR references or malformed wikilinks and convert them to valid wikilinks.

    Per ADR-3460 (3460-NOROT): never writes a wikilink whose target is absent
    from this corpus; cross-root and unresolved mentions stay prose and are
    reported in ``skipped_unresolved``; unified diffs are returned in ``diffs``.
    """
    from .graph import Graph
    progress_cb, log_cb = get_ctx_callbacks(ctx)
    g = Graph.build(root, progress_cb=progress_cb, log_cb=log_cb)
    # dark_nodes() holds links only; prose mentions are split into unlinked_mentions()
    # (target in this corpus) and foreign_mentions() (not here: reported, never linked)
    dark = g.dark_nodes() + g.unlinked_mentions(include_linked=True) + [(n, raw, "unresolved") for n, raw, _ in g.foreign_mentions()]

    by_adr: dict[str, list[tuple[str, str]]] = {}
    for nid, raw, intended in dark:
        by_adr.setdefault(nid, []).append((raw, intended))

    changes: list[str] = []
    skipped_unresolved: list[dict[str, str]] = []
    diffs: dict[str, str] = {}

    for nid, adr in sorted(g.adrs.items()):
        _, raw_body = _load(adr.path)
        for pref in sorted(set(_PREFIXED_CROSS_REF.findall(raw_body))):
            skipped_unresolved.append(
                {"adr": nid, "raw_ref": pref, "intended_id": canon(pref) or "unresolved", "reason": "cross_root"}
            )

    total = len(by_adr)
    for i, (nid, issues) in enumerate(sorted(by_adr.items())):
        if ctx:
            await ctx.report_progress(i, total)
        if nid not in g.adrs:
            continue
        path = g.adrs[nid].path
        orig_text = path.read_text(encoding="utf-8")
        raw_fm, body = _split_raw_frontmatter(orig_text)
        meta, _ = _load(path)

        file_changed = False
        body_before = body
        inserted: set[str] = set()

        for raw, intended in issues:
            if intended != "unresolved" and intended in g.adrs:
                target_adr = g.adrs[intended]
                correct_wiki = f"[[{target_adr.path.stem}|{target_adr.id}]]"
                inserted.add(correct_wiki)

                if raw != f"{target_adr.path.stem}|{target_adr.id}" and f"[[{raw}]]" in body:
                    malformed_re = re.compile(re.escape(f"[[{raw}]]"))
                    updated_wiki = _replace_outside_spans(body, _CODE_SPANS_RE, malformed_re, correct_wiki)
                    if updated_wiki != body:
                        body = updated_wiki
                        file_changed = True

                # not inside a longer token or a file name (ADR-1.md); a sentence-final period is prose
                prose_re = re.compile(r"(?<![A-Za-z0-9_/-])" + re.escape(raw) + r"(?![-A-Za-z0-9_/]|\.[A-Za-z0-9])")
                updated_prose = _replace_outside_spans(body, _PROTECTED_SPANS_RE, prose_re, correct_wiki)
                if updated_prose != body:
                    body = updated_prose
                    file_changed = True
            else:
                cid = canon(raw)
                reason = "cross_root" if (cid and cid in g.sibling_ids) else "unresolved"
                skipped_unresolved.append(
                    {"adr": nid, "raw_ref": raw, "intended_id": cid or intended, "reason": reason}
                )

        if file_changed:
            body = _escape_inserted_pipes_in_tables(body_before, body, inserted)
            new_text = _reassemble_preserving_frontmatter(raw_fm, meta, body)
            diff_text = _unified_diff(path, orig_text, new_text)
            if not diff_text:
                continue  # a rewrite that changes no byte fixed nothing; never report it as fixed
            diffs[path.name] = diff_text
            msg = f"Fixed dark nodes in {nid}"
            changes.append(msg)
            if ctx:
                await ctx.info(msg)
            if not dry_run:
                path.write_text(new_text, encoding="utf-8")

    if ctx:
        await ctx.report_progress(total, total)

    return {
        "ok": True,
        "dry_run": dry_run,
        "changes": changes,
        "remediated_count": len(changes),
        "skipped_unresolved": skipped_unresolved,
        "diffs": diffs,
    }


async def remediate_drift(root: Path, dry_run: bool = True, ctx: Any = None) -> dict[str, Any]:
    """Find nodes where frontmatter typed edges exist but are missing from body links (drift),
    and append them to the body as wikilinks.

    Per ADR-3460 (3460-NOROT): never writes a wikilink whose target is absent
    from this corpus; unresolved/cross-root targets are reported in
    ``skipped_unresolved`` and unified diffs are returned in ``diffs``.
    """
    from .graph import Graph
    progress_cb, log_cb = get_ctx_callbacks(ctx)
    g = Graph.build(root, progress_cb=progress_cb, log_cb=log_cb)
    drifts = g.drift()

    changes: list[str] = []
    skipped_unresolved: list[dict[str, str]] = []
    diffs: dict[str, str] = {}

    for nid, adr in sorted(g.adrs.items()):
        fm_all: set[str] = set()
        for key in ("supersedes", "superseded_by", "related"):
            fm_all.update(adr.fm.get(key) or [])
        for c in sorted(fm_all - set(g.adrs) - {nid}):
            reason = "cross_root" if c in g.sibling_ids else "unresolved"
            skipped_unresolved.append({"adr": nid, "target": c, "reason": reason})

    total = len(drifts)
    for i, (nid, only_fm, _only_body) in enumerate(drifts):
        if ctx:
            await ctx.report_progress(i, total)
        if not only_fm or nid not in g.adrs:
            continue

        path = g.adrs[nid].path
        orig_text = path.read_text(encoding="utf-8")
        raw_fm, body = _split_raw_frontmatter(orig_text)
        meta, _ = _load(path)

        added_links: list[str] = []
        for c in only_fm:
            if c in g.adrs:
                target_id = g.adrs[c].id
                stem = g.adrs[c].path.stem
                added_links.append(f"- [[{stem}|{target_id}]]")

        if not added_links:
            continue

        new_body = _insert_into_references_section(body, added_links)
        new_text = _reassemble_preserving_frontmatter(raw_fm, meta, new_body)
        diff_text = _unified_diff(path, orig_text, new_text)
        if diff_text:
            diffs[path.name] = diff_text

        msg = f"Fixed drift in {nid}: added {len(added_links)} missing body links"
        changes.append(msg)
        if ctx:
            await ctx.info(msg)
        if not dry_run:
            path.write_text(new_text, encoding="utf-8")

    if ctx:
        await ctx.report_progress(total, total)

    return {
        "ok": True,
        "dry_run": dry_run,
        "changes": changes,
        "remediated_count": len(changes),
        "skipped_unresolved": skipped_unresolved,
        "diffs": diffs,
    }

async def remediate_dead_links(root: Path, dry_run: bool = True, ctx: Any = None) -> dict[str, Any]:
    """Find and remove references to non-existent ADRs from both frontmatter and body."""
    from .graph import Graph
    progress_cb, log_cb = get_ctx_callbacks(ctx)
    g = Graph.build(root, progress_cb=progress_cb, log_cb=log_cb)
    rep = g.report()
    dead_links = rep.get("defects", {}).get("broken_dead_links", [])
    
    changes = []
    
    by_source = {}
    for link in dead_links:
        src = link["from"]
        dst = link["to"]
        if src not in by_source:
            by_source[src] = []
        by_source[src].append(dst)
        
    total = len(by_source)
    for i, (src, dead_targets) in enumerate(by_source.items()):
        if ctx:
            await ctx.report_progress(i, total)
        if src not in g.adrs:
            continue
        path = g.adrs[src].path
        meta, body = _load(path)
        
        fm_changed = False
        for key in ["related", "supersedes", "superseded_by"]:
            if key in meta:
                val = meta[key]
                if isinstance(val, list):
                    new_val = []
                    for x in val:
                        target_id = f"ADR-{x}" if str(x).isdigit() else str(x)
                        if target_id not in dead_targets:
                            new_val.append(x)
                    if len(new_val) != len(val):
                        meta[key] = new_val if len(new_val) > 0 else []
                        fm_changed = True
                elif isinstance(val, str):
                    target_id = f"ADR-{val}" if str(val).isdigit() else str(val)
                    if target_id in dead_targets:
                        del meta[key]
                        fm_changed = True
                    
        body_lines = body.split('\n')
        new_lines = []
        body_changed = False
        for line in body_lines:
            line_changed = False
            for target in dead_targets:
                target_num = target.replace("ADR-", "")
                if f"[[{target}]]" in line or f"[{target}]" in line or target in line or f"ADR-{target_num}" in line:
                    line_changed = True
            
            if line_changed and line.strip().startswith("- "):
                body_changed = True
                continue 
            elif line_changed:
                for target in dead_targets:
                    target_num = target.replace("ADR-", "")
                    if f"[[{target}]]" in line:
                        line = line.replace(f"[[{target}]]", f"{target}")
                        body_changed = True
                    import re
                    pattern = r'\[([^\]]+)\]\([^\)]*' + target_num + r'[^\)]*\)'
                    new_line = re.sub(pattern, r'\1', line)
                    if new_line != line:
                        line = new_line
                        body_changed = True
                new_lines.append(line)
            else:
                new_lines.append(line)
                
        if fm_changed or body_changed:
            msg = f"Removed dead links to {dead_targets} from {src}"
            changes.append(msg)
            if ctx:
                await ctx.info(msg)
            if not dry_run:
                _write(path, meta, "\n".join(new_lines))
                
    if ctx:
        await ctx.report_progress(total, total)

    return {"ok": True, "dry_run": dry_run, "changes": changes, "remediated_count": len(changes)}
