"""Cross-bundle checks (`supersedes`, `after`) and `release order`.

Part of `scripts.release`, which re-exports every name here.
"""

from __future__ import annotations

import heapq
import json
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .db_targets import Target
from .release_state import StateError, app_dir_conflict, app_source_sha256, load_partial, load_state, text_sha256
from .release_base import (
    BundleStep, ReleaseError, ReleaseUsageError, SCHEMA_VERSION, _extract_ddl_candidate_objects, _validate_slug,
)
from .release_fields import check_fields, environment_problem, parse_environments
from .release_manifest import _find_explicit_create_owners, _load_and_validate_manifest, _step_text


# --- Subcommands -------------------------------------------------------------


def _load_env_state(bundle_dir: Path, slug: str, env: str) -> dict[str, Any] | None:
    try:
        return load_state(bundle_dir, slug, env)
    except StateError as exc:
        raise ReleaseError(str(exc)) from exc


def _load_env_partial(bundle_dir: Path, slug: str, env: str) -> dict[str, Any] | None:
    if env not in ("dev", "staging"):
        return None
    try:
        return load_partial(bundle_dir, slug, env)
    except StateError as exc:
        raise ReleaseError(str(exc)) from exc


def _bundle_execution_plan(steps: Sequence[BundleStep], schemas: Sequence[str]) -> list[dict[str, str]]:
    # ASHARIF 2026-12-03: apply preserves section order; verify runs grouped by schema.
    active = [step for step in steps if step.superseded_by is None]
    ordered = [step for step in active if step.section != "verify"]
    ordered.extend(step for schema in schemas for step in active if step.section == "verify" and step.schema == schema)
    return [{"file": step.rel_file, "schema": step.schema, "section": step.section} for step in ordered]


def _bundle_fingerprints(
    repo_root: Path,
    steps: Sequence[BundleStep],
    apps: Sequence[int],
    *,
    step_texts: Mapping[str, str] | None = None,
    app_dirs: Mapping[int, Path] | None = None,
) -> tuple[dict[str, str], dict[int, str]]:
    """ASHARIF 2026-11-25: current fingerprints of the applied sections (verify excluded) and of each app."""
    current = {
        s.rel_file: text_sha256(_step_text(s, step_texts))
        for s in steps
        if s.section != "verify" and s.superseded_by is None
    }
    app_shas: dict[int, str] = {}
    for app_id in apps:
        if (app_dirs or {}).get(app_id) is None:
            conflict = app_dir_conflict(repo_root, app_id)
            if conflict is not None:
                raise ReleaseError(conflict)
        app_shas[app_id] = app_source_sha256(repo_root, app_id, (app_dirs or {}).get(app_id))
    return current, app_shas


# ASHARIF 2026-11-30: cross-bundle rules. Each bundle is checked against the other bundles' release.json files
# and ORDER.txt only. Nothing here opens a database session, so check and run refuse before any SQLcl call.
ORDER_FILE = "ORDER.txt"


@dataclass
class BundleGate:
    """Outcome of the cross-bundle checks: failures refuse check and run; notes are printed and kept in JSON."""

    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    duplicate_notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _GateRefused(ReleaseError):
    """Cross-bundle refusal. check prints the gate in its plan layout; run reports it as a preflight refusal."""

    def __init__(self, gate: BundleGate, superseded: Sequence[BundleStep]) -> None:
        super().__init__("Preflight refused:\n  - " + "\n  - ".join(gate.failures))
        self.gate = gate
        self.superseded = list(superseded)


def _object_key(schema: str, object_type: str | None, object_name: str | None) -> tuple[str, str, str]:
    return (schema.upper(), (object_type or "").upper(), (object_name or "").upper())


def _same_object(a: BundleStep, b: BundleStep) -> bool:
    return _object_key(a.schema, a.object_type, a.object_name) == _object_key(b.schema, b.object_type, b.object_name)


def _after_names(manifest: Mapping[str, Any]) -> list[str]:
    raw = manifest.get("after")
    return [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []


def _dependency_slugs(manifest: Mapping[str, Any], steps: Sequence[BundleStep]) -> list[str]:
    """Effective dependency set: the explicit after list, then every bundle a supersedes link names."""
    out = _after_names(manifest)
    for step in steps:
        for bundle, _rel in step.supersedes:
            if bundle not in out:
                out.append(bundle)
    return out


def _replacing_bundles(
    name: str, loaded: Mapping[str, tuple[dict[str, Any], list[BundleStep]]]
) -> tuple[list[str], list[str]]:
    """For a closed bundle: (the bundles that install its objects now, the broken links), each chain followed to its end."""
    found: list[str] = []
    broken: list[str] = []
    for step in loaded[name][1]:
        link, seen = step.superseded_by, {(name, step.rel_file)}
        while link is not None:
            entry = None if link in seen else _code_entry(loaded, *link)
            if entry is None:
                broken.append(f"{link[0]}/{link[1]}")
                break
            seen.add(link)
            if entry.superseded_by is None and link[0] not in found:
                found.append(link[0])
            link = entry.superseded_by
    return found, broken


def _is_closed_draft(name: str, loaded: Mapping[str, tuple[dict[str, Any], list[BundleStep]]]) -> bool:
    return name in loaded and loaded[name][0].get("status") != "deployed" and _bundle_is_closed(*loaded[name])


def _applied_nothing(record: Mapping[str, Any]) -> bool:
    return not record.get("steps") and not record.get("apps") and (record.get("lastRun") or {}).get("applied") == 0


def _comes_after(name: str, target: str, loaded: Mapping[str, tuple[dict[str, Any], list[BundleStep]]]) -> bool:
    """Whether `name` waits for `target`, directly or through other bundles."""
    todo, seen = [name], {name}
    while todo:
        current = todo.pop()
        if current not in loaded:
            continue
        near = _dependency_slugs(*loaded[current])
        near += [new for old in _after_names(loaded[current][0]) if _is_closed_draft(old, loaded)
                 for new in _replacing_bundles(old, loaded)[0]]
        if target in near:
            return True
        todo += [item for item in near if item not in seen]
        seen.update(near)
    return False


def _closed_after(
    slug: str, loaded: Mapping[str, tuple[dict[str, Any], list[BundleStep]]]
) -> list[tuple[str, str]]:
    """(closed bundle in this one's after list, bundle that replaced it), for each replacement to wait for.

    ASHARIF 2026-12-24: a closed bundle applies nothing, so its objects come from the bundles that replaced it. This
    bundle itself, and a replacement that comes after this bundle, are left out: waiting for them would never end.
    """
    return [
        (dep, new) for dep in _after_names(loaded[slug][0]) if _is_closed_draft(dep, loaded)
        for new in _replacing_bundles(dep, loaded)[0] if new != slug and not _comes_after(new, slug, loaded)
    ]


def _superseded_json(steps: Sequence[BundleStep]) -> list[dict[str, Any]]:
    return [
        {"file": s.rel_file, "by": {"bundle": s.superseded_by[0], "file": s.superseded_by[1]}}
        for s in steps
        if s.superseded_by is not None
    ]


def _superseded_line(step: BundleStep) -> str:
    assert step.superseded_by is not None
    return f"    superseded  {step.rel_file}  (by {step.superseded_by[0]}/{step.superseded_by[1]})"


def _load_other_bundles(
    repo_root: Path, exclude: str | None
) -> tuple[dict[str, tuple[dict[str, Any], list[BundleStep]]], dict[str, str]]:
    """Every readable bundle under releases/ except exclude, and the reason each unreadable one was skipped."""
    loaded: dict[str, tuple[dict[str, Any], list[BundleStep]]] = {}
    unreadable: dict[str, str] = {}
    releases_dir = repo_root / "releases"
    if not releases_dir.is_dir():
        return loaded, unreadable
    for child in sorted(releases_dir.iterdir(), key=lambda p: p.name):
        if child.name == exclude or child.is_symlink() or not child.is_dir() or not (child / "release.json").is_file():
            continue
        try:
            manifest, steps, _schemas, _apps, _forbidden = _load_and_validate_manifest(child, child.name)
        except (ReleaseError, ReleaseUsageError) as exc:
            unreadable[child.name] = str(exc)
            continue
        loaded[child.name] = (manifest, steps)
    return loaded, unreadable


def _has_bad_field(manifest: Mapping[str, Any]) -> bool:
    """Whether needs, environments, features or acceptsChanges is what makes this release.json unreadable."""
    try:
        check_fields(manifest, ["ANY_SCHEMA"])
    except ReleaseError:
        return True
    return False


def _code_entry(loaded: Mapping[str, tuple[dict[str, Any], list[BundleStep]]], bundle: str, rel: str) -> BundleStep | None:
    entry = loaded.get(bundle)
    if entry is None:
        return None
    return next((s for s in entry[1] if s.section == "code" and s.rel_file == rel), None)


def _supersede_hint(older: str, older_rel: str, newer: str, newer_rel: str) -> str:
    return (
        f'add this line to the code entry for "{older_rel}" in releases/{older}/release.json: '
        f'"supersededBy": {{"bundle": "{newer}", "file": "{newer_rel}"}}'
    )


def _linked(a: BundleStep, a_bundle: str, b: BundleStep, b_bundle: str) -> bool:
    return (
        (b_bundle, b.rel_file) in a.supersedes
        or (a_bundle, a.rel_file) in b.supersedes
        or a.superseded_by == (b_bundle, b.rel_file)
        or b.superseded_by == (a_bundle, a.rel_file)
    )


def _blocked_supersede_chain(
    step: BundleStep,
    slug: str,
    env: str,
    loaded: Mapping[str, tuple[dict[str, Any], list[BundleStep]]],
    unreadable: Mapping[str, str],
) -> str | None:
    """Why skipping this superseded step would leave the environment without the object, or None.

    supersededBy has no environment of its own. The whole chain of links is followed: when a bundle in it may not run
    on `env`, or the chain leads nowhere, skipping the step here would mean that nothing installs the object.
    """
    if step.superseded_by is None:
        return None
    mine = f"releases/{slug}/{step.rel_file}"
    seen = {(slug, step.rel_file)}
    link: tuple[str, str] | None = step.superseded_by
    while link is not None:
        bundle, rel = link
        newer_file = f"releases/{bundle}/{rel}"
        if link in seen:
            return f"{mine} is superseded in a circle through {newer_file}, so no bundle would install it"
        seen.add(link)
        entry = _code_entry(loaded, bundle, rel)
        if entry is None:
            if link == step.superseded_by:
                return None  # the link check of this bundle reports it
            reason = f"releases/{bundle}/release.json is unreadable" if bundle in unreadable else f"{newer_file} does not exist"
            return f"{mine} is superseded through a chain of links that is broken: {reason}"
        problem = environment_problem(bundle, loaded[bundle][0], env)
        if problem is not None:
            return (
                f"{mine} is superseded by {newer_file}, but {problem}. Nothing would install "
                f"{step.schema}.{step.object_name} ({step.object_type}) on {env}. Correct environments in "
                f"releases/{bundle}/release.json, or remove the supersedes/supersededBy links so that this bundle "
                "installs its own copy"
            )
        link = entry.superseded_by
    return None


def _read_order_file(path: Path) -> list[str]:
    """Slugs of releases/ORDER.txt in file order (blank lines and # comments ignored)."""
    if path.is_symlink():
        raise ReleaseError(f"releases/{ORDER_FILE} cannot be a symbolic link")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseError(f"cannot read releases/{ORDER_FILE}: {exc}") from exc
    order: list[str] = []
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            name = _validate_slug(line)
        except ReleaseUsageError as exc:
            raise ReleaseError(f"releases/{ORDER_FILE} line {number}: {exc}") from exc
        if name in order:
            raise ReleaseError(f"releases/{ORDER_FILE} lists {name} twice (line {number})")
        order.append(name)
    return order


def _bundle_gate(
    repo_root: Path,
    slug: str,
    env: str,
    manifest: Mapping[str, Any],
    steps: Sequence[BundleStep],
) -> BundleGate:
    """Offline checks for one bundle: supersedes links both ways, duplicate objects, order gate and ORDER.txt."""
    gate = BundleGate()
    problem = environment_problem(slug, manifest, env)
    if problem is not None:
        gate.failures.append(problem)
        return gate
    others, unreadable = _load_other_bundles(repo_root, slug)
    loaded: dict[str, tuple[dict[str, Any], list[BundleStep]]] = {slug: (dict(manifest), list(steps)), **others}
    for name, reason in sorted(unreadable.items()):
        gate.notes.append(f"releases/{name} was skipped by the cross-bundle checks: {reason}")

    # 1. supersedes from this bundle (this entry is the newer one)
    for step in steps:
        for target, rel in step.supersedes:
            label = f"{step.rel_file} supersedes {target}/{rel}"
            if target in unreadable:
                gate.failures.append(f"{label}, but releases/{target}/release.json is unreadable: {unreadable[target]}")
            elif target not in others:
                gate.failures.append(f"{label}, but releases/{target} does not exist")
            else:
                older = _code_entry(loaded, target, rel)
                if older is None:
                    gate.failures.append(f"{label}, but releases/{target}/release.json has no code entry {rel}")
                elif not _same_object(step, older):
                    gate.failures.append(
                        f"{label}, but that entry is {older.schema}.{older.object_name} ({older.object_type}), "
                        f"not {step.schema}.{step.object_name} ({step.object_type})"
                    )
                elif older.superseded_by is not None and older.superseded_by != (slug, step.rel_file):
                    gate.failures.append(
                        f"{label}, but releases/{target}/{rel} is superseded by "
                        f"{older.superseded_by[0]}/{older.superseded_by[1]}"
                    )
                elif older.superseded_by is None and others[target][0].get("status") != "deployed":
                    # ASHARIF 2026-11-30: a draft older bundle needs both sides; a deployed one only supersedes.
                    gate.failures.append(
                        f"{label}: both sides are required while releases/{target} is not deployed; "
                        + _supersede_hint(target, rel, slug, step.rel_file)
                    )

    # 2. supersededBy from this bundle (this entry is the older one)
    for step in steps:
        if step.superseded_by is None:
            continue
        target, rel = step.superseded_by
        label = f"{step.rel_file} is superseded by {target}/{rel}"
        if target in unreadable:
            gate.failures.append(f"{label}, but releases/{target}/release.json is unreadable: {unreadable[target]}")
        elif target not in others:
            gate.failures.append(f"{label}, but releases/{target} does not exist")
        else:
            newer = _code_entry(loaded, target, rel)
            if newer is None:
                gate.failures.append(f"{label}, but releases/{target}/release.json has no code entry {rel}")
            elif not _same_object(step, newer):
                gate.failures.append(f"{label}, but that entry is a different object")
            elif (slug, step.rel_file) not in newer.supersedes:
                gate.failures.append(
                    f"{label}, but that entry's supersedes does not name {slug}/{step.rel_file}; "
                    f'add "supersedes": [{{"bundle": "{slug}", "file": "{step.rel_file}"}}] to it'
                )

    # 2b. supersededBy applies on every environment, so every bundle in the chain must be allowed on this one
    for step in steps:
        blocked = _blocked_supersede_chain(step, slug, env, loaded, unreadable)
        if blocked is not None:
            gate.failures.append(blocked)

    # 3. supersedes in other bundles that name an entry of this bundle (this entry is the older one)
    for other_name, (_other_manifest, other_steps) in others.items():
        for newer in other_steps:
            for target, rel in newer.supersedes:
                if target != slug:
                    continue
                mine = _code_entry(loaded, slug, rel)
                if mine is None:
                    continue  # the other bundle's own check reports the missing entry
                if not _same_object(mine, newer):
                    gate.failures.append(
                        f"{other_name}/{newer.rel_file} supersedes {slug}/{rel}, but that entry is a different object"
                    )
                elif mine.superseded_by == (other_name, newer.rel_file):
                    continue
                elif mine.superseded_by is not None:
                    gate.failures.append(
                        f"{other_name}/{newer.rel_file} supersedes {slug}/{rel}, but {rel} is superseded by "
                        f"{mine.superseded_by[0]}/{mine.superseded_by[1]}"
                    )
                elif manifest.get("status") != "deployed":
                    gate.failures.append(
                        f"{other_name}/{newer.rel_file} supersedes {rel} here; both sides are required while "
                        f"releases/{slug} is not deployed: " + _supersede_hint(slug, rel, other_name, newer.rel_file)
                    )

    # 4. the same object in another open bundle: refuse when the content differs, note when it is identical
    # ASHARIF 2026-12-24: only bundles that may run on this environment can meet here. A DEV-only variant and a
    # staging/production variant of one object, each in its own bundle, never overwrite each other.
    here = {name: item for name, item in others.items() if environment_problem(name, item[0], env) is None}
    digests: dict[Path, str | None] = {}

    def _digest(step: BundleStep) -> str | None:
        if step.path not in digests:
            try:
                digests[step.path] = text_sha256(step.path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                digests[step.path] = None
        return digests[step.path]

    conflicts: dict[tuple[str, str, str], tuple[str, list[str]]] = {}
    for step in steps:
        if step.section != "code" or step.superseded_by is not None or not step.object_name:
            continue
        key = _object_key(step.schema, step.object_type, step.object_name)
        label = f"{step.schema}.{step.object_name} ({step.object_type})"
        for other_name, (other_manifest, other_steps) in here.items():
            if other_manifest.get("status") == "deployed":
                continue
            for other in other_steps:
                if other.section != "code" or other.superseded_by is not None or not other.object_name:
                    continue
                if _object_key(other.schema, other.object_type, other.object_name) != key:
                    continue
                if _linked(step, slug, other, other_name):
                    continue
                mine_sha, other_sha = _digest(step), _digest(other)
                if mine_sha is None or other_sha is None:
                    gate.notes.append(f"{label}: could not read {step.rel_file} or {other_name}/{other.rel_file} for the duplicate check")
                elif mine_sha == other_sha:
                    note = f"{label} is also installed by {other_name}/{other.rel_file} with identical content"
                    gate.notes.append(note)
                    gate.duplicate_notes.append(note)
                else:
                    conflicts.setdefault(key, (label, []))[1].append(f"{other_name}/{other.rel_file}")
    for label, files in conflicts.values():
        gate.failures.append(
            f"{label} is also installed by {', '.join(files)} with different content: "
            "mark one as superseded (supersedes/supersededBy) or remove one copy"
        )

    # 4b. ASHARIF 2026-11-30 (review of #45): the same object in a deployed bundle. A deployed bundle never runs
    # again, so draft-vs-draft links cannot protect it: an older draft snapshot would overwrite production.
    # A copy that differs from the latest deployed copy must name it in supersedes (one side is enough).
    if manifest.get("status") != "deployed":
        for step in steps:
            if step.section != "code" or step.superseded_by is not None or not step.object_name:
                continue
            key = _object_key(step.schema, step.object_type, step.object_name)
            label = f"{step.schema}.{step.object_name} ({step.object_type})"
            deployed_copies: list[tuple[str, str, BundleStep]] = []
            for other_name, (other_manifest, other_steps) in here.items():
                if other_manifest.get("status") != "deployed":
                    continue
                at = str(other_manifest.get("deployedAt") or "")
                for other in other_steps:
                    if other.section == "code" and other.superseded_by is None and other.object_name and (
                        _object_key(other.schema, other.object_type, other.object_name) == key
                    ):
                        deployed_copies.append((at, other_name, other))
            if not deployed_copies:
                continue
            at, latest_name, latest = max(deployed_copies, key=lambda item: (item[0], item[1]))
            if (latest_name, latest.rel_file) in step.supersedes:
                continue
            mine_sha, latest_sha = _digest(step), _digest(latest)
            if mine_sha is not None and mine_sha == latest_sha:
                note = f"{label} is identical to the deployed copy {latest_name}/{latest.rel_file}"
                gate.notes.append(note)
                gate.duplicate_notes.append(note)
                continue
            gate.failures.append(
                f"{label} differs from the latest deployed copy {latest_name}/{latest.rel_file} "
                f"(deployed {at or 'at an unknown time'}). If {step.rel_file} is the newer version, add this to its "
                f'code entry: "supersedes": [{{"bundle": "{latest_name}", "file": "{latest.rel_file}"}}]; '
                "if it is an older snapshot, remove it from this bundle or re-collect it"
            )

    # 4c. ASHARIF 2026-11-30 (review of #45): a bundle whose release.json cannot be read may hold another copy.
    # Fail closed when its raw JSON names the same object (or cannot be parsed at all).
    mine_keys = {
        _object_key(s.schema, s.object_type, s.object_name): s
        for s in steps
        if s.section == "code" and s.superseded_by is None and s.object_name
    }
    for name in sorted(unreadable):
        try:
            raw = json.loads((repo_root / "releases" / name / "release.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            gate.failures.append(f"releases/{name}/release.json cannot be parsed, so it cannot be checked for duplicates: {exc}")
            continue
        # A deployed bundle with a bad field still protects what it deployed (4b), so it is not left out here.
        if not isinstance(raw, dict) or (raw.get("status") == "deployed" and not _has_bad_field(raw)):
            continue
        for entry in raw.get("code") or []:
            if not isinstance(entry, dict):
                continue
            key = _object_key(str(entry.get("schema") or ""), str(entry.get("objectType") or ""), str(entry.get("objectName") or ""))
            if key in mine_keys:
                gate.failures.append(
                    f"releases/{name} (unreadable) also lists {key[0]}.{key[2]} ({key[1]}) in {entry.get('file')}; "
                    "fix that bundle's release.json so the duplicate check can compare it"
                )

    # 4d. a superseded step is not applied; the bundle's other steps see whatever version is live.
    if any(s.superseded_by is not None for s in steps):
        gate.notes.append(
            "superseded steps are not applied from this bundle; its other steps compile against whatever version of "
            "those objects is live (the newer bundle's once it has run). Use 'after' if they need the newer version first"
        )

    # 5. the env order gate: every 'after' dependency must already have run on this environment (or be deployed).
    # ASHARIF 2026-11-30 (review of #45): supersedes does not gate a run. A superseded step is never applied, so
    # the older bundle cannot overwrite the newer copy in either order, and an abandoned draft must not block.
    replacements = _closed_after(slug, loaded)
    deps = list(dict.fromkeys([*_dependency_slugs(manifest, steps), *(new for _old, new in replacements)]))
    for dep in _after_names(manifest):
        if dep in unreadable:
            gate.failures.append(f"after names {dep}, but releases/{dep}/release.json is unreadable: {unreadable[dep]}")
        elif dep not in others:
            gate.failures.append(f"after names {dep}, but releases/{dep} does not exist")
    for dep in _after_names(manifest):
        if dep not in others or others[dep][0].get("status") == "deployed":
            continue
        dep_dir = repo_root / "releases" / dep
        try:
            recorded = load_state(dep_dir, dep, env)
        except StateError as exc:
            gate.failures.append(f"{dep} must run on {env} before {slug} (after in release.json); {exc}")
            continue
        # The record of a closed bundle that applied nothing says nothing about the bundle that replaced it.
        if recorded is not None and not (_is_closed_draft(dep, loaded) and _applied_nothing(recorded)):
            continue
        waits, why = [dep], "after in release.json"
        if _is_closed_draft(dep, loaded):
            # Every step of dep is superseded, so running it would apply nothing: wait for what replaced it.
            waits, why = [new for old, new in replacements if old == dep], f"it replaces {dep}, which after names"
            for link in _replacing_bundles(dep, loaded)[1]:
                gate.failures.append(f"after names {dep}, which is superseded by {link}, but that entry cannot be read")
        for name in waits:
            if others[name][0].get("status") == "deployed":
                continue
            try:
                if name != dep and load_state(repo_root / "releases" / name, name, env) is not None:
                    continue
                name_problem = environment_problem(name, others[name][0], env)
                reason = f"but {name_problem}" if name_problem else f"releases/{name}/state/{env}.json not found"
            except StateError as exc:
                reason = str(exc)
            gate.failures.append(f"{name} must run on {env} before {slug} ({why}); {reason}")

    # 6. releases/ORDER.txt, when it exists, must list this bundle after its dependencies
    order_path = repo_root / "releases" / ORDER_FILE
    if order_path.is_file():
        try:
            order = _read_order_file(order_path)
        except ReleaseError as exc:
            gate.failures.append(str(exc))
        else:
            if slug not in order:
                gate.failures.append(f"releases/{ORDER_FILE} does not list {slug}; add it with: release order --write")
            else:
                position = order.index(slug)
                for dep in deps:
                    if dep in order and order.index(dep) > position:
                        gate.failures.append(
                            f"releases/{ORDER_FILE} lists {slug} before its dependency {dep}; fix it with: release order --write"
                        )
    return gate


def _other_bundle_copies(
    repo_root: Path, slug: str, schema: str, object_type: str, object_name: str, environments: Collection[str]
) -> list[tuple[str, str]]:
    """(bundle, file) of every code entry in another open bundle for one of `environments` that installs the same object."""
    others, _unreadable = _load_other_bundles(repo_root, slug)
    key = _object_key(schema, object_type, object_name)
    found: list[tuple[str, str]] = []
    for other_name, (other_manifest, other_steps) in others.items():
        if other_manifest.get("status") == "deployed" or not set(environments) & set(parse_environments(other_manifest)):
            continue
        for other in other_steps:
            if other.section == "code" and _object_key(other.schema, other.object_type, other.object_name) == key:
                found.append((other_name, other.rel_file))
    return found


def _latest_deployed_copy(
    repo_root: Path, slug: str, schema: str, object_type: str, object_name: str, environments: Collection[str]
) -> tuple[str, str] | None:
    """ASHARIF 2026-11-30: (bundle, file) of the most recently deployed code entry for the object, if any."""
    others, _unreadable = _load_other_bundles(repo_root, slug)
    key = _object_key(schema, object_type, object_name)
    best: tuple[str, str, str] | None = None
    for other_name, (other_manifest, other_steps) in others.items():
        if other_manifest.get("status") != "deployed" or not set(environments) & set(parse_environments(other_manifest)):
            continue
        at = str(other_manifest.get("deployedAt") or "")
        for other in other_steps:
            if other.section == "code" and other.superseded_by is None and (
                _object_key(other.schema, other.object_type, other.object_name) == key
            ):
                if best is None or (at, other_name) > (best[0], best[1]):
                    best = (at, other_name, other.rel_file)
    return (best[1], best[2]) if best else None


def _bundle_is_closed(manifest: Mapping[str, Any], steps: Sequence[BundleStep]) -> bool:
    """ASHARIF 2026-11-30: a bundle whose every step is superseded and that deploys no app has nothing to run."""
    return bool(steps) and not manifest.get("apps") and all(s.superseded_by is not None for s in steps)


def _topological_order(deps: Mapping[str, Sequence[str]], listed: Mapping[str, int]) -> list[str]:
    """Dependencies first. Ties: ORDER.txt position (listed bundles first), then slug name order."""
    pending = {name: set(items) for name, items in deps.items()}
    dependents: dict[str, list[str]] = {name: [] for name in deps}
    for name, items in deps.items():
        for dep in items:
            dependents[dep].append(name)

    def rank(name: str) -> tuple[int, int, str]:
        return (0, listed[name], name) if name in listed else (1, 0, name)

    ready = [(rank(name), name) for name, items in pending.items() if not items]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        _rank, name = heapq.heappop(ready)
        order.append(name)
        for dependent in dependents[name]:
            pending[dependent].discard(name)
            if not pending[dependent]:
                heapq.heappush(ready, (rank(dependent), dependent))
    if len(order) != len(deps):
        remaining = {name for name, items in pending.items() if items}
        current = min(remaining)
        path = [current]
        while True:
            nxt = min(dep for dep in pending[current] if dep in remaining)
            if nxt in path:
                cycle = " -> ".join(path[path.index(nxt):] + [nxt])
                break
            path.append(nxt)
            current = nxt
        raise ReleaseError(f"release bundles depend on each other in a cycle: {cycle} (check after and supersedes)")
    return order


def _order_header(text: str) -> list[str]:
    """The comment lines before the first slug in ORDER.txt (kept when the file is rewritten)."""
    header: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            header.append(raw.rstrip())
        elif line:
            break
    return header


def cmd_order(repo_root: Path, *, env: str | None, write: bool, fmt: str) -> int:
    """ASHARIF 2026-11-30: dependency order of every release bundle. Offline: no .env, no SQLcl."""
    releases_dir = repo_root / "releases"
    loaded, unreadable = _load_other_bundles(repo_root, None)
    # ASHARIF 2026-11-30: an unreadable bundle cannot run anyway, so it is left out with a note,
    # unless a readable bundle depends on it.
    for name, reason in sorted(unreadable.items()):
        print(f"NOTE: releases/{name} left out of the order: {reason}", file=sys.stderr)
    deps: dict[str, list[str]] = {}
    for name, (manifest, steps) in loaded.items():
        items = _dependency_slugs(manifest, steps)
        for dep in items:
            if dep in unreadable:
                raise ReleaseError(
                    f"releases/{name} depends on {dep}, whose release.json is unreadable: {unreadable[dep]}"
                )
            if dep not in loaded:
                raise ReleaseError(f"releases/{name} depends on {dep}, which has no bundle (after/supersedes in release.json)")
        deps[name] = list(dict.fromkeys([*items, *(new for _old, new in _closed_after(name, loaded))]))
    order_path = releases_dir / ORDER_FILE
    listed_names = _read_order_file(order_path) if order_path.is_file() else []
    for name in listed_names:
        if name not in loaded and name not in unreadable:
            raise ReleaseError(f"releases/{ORDER_FILE} names {name}, which has no bundle; remove the line or create the bundle")
    order = _topological_order(deps, {name: index for index, name in enumerate(listed_names)})

    rows: list[dict[str, Any]] = []
    may_not_run: list[str] = []
    for name in order:
        manifest, steps = loaded[name]
        environments = parse_environments(manifest)
        if env is not None and environment_problem(name, manifest, env) is not None:
            may_not_run.append(name)
            continue
        if env is None:
            needs_run = manifest.get("status") != "deployed"
        elif env == "prod":
            needs_run = manifest.get("status") != "deployed" and _load_env_state(releases_dir / name, name, "prod") is None
        else:
            needs_run = _load_env_state(releases_dir / name, name, env) is None
        status = manifest.get("status")
        if status != "deployed" and _bundle_is_closed(manifest, steps):
            blocked = [
                text for step in steps
                if env is not None and (text := _blocked_supersede_chain(step, name, env, loaded, unreadable))
            ]
            for text in blocked:
                print(f"NOTE: {text}", file=sys.stderr)
            if not blocked:
                status, needs_run = "closed", False  # every step superseded: nothing left to run
        rows.append({
            "slug": name, "status": status, "dependsOn": deps[name], "environments": environments, "needsRun": needs_run,
        })
    shown = [row for row in rows if row["needsRun"]]

    changes: list[str] = []
    if write and unreadable:
        raise ReleaseError(
            f"releases/{ORDER_FILE} not written: fix the unreadable bundle(s) first ({', '.join(sorted(unreadable))}), "
            "so the file keeps every bundle"
        )
    if write:
        old_text = order_path.read_text(encoding="utf-8") if order_path.is_file() else ""
        old_names: list[str] = []
        if old_text:
            try:
                old_names = _read_order_file(order_path)
            except ReleaseError:
                old_names = []
        header = _order_header(old_text)
        lines = header + ([""] if header else []) + order
        order_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        for name in order:
            new_at = order.index(name) + 1
            if name not in old_names:
                changes.append(f"added {name} at line {new_at}")
            elif old_names.index(name) + 1 != new_at:
                changes.append(f"moved {name}: line {old_names.index(name) + 1} -> {new_at}")
        changes.extend(f"removed {name} (no bundle)" for name in old_names if name not in order)

    if fmt == "json":
        print(json.dumps({
            "schemaVersion": SCHEMA_VERSION,
            "env": env,
            "order": [{"number": i, **row} for i, row in enumerate(shown, start=1)],
            "mayNotRun": may_not_run,
            "written": write,
            "changes": changes,
        }, indent=2))
        return 0
    title = "Release order (bundles not yet deployed):" if env is None else f"Release order, still to run on {env}:"
    print(title)
    if not shown:
        print("  (none)")
    for number, row in enumerate(shown, start=1):
        depends = ", ".join(row["dependsOn"]) or "-"
        print(f"  {number}- {row['slug']} [{row['status']}] (depends on: {depends})")
    if may_not_run:
        print(f"  left out, may not run on {env}: {', '.join(may_not_run)}")
    if write:
        print(f"releases/{ORDER_FILE} written with {len(order)} bundle(s)")
        for change in changes:
            print(f"  {change}")
        if not changes:
            print("  no change")
    return 0


def _status_label(effective: str, mismatches: Sequence[str], total: int, has_staging: bool) -> str:
    if effective == "stale":
        orders = {"missing execution plan": "step order not recorded on staging", "execution plan changed": "step order changed"}
        reasons = [orders[item] for item in mismatches if item in orders]
        changed = len(mismatches) - len(reasons)
        return f"staged (stale: {', '.join([f'{changed} changed'] * bool(changed) + reasons)})"
    if effective == "draft" and has_staging and mismatches:
        return f"draft: {len(mismatches)} of {total} steps not on staging"
    return effective


def _collect_step_items(
    steps: Sequence[BundleStep],
    targets: Mapping[str, Target],
    schemas: Sequence[str],
    pinned_step_texts: Mapping[str, str] | None,
    failures: list[str],
) -> dict[str, list[tuple[str, str]]]:
    """Objects each schema's steps create or touch (fetched for existence, backup and patch checks)."""
    items_by_schema: dict[str, list[tuple[str, str]]] = {schema: [] for schema in schemas}
    for step in steps:
        if step.section == "code" and step.object_type and step.object_name:
            sql_text = _step_text(step, pinned_step_texts)
            target_schema = targets[step.schema].schema.upper()
            for obj_type, owner, _ in _find_explicit_create_owners(sql_text):
                if owner != target_schema:
                    failures.append(
                        f"{step.rel_file} declares {obj_type} with explicit owner {owner}, "
                        f"which conflicts with resolved target schema {target_schema}"
                    )
            pair = (step.object_type, step.object_name)
            if pair not in items_by_schema[step.schema]:
                items_by_schema[step.schema].append(pair)
        elif step.section in {"ddl", "ords"}:
            if step.objects:
                for pair in step.objects:
                    if pair not in items_by_schema[step.schema]:
                        items_by_schema[step.schema].append(pair)
            elif step.section == "ddl":
                sql_text = _step_text(step, pinned_step_texts)
                for cand_schema, cand_type, cand_name in _extract_ddl_candidate_objects(sql_text, step.schema):
                    if cand_schema in items_by_schema:
                        pair = (cand_type, cand_name)
                        if pair not in items_by_schema[cand_schema]:
                            items_by_schema[cand_schema].append(pair)
                    else:
                        failures.append(
                            f"{step.rel_file} references {cand_schema}.{cand_name} ({cand_type}), "
                            f"which has no backup target in manifest schemas ({', '.join(schemas)})"
                        )

    return items_by_schema
