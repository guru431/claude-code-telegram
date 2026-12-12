#!/usr/bin/env python3
"""Sync config/projects.yaml with actual directories in APPROVED_DIRECTORY.

Additive by default: adds newly discovered directories and never drops an entry
whose directory still exists on disk. Pass --prune to also drop entries whose
directory is gone. Preserves manually set slug/name/enabled for existing entries.

Exit codes: 0 - no changes, 3 - projects.yaml was rewritten (the .cmd wrapper
restarts the bot on it), 1 - error. Not 2: argparse exits with 2 on a usage
error, which would then look like a change.
"""

import argparse
import os
import sys
from pathlib import Path

import yaml
from dotenv import dotenv_values

# Run standalone (python scripts/sync_projects_yaml.py) but still share the
# canonical slug and name generators and the directory scanner with
# src/projects/discovery.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.projects.discovery import (  # noqa: E402
    covered_parent_keys,
    display_name,
    iter_project_dirs,
    path_dedupe_key,
    read_registry_bytes,
)
from src.projects.discovery import slugify as slug_from_path  # noqa: E402
from src.projects.discovery import (  # noqa: E402
    write_yaml_atomic,
)
from src.projects.registry import load_project_registry, parse_enabled  # noqa: E402


def scan_directories(approved_dir: Path) -> list[str]:
    """Find top-level project directories (those with .git).

    Candidate directories come from the shared scanner in discovery.py so both
    writers of projects.yaml agree on what exists; requiring .git is this
    script's own extra filter for *registering new* projects.
    """
    return [
        entry.name
        for entry in iter_project_dirs(approved_dir)
        if (entry / ".git").exists()
    ]


def _unique(candidate: str, taken: set[str], suffix: str = "-{n}") -> str:
    """Return ``candidate`` made unique against ``taken`` and record it."""
    value = candidate
    counter = 2
    while value in taken:
        value = candidate + suffix.format(n=counter)
        counter += 1
    taken.add(value)
    return value


def sync(
    config_path: Path, approved_dir: Path, prune: bool = False, *, dry_run: bool = False
) -> bool:
    """Sync projects.yaml with filesystem. Returns True if changes were made."""
    approved_root = approved_dir.resolve()

    # Load existing config
    original = read_registry_bytes(config_path)
    data = yaml.safe_load(original or b"")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{config_path} must contain a YAML mapping")
    existing = data.get("projects", []) or []

    # Index existing entries by canonical directory identity, NOT by the raw
    # path string. The same directory can be spelled 'alpha', './alpha' or
    # 'Alpha' (on Windows); keying by the string keeps both spellings and the
    # written file then fails load_project_registry() with
    # "Duplicate project path", taking the bot down on the next startup.
    by_key: dict[str, dict] = {}
    ordered_keys: list[str] = []
    for idx, entry in enumerate(existing):
        # A hand-edited entry can be a bare string; main() reports this
        # ValueError instead of crashing with AttributeError on .get().
        if not isinstance(entry, dict):
            raise ValueError(f"Project entry at index {idx} must be an object")
        p = str(entry.get("path", "")).strip()
        key = path_dedupe_key(approved_root, p)
        if key is None:
            raise ValueError(f"Unusable project path in registry: {p!r}")
        if key in by_key:
            print(f"Dropping duplicate project path: {p}", file=sys.stderr)
            continue
        by_key[key] = entry
        ordered_keys.append(key)

    def _path_of(key: str) -> str:
        return str(by_key[key].get("path", "")).strip().replace("\\", "/")

    # Every existing entry whose directory is still on disk is preserved. The
    # scanner deliberately does not see every valid entry (nested paths, dirs
    # without .git), so dropping whatever it missed would silently delete live
    # projects -- it previously removed _boss, _other_ai and site this way.
    kept_keys = {k for k in ordered_keys if (approved_dir / _path_of(k)).is_dir()}
    stale_keys = set(ordered_keys) - kept_keys

    # Never re-add a top-level dir that a kept nested entry already covers
    # (e.g. do not add 'site' when only 'site/lingva' is registered).
    covered_parents = covered_parent_keys(
        approved_root, [_path_of(k) for k in kept_keys]
    )

    # Scan top-level directories with .git
    discovered: dict[str, str] = {}
    for name in scan_directories(approved_dir):
        key = path_dedupe_key(approved_root, name)
        if key is None or key in by_key or key in covered_parents:
            continue
        discovered.setdefault(key, name)

    all_keys = kept_keys | set(discovered)
    if not prune:
        all_keys |= stale_keys

    # Preserve the order of existing entries, append newly found ones sorted.
    ordered = [k for k in ordered_keys if k in all_keys]
    ordered += sorted(set(discovered) - set(ordered), key=lambda k: discovered[k])

    # Slug and name must be unique too: load_project_registry() rejects
    # duplicates of either, so a newly discovered directory that slugifies onto
    # an existing entry would break the same startup path as a duplicate path.
    taken_slugs = {
        str(by_key[k].get("slug", "")).strip()
        for k in ordered
        if k in by_key and str(by_key[k].get("slug", "")).strip()
    }
    taken_names = {
        str(by_key[k].get("name", "")).strip()
        for k in ordered
        if k in by_key and str(by_key[k].get("name", "")).strip()
    }

    new_projects = []
    for key in ordered:
        if key in by_key:
            new_projects.append(by_key[key])
        else:
            rel_path = discovered[key]
            new_projects.append(
                {
                    "slug": _unique(slug_from_path(rel_path), taken_slugs),
                    "name": _unique(
                        display_name(rel_path), taken_names, suffix=" ({n})"
                    ),
                    "path": rel_path,
                    "enabled": True,
                }
            )

    # Check for changes: compare full normalized content (fields + order + duplicates),
    # not just the set of paths.
    def _normalize(entry: dict) -> dict:
        path = str(entry.get("path", ""))
        return {
            "slug": str(entry.get("slug", "")),
            "name": str(entry.get("name", "")),
            "path": path,
            # Strict: bool("false") is True and would silently re-enable a
            # project the user disabled, since this dict is written back.
            "enabled": parse_enabled(entry.get("enabled", True), f"Project {path!r}"),
        }

    old_norm = [_normalize(e) for e in existing]
    new_norm = [_normalize(e) for e in new_projects]

    if old_norm == new_norm:
        print("projects.yaml is up to date, no changes needed.")
        return False

    old_paths = {e["path"] for e in old_norm}
    new_paths = {e["path"] for e in new_norm}
    added = new_paths - old_paths
    removed = old_paths - new_paths

    # Write the normalized fields over each entry instead of the bare
    # normalized dict, and keep the other top-level keys: auto-discovery writes
    # the loaded data back as is, so dropping hand-added fields here made the
    # two writers of this file undo each other.
    payload = {**data, "projects": [{**e, **_normalize(e)} for e in new_projects]}
    if dry_run:
        for entry in new_projects:
            if entry["path"] in added:
                print(
                    f"Add {entry['name']} ({entry['path']}): discovered Git working tree"
                )
        for path in sorted(removed):
            print(f"Remove {path}: directory unavailable and --prune requested")
        if not (added or removed):
            print("Normalize duplicate registry entries")
        return False

    _write_config(config_path, payload, approved_dir, original)

    if added:
        print(f"Added: {', '.join(sorted(added))}")
    if removed:
        print(f"Removed: {', '.join(sorted(removed))}")
    print(f"Updated {config_path} ({len(new_projects)} projects)")
    return True


def _write_config(
    config_path: Path, payload: dict, approved_dir: Path, original: bytes | None
) -> None:
    """Validate the candidate config, then replace the file atomically.

    The candidate is first written to a sibling temp file and loaded through the
    very loader the bot uses at startup. Writing straight over projects.yaml
    would let a config this script considers fine but the loader rejects (or a
    half-written file, if the process dies mid-dump) become the config the bot
    fails to start on.

    The candidate is validated unconditionally — including an empty project
    list, which the loader rejects outright. Skipping validation for that case
    was exactly how ``--prune`` could write a config the bot cannot start on.
    """

    def _validate(candidate: Path) -> None:
        load_project_registry(candidate, approved_dir)

    write_yaml_atomic(config_path, payload, original, validate=_validate)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Also remove entries whose directory no longer exists on disk "
        "(off by default: projects.yaml is not tracked in git)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Show the proposed changes"
    )
    args = parser.parse_args()

    # Resolve paths
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent
    env_file = project_root / ".env"
    dotenv = dotenv_values(env_file, encoding="utf-8-sig") if env_file.exists() else {}
    configured_path = os.environ.get(
        "PROJECTS_CONFIG_PATH", dotenv.get("PROJECTS_CONFIG_PATH") or ""
    ).strip()
    config_path = (
        Path(configured_path)
        if configured_path
        else project_root / "config" / "projects.yaml"
    )
    approved_dir_env = os.environ.get(
        "APPROVED_DIRECTORY", dotenv.get("APPROVED_DIRECTORY") or ""
    ).strip()

    if not approved_dir_env:
        print("ERROR: APPROVED_DIRECTORY not set", file=sys.stderr)
        sys.exit(1)

    approved_dir = Path(approved_dir_env)
    if not approved_dir.exists():
        print(
            f"ERROR: APPROVED_DIRECTORY does not exist: {approved_dir}", file=sys.stderr
        )
        sys.exit(1)

    print(f"Scanning: {approved_dir}")
    try:
        changed = sync(
            config_path, approved_dir, prune=args.prune, dry_run=args.dry_run
        )
    except (ValueError, OSError, yaml.YAMLError) as e:
        # Refuse to rewrite the file from a config we could not parse.
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    sys.exit(3 if changed else 0)


if __name__ == "__main__":
    main()
