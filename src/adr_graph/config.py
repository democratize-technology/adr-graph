"""Configuration: how the ADR corpus root is resolved.

Resolution order:
  1. explicit argument passed to a tool/CLI call
  2. ADR_GRAPH_ROOT environment variable
  3. ./docs/adr relative to the current working directory
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict


class ADRSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", env_file=".env", env_file_encoding="utf-8", extra="ignore")
    
    adr_graph_root: str = "docs/adr"

_GLOBAL_ROOT: str | None = None

def set_global_root(path: str | None) -> None:
    global _GLOBAL_ROOT
    _GLOBAL_ROOT = path

def get_global_root() -> str | None:
    return _GLOBAL_ROOT

# --- Corpus policy ----------------------------------------------------------
# Defaults match the published README contract. A corpus overrides them with a
# policy NODE: a markdown file in the root whose frontmatter carries
# `type: policy`. Deliberately NOT a sidecar outside the corpus — a sidecar that
# goes missing falls back silently, which is a gate weaker than declared and
# unobservable at the tree SHA. A policy node's absence is visible to the same
# tooling that reports dead links.

# Statuses that make an unconnected node an *intentional* frontier, not an orphan.
DEFAULT_SEED_STATUSES = frozenset({"proposed", "draft", "seed"})
# Tags that signal the same intent.
DEFAULT_SEED_TAGS = frozenset({"standalone", "frontier"})
# Subject scopes whose truth does not live in the tree, and so must declare how
# they are discharged. `commit` is the default scope and needs no discharge.
DEFAULT_SCOPES_REQUIRING_DISCHARGE = frozenset({"per-machine", "deployment"})
# Accepted ways to discharge such a scope.
DEFAULT_DISCHARGE_FORMS = frozenset({"heartbeat", "named-unverifiable"})

# By default, singletons are treated as defects (not deliberate).
# A corpus policy node can configure `disallow_singletons: false` (or specify seed_statuses/seed_tags)
# to re-enable intentional singleton frontiers.
DEFAULT_DISALLOW_SINGLETONS = True

# Back-compat module-level names (previously hardcoded; SEED_STATUSES was empty,
# which silently contradicted the README's disposition table).
SEED_STATUSES = DEFAULT_SEED_STATUSES
SEED_TAGS = DEFAULT_SEED_TAGS

_FM_SPLIT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


@dataclass(frozen=True)
class Policy:
    """Corpus disposition policy. Loaded from a policy node, else defaults."""

    disallow_singletons: bool = DEFAULT_DISALLOW_SINGLETONS
    seed_statuses: frozenset[str] = DEFAULT_SEED_STATUSES
    seed_tags: frozenset[str] = DEFAULT_SEED_TAGS
    scopes_requiring_discharge: frozenset[str] = DEFAULT_SCOPES_REQUIRING_DISCHARGE
    discharge_forms: frozenset[str] = DEFAULT_DISCHARGE_FORMS
    # Sibling ADR roots in the same product, relative to this root or absolute.
    # A corpus is per-repo: a reference to a decision living in a sibling root is
    # a documented coverage edge, NOT a dangling link. Without this, one-root
    # validation reports every cross-root reference as broken — a validator that
    # cannot say "outside my root" says "missing" instead.
    sibling_roots: tuple[str, ...] = ()
    # uuid5 namespace for UUID-keyed corpora. When set, `propose` derives every
    # new ADR's id as uuid5(id_namespace, slug); it must parse as a UUID. Empty
    # means the corpus is integer-keyed (the historical default), and `propose`
    # refuses to run on a corpus that already holds UUID-keyed ADRs.
    id_namespace: str = ""
    source: str = "defaults"

    @property
    def is_declared(self) -> bool:
        """True when a policy node supplied these values."""
        return self.source != "defaults"


def _as_frozenset(val: Any, fallback: frozenset[str]) -> frozenset[str]:
    if val is None:
        return fallback
    items = val if isinstance(val, (list, tuple, set)) else [val]
    out = {str(i).strip().lower() for i in items if str(i).strip()}
    return frozenset(out) if out else fallback


def load_policy(root: Path) -> Policy:
    """Find the corpus policy node in `root` and read its frontmatter.

    A policy node is any top-level markdown file whose frontmatter declares
    `type: policy`. Absent or unreadable, documented defaults apply and
    `Policy.source` stays "defaults" so callers can report which was used.
    """
    try:
        candidates = sorted(p for p in root.glob("*.md") if p.is_file())
    except OSError:
        return Policy()
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = _FM_SPLIT.match(text)
        if not m:
            continue
        try:
            meta = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            continue
        if not isinstance(meta, dict):
            continue
        if str(meta.get("type", "")).strip().lower() != "policy":
            continue

        disallow_singletons = DEFAULT_DISALLOW_SINGLETONS
        if "disallow_singletons" in meta:
            disallow_singletons = bool(meta.get("disallow_singletons"))
        elif "allow_intentional_singletons" in meta:
            disallow_singletons = not bool(meta.get("allow_intentional_singletons"))
        elif "seed_statuses" in meta or "seed_tags" in meta:
            disallow_singletons = False

        return Policy(
            disallow_singletons=disallow_singletons,
            seed_statuses=_as_frozenset(meta.get("seed_statuses"), DEFAULT_SEED_STATUSES),
            seed_tags=_as_frozenset(meta.get("seed_tags"), DEFAULT_SEED_TAGS),
            scopes_requiring_discharge=_as_frozenset(
                meta.get("scopes_requiring_discharge"), DEFAULT_SCOPES_REQUIRING_DISCHARGE
            ),
            discharge_forms=_as_frozenset(meta.get("discharge_forms"), DEFAULT_DISCHARGE_FORMS),
            sibling_roots=_as_paths(meta.get("sibling_roots")),
            id_namespace=str(meta.get("id_namespace") or "").strip().lower(),
            source=path.name,
        )
    return Policy()


def _as_paths(val: Any) -> tuple[str, ...]:
    if val is None:
        return ()
    items = val if isinstance(val, (list, tuple)) else [val]
    return tuple(str(i).strip() for i in items if str(i).strip())


def sibling_root_ids(root: Path, policy: Policy) -> frozenset[str]:
    """Canonical ADR ids present in the declared sibling roots."""
    return frozenset(sibling_root_index(root, policy)[0])


def _workspace_ceiling(anchor: Path) -> Path:
    """Return the workspace ceiling (at most 3 levels above ``anchor``, never ``/`` unless ``anchor`` is ``/``)."""
    resolved = anchor.resolve()
    levels_up = min(3, max(0, len(resolved.parents) - 1))
    return resolved.parents[levels_up - 1] if levels_up > 0 else resolved


def sibling_root_index(
    root: Path,
    policy: Policy,
    *,
    base_root: Path | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Canonical ids in the declared sibling roots, with workspace-relative paths,
    and declared roots that do not exist or escape the workspace ceiling (ADR-3460).

    Rejects home-directory ``~`` expansion, absolute paths, paths escaping
    more than 3 levels above ``base_root or root``, and file symlinks resolving
    outside the workspace ceiling (CWE-22 / CWE-59 / CWE-200).
    """
    from .parser import parse_dir

    anchor = (base_root or root).resolve()
    ceiling = _workspace_ceiling(anchor)

    found: dict[str, list[str]] = {}
    missing: list[str] = []
    for spec in policy.sibling_roots:
        raw_spec = str(spec).strip()
        if not raw_spec or raw_spec.startswith("~") or Path(raw_spec).is_absolute():
            missing.append(raw_spec or str(spec))
            continue
        p = (anchor / raw_spec).resolve()
        if not p.is_relative_to(ceiling) or not p.is_dir():
            missing.append(raw_spec)
            continue
        sib_adrs = parse_dir(p)
        for nid, adr in sorted(sib_adrs.items()):
            if adr.type.lower() == "policy":
                continue
            try:
                resolved_adr = adr.path.resolve()
                if not resolved_adr.is_relative_to(ceiling):
                    continue
                rel_path = resolved_adr.relative_to(ceiling).as_posix()
            except (OSError, ValueError):
                continue
            found.setdefault(nid, []).append(rel_path)
    return found, missing


def resolve_root(explicit: str | None = None) -> Path:
    settings = ADRSettings()
    candidate = explicit or get_global_root() or settings.adr_graph_root
    root = Path(candidate).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"ADR root does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"ADR root is not a directory: {root}")
    return root


async def async_resolve_root(ctx: Any | None = None, explicit: str | None = None) -> Path:
    if explicit:
        return resolve_root(explicit)
    if ctx:
        try:
            roots = await ctx.request_roots()
            if roots:
                for r in roots:
                    if r.uri.startswith("file://"):
                        p = Path(r.uri[7:])
                        if (p / "docs/adr").exists():
                            return resolve_root(str(p / "docs/adr"))
                        if (p / "adr").exists():
                            return resolve_root(str(p / "adr"))
                        try:
                            return resolve_root(str(p))
                        except (FileNotFoundError, NotADirectoryError):
                            pass
        except Exception:
            pass
    return resolve_root(None)


def get_ctx_callbacks(ctx: Any | None) -> tuple[Any, Any]:
    """Helper to convert a FastMCP Context into progress and logging callbacks.
    
    Uses asyncio.create_task to invoke the async Context methods from synchronous code safely.
    """
    if not ctx:
        return None, None
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None, None

    def progress_cb(current: int, total: int, filename: str):
        loop.create_task(ctx.report_progress(current, total, message=f"Parsing {filename}"))

    def log_cb(level: str, message: str):
        if level == "warning":
            loop.create_task(ctx.warning(message))
        elif level == "error":
            loop.create_task(ctx.error(message))
        else:
            loop.create_task(ctx.info(message))

    return progress_cb, log_cb
