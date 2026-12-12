"""Auto-discovery of new project directories.

Scans APPROVED_DIRECTORY for subdirectories not yet listed in projects.yaml
and adds them automatically.
"""

import os
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import structlog
import yaml

from .registry import canonical_path_key, load_project_registry, resolve_project_path

logger = structlog.get_logger()

# Directories to skip during discovery (common non-project dirs)
SKIP_DIRS: Set[str] = {
    "__pycache__",
    ".git",
    ".venv",
    "venv",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
    ".eggs",
    "dist",
    "build",
    ".idea",
    ".vscode",
}


def slugify(name: str) -> str:
    """Convert a directory name or relative path to a URL-friendly slug.

    Underscores, path separators and any other non-alphanumeric characters
    collapse to hyphens (e.g. ``real_project`` -> ``real-project``,
    ``site/univer`` -> ``site-univer``), so slugs are consistently hyphenated.
    Leading/trailing separators are stripped.

    This is the single source of truth for slug generation: both auto-discovery
    and ``scripts/sync_projects_yaml.py`` use it so the same directory always
    yields the same slug. Slugs already present in projects.yaml are never
    recomputed (both writers dedupe by ``path``), so existing entries such as
    ``digital_me`` keep their historical slug.

    A name with no ASCII letter or digit at all (``___``, a Cyrillic name)
    gets the placeholder ``project``; both writers suffix it on collision.
    """
    slug = name.lower().strip().strip("_").strip("-")
    slug = re.sub(r"[^a-z0-9-]", "-", slug)
    slug = re.sub(r"[-]+", "-", slug)
    slug = slug.strip("-")
    return slug or "project"


def path_dedupe_key(approved_root: Path, rel_path: str) -> Optional[str]:
    """Return a canonical key identifying the directory ``rel_path`` points at.

    Registry paths are hand-editable, so the same directory can be spelled
    several ways: ``foo``, ``./foo``, ``Foo``, ``site\\lingva``, ``a/../foo``.
    Comparing the raw strings lets a second entry for the same directory slip
    into projects.yaml, which then makes ``load_project_registry`` raise
    "Duplicate project path" and takes the bot down on the next startup.

    Resolving and normalizing collapses all those spellings onto one key via
    the shared ``canonical_path_key``, which folds case only on case-insensitive
    filesystems — ``Path.resolve()`` restores the on-disk casing only for paths
    that already exist, and on Linux ``Foo`` and ``foo`` are genuinely two
    different directories.

    Returns ``None`` for paths outside the registry's approved directory.
    """
    try:
        _, resolved = resolve_project_path(approved_root, rel_path)
    except ValueError:
        return None

    return canonical_path_key(resolved)


def covered_parent_keys(approved_root: Path, rel_paths: Iterable[str]) -> Set[str]:
    """Keys of top-level directories already covered by a nested entry.

    A registered ``site/lingva`` makes ``site`` a container, not a project, so
    neither writer of projects.yaml may add ``site`` as an entry of its own.
    Only nested entries whose directory is still on disk count. Shared with
    ``scripts/sync_projects_yaml.py``; auto-discovery used to skip this check
    and registered ``site`` next to ``site/lingva``.
    """
    covered: Set[str] = set()
    for rel_path in rel_paths:
        raw = rel_path.strip().replace("\\", "/")
        parts = PurePosixPath(raw).parts
        if len(parts) > 1 and (approved_root / raw).is_dir():
            key = path_dedupe_key(approved_root, parts[0])
            if key:
                covered.add(key)
    return covered


def iter_project_dirs(approved_root: Path) -> Iterator[Path]:
    """Yield first-level directories of ``approved_root`` that may be projects.

    Single source of truth for "which directories are scan candidates", shared
    with ``scripts/sync_projects_yaml.py`` so both writers of projects.yaml
    agree on what exists. Skips symlinks (they alias a directory that is either
    already registered under its real path or lives outside the approved root),
    dot-directories and known non-project directories.

    Callers may narrow the result further; the sync script additionally
    requires a ``.git`` directory before registering a *new* project.
    """
    if not approved_root.exists():
        return

    for entry in sorted(approved_root.iterdir()):
        if entry.is_symlink():
            continue
        if not entry.is_dir():
            continue
        if entry.name.startswith("."):
            continue
        if entry.name in SKIP_DIRS:
            continue
        yield entry


def display_name(dir_name: str) -> str:
    """Display name for a newly registered project directory.

    The directory name itself, unchanged (``_boss`` stays ``_boss``). Shared
    with ``scripts/sync_projects_yaml.py`` like ``slugify``, so a new entry
    looks the same whichever writer added it; title-casing turned ``_boss``
    into `` Boss`` with a leading space.
    """
    return dir_name


def read_registry_bytes(config_path: Path) -> Optional[bytes]:
    try:
        return config_path.read_bytes()
    except FileNotFoundError:
        return None


@contextmanager
def _registry_write_lock(config_path: Path) -> Iterator[None]:
    lock_path = config_path.with_name(f".{config_path.name}.sync-lock")
    # Keep a stable lock file: unlinking it allows different processes to
    # hold locks on different files. The OS releases locks on process exit.
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"{config_path} is being updated; retry the sync") from exc
        yield


def write_yaml_atomic(
    config_path: Path,
    payload: Dict[str, Any],
    original: Optional[bytes],
    validate: Optional[Callable[[Path], None]] = None,
) -> None:
    """Dump ``payload`` to ``config_path`` atomically.

    The candidate goes to a temp file in the same directory and is moved into
    place with os.replace, so a crash mid-write cannot leave a truncated
    projects.yaml that fails to load on the next startup (which would take the
    bot down). ``validate`` gets the temp path before the swap and may raise to
    abort it.

    The temp name is unique rather than a fixed ``.tmp`` suffix: the bot's
    auto-discovery and scripts/sync_projects_yaml.py both rewrite this file, and
    a shared temp path would let one process replace the config with the other's
    half-written dump. Both writers take the same lock when comparing the
    original contents and replacing the file.
    """
    config_path = config_path.resolve()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=f"{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            yaml.dump(
                payload,
                f,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )
        if validate is not None:
            validate(tmp_path)
        with _registry_write_lock(config_path):
            if read_registry_bytes(config_path) != original:
                raise ValueError(
                    f"{config_path} changed during sync; retry with a fresh scan"
                )
            os.replace(tmp_path, config_path)
    finally:
        # A failed dump or a rejected candidate would otherwise leave a
        # truncated temp file next to projects.yaml, one per failed run.
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def discover_new_projects(
    approved_directory: Path,
    config_path: Path,
) -> Tuple[List[Dict[str, str]], int]:
    """Scan approved_directory for new project directories.

    Reads the current projects.yaml, finds subdirectories of
    approved_directory that are not yet registered, appends them,
    and writes the updated file.

    Args:
        approved_directory: Root directory to scan.
        config_path: Path to projects.yaml.

    Returns:
        Tuple of (list of newly added project dicts, total project count).
    """
    approved_root = approved_directory.resolve()

    # Load current config
    original = read_registry_bytes(config_path)
    data = yaml.safe_load(original or b"")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{config_path} must contain a YAML mapping")

    # ``or []`` and not a ``get`` default: a file with a bare ``projects:`` key
    # parses to None, which the default never covers, and the extend() below
    # would then fail with AttributeError.
    existing_projects: List[Dict[str, str]] = data.get("projects") or []

    # Collect existing paths (canonical keys) to avoid duplicates. The
    # registry dedupes by resolved absolute path, so discovery must use the same
    # notion of identity or it will append an entry that breaks the next load.
    existing_paths: Set[str] = set()
    existing_slugs: Set[str] = set()
    existing_names: Set[str] = set()
    existing_rel_paths: List[str] = []

    for idx, proj in enumerate(existing_projects):
        # A hand-edited entry can be a bare string; fail with the same message
        # load_project_registry gives instead of an AttributeError on .get().
        if not isinstance(proj, dict):
            raise ValueError(f"Project entry at index {idx} must be an object")
        p = str(proj.get("path", "")).strip()
        if p:
            existing_rel_paths.append(p)
            key = path_dedupe_key(approved_root, p)
            if key:
                existing_paths.add(key)
        s = str(proj.get("slug", "")).strip()
        if s:
            existing_slugs.add(s)
        n = str(proj.get("name", "")).strip()
        if n:
            existing_names.add(n)

    # Scan first-level subdirectories
    new_projects: List[Dict[str, str]] = []

    if not approved_root.exists():
        logger.warning(
            "Approved directory does not exist, skipping discovery",
            path=str(approved_root),
        )
        return [], len(existing_projects)

    covered_parents = covered_parent_keys(approved_root, existing_rel_paths)

    for entry in iter_project_dirs(approved_root):
        dir_name = entry.name
        rel_path = dir_name  # first-level only

        path_key = path_dedupe_key(approved_root, rel_path)
        if (
            path_key is None
            or path_key in existing_paths
            or path_key in covered_parents
        ):
            continue

        slug = slugify(dir_name)
        name = display_name(dir_name)

        # Ensure slug uniqueness
        base_slug = slug
        counter = 2
        while slug in existing_slugs:
            slug = f"{base_slug}-{counter}"
            counter += 1

        # Ensure name uniqueness
        base_name = name
        counter = 2
        while name in existing_names:
            name = f"{base_name} ({counter})"
            counter += 1

        new_entry = {
            "slug": slug,
            "name": name,
            "path": rel_path,
            "enabled": True,
        }
        new_projects.append(new_entry)
        existing_paths.add(path_key)
        existing_slugs.add(slug)
        existing_names.add(name)

    if not new_projects:
        logger.info("No new projects discovered")
        return [], len(existing_projects)

    # Append new projects and write back
    existing_projects.extend(new_projects)
    data["projects"] = existing_projects

    # Validate the candidate through the loader the bot uses at startup, the
    # same guarantee scripts/sync_projects_yaml.py gives. Both writers touch
    # this file, and auto-discovery could otherwise commit a config (a slug or
    # name colliding with an entry whose path does not resolve, so the dedupe
    # sets never saw it) that the bot refuses to start on.
    def _validate(candidate: Path) -> None:
        load_project_registry(candidate, approved_root)

    write_yaml_atomic(config_path, data, original, validate=_validate)

    logger.info(
        "New projects discovered and added to config",
        new_count=len(new_projects),
        new_slugs=[p["slug"] for p in new_projects],
        total=len(existing_projects),
    )

    return new_projects, len(existing_projects)
