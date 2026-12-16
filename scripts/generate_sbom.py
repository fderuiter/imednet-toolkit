#!/usr/bin/env python3
"""Generate and validate deterministic CycloneDX 1.5 JSON SBOMs for release packages."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tarfile
import tomllib
import uuid
import zipfile
from collections import deque
from collections.abc import Mapping, Sequence
from email.message import Message
from email.parser import Parser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
GENERATOR_NAME = "imednet-sbom-generator"
GENERATOR_VERSION = "1.0.0"
CYCLONEDX_SPEC_VERSION = "1.5"
UUID_URN_RE = re.compile(r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class SbomError(RuntimeError):
    """Raised when SBOM generation or validation fails."""


def normalize_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_wheel_metadata(wheel_path: Path) -> Message:
    with zipfile.ZipFile(wheel_path, "r") as zf:
        metadata_members = sorted(
            name for name in zf.namelist() if name.endswith(".dist-info/METADATA")
        )
        if len(metadata_members) != 1:
            raise SbomError(
                f"Expected exactly one .dist-info/METADATA in {wheel_path.name}, "
                f"found {len(metadata_members)}"
            )
        raw = zf.read(metadata_members[0]).decode("utf-8")
    return Parser().parsestr(raw)


def _read_sdist_metadata(sdist_path: Path) -> Message:
    with tarfile.open(sdist_path, "r:gz") as tf:
        pkg_info_members = sorted(
            (
                m
                for m in tf.getmembers()
                if m.isfile() and m.name.count("/") == 1 and m.name.endswith("/PKG-INFO")
            ),
            key=lambda m: m.name,
        )
        if len(pkg_info_members) != 1:
            raise SbomError(
                f"Expected exactly one top-level PKG-INFO in {sdist_path.name}, "
                f"found {len(pkg_info_members)}"
            )
        extracted = tf.extractfile(pkg_info_members[0])
        if extracted is None:
            raise SbomError(f"Unable to read PKG-INFO from {sdist_path.name}")
        raw = extracted.read().decode("utf-8")
    return Parser().parsestr(raw)


def _locate_distributions(dist_dir: Path) -> tuple[Path, Path]:
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise SbomError(
            f"Expected exactly one wheel and one sdist in {dist_dir}, "
            f"found {len(wheels)} wheel(s) and {len(sdists)} sdist(s)"
        )
    return wheels[0], sdists[0]


def _make_bom_ref(name: str, version: str) -> str:
    return f"pkg:pypi/{normalize_name(name)}@{version}"


def _extract_lock_external_refs(pkg_entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    candidates: list[Mapping[str, Any]] = []
    sdist = pkg_entry.get("sdist")
    if isinstance(sdist, Mapping):
        candidates.append(sdist)
    wheels = pkg_entry.get("wheels")
    if isinstance(wheels, list):
        candidates.extend(w for w in wheels if isinstance(w, Mapping))

    seen_urls: set[str] = set()
    for item in sorted(candidates, key=lambda c: str(c.get("url", ""))):
        url = str(item.get("url", "")).strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        ref: dict[str, Any] = {"type": "distribution", "url": url}
        raw_hash = str(item.get("hash", "")).strip()
        if raw_hash.startswith("sha256:"):
            hex_digest = raw_hash.split(":", 1)[1].lower()
            if SHA256_HEX_RE.fullmatch(hex_digest):
                ref["hashes"] = [{"alg": "SHA-256", "content": hex_digest}]
        refs.append(ref)
    return refs


def _build_lock_index(lock_data: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    packages = lock_data.get("package")
    if not isinstance(packages, list) or not packages:
        raise SbomError("uv.lock does not contain a non-empty [[package]] table")
    index: dict[str, list[Mapping[str, Any]]] = {}
    for entry in packages:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        version = entry.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        index.setdefault(normalize_name(name), []).append(entry)
    for entries in index.values():
        entries.sort(key=lambda e: (str(e.get("version", "")), str(e.get("source", ""))))
    return index


def _resolve_lock_entries(
    index: Mapping[str, list[Mapping[str, Any]]],
    dep_spec: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    raw_name = dep_spec.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return []
    candidates = index.get(normalize_name(raw_name), [])
    target_version = dep_spec.get("version")
    if isinstance(target_version, str) and target_version.strip():
        exact = [c for c in candidates if str(c.get("version", "")) == target_version]
        if exact:
            return exact
    return candidates


def _collect_dependency_graph(
    index: Mapping[str, list[Mapping[str, Any]]],
    root_entry: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    root_ref = _make_bom_ref(str(root_entry["name"]), str(root_entry["version"]))
    scopes: dict[str, str] = {}
    entries_by_ref: dict[str, Mapping[str, Any]] = {}
    depends_on: dict[str, set[str]] = {root_ref: set()}
    visited: set[tuple[str, str | None, str]] = set()
    queue: deque[tuple[Mapping[str, Any], str | None, str]] = deque()

    def enqueue_dep(
        parent_ref: str,
        dep_spec: Mapping[str, Any],
        scope: str,
    ) -> None:
        raw_extras = dep_spec.get("extra")
        extras: list[str | None] = [None]
        if isinstance(raw_extras, list):
            extras.extend(str(ex) for ex in raw_extras if isinstance(ex, str) and ex.strip())
        elif isinstance(raw_extras, str) and raw_extras.strip():
            extras.append(raw_extras.strip())

        for target in _resolve_lock_entries(index, dep_spec):
            target_ref = _make_bom_ref(str(target["name"]), str(target["version"]))
            if target_ref == root_ref:
                continue
            depends_on.setdefault(parent_ref, set()).add(target_ref)
            depends_on.setdefault(target_ref, set())
            entries_by_ref[target_ref] = target
            prev_scope = scopes.get(target_ref)
            if prev_scope != "required":
                scopes[target_ref] = scope
            for extra_name in extras:
                visit_key = (target_ref, extra_name, scope)
                if visit_key not in visited:
                    visited.add(visit_key)
                    queue.append((target, extra_name, scope))

    # Traverse required dependencies of the root package
    for dep in root_entry.get("dependencies", []):
        if isinstance(dep, Mapping):
            enqueue_dep(root_ref, dep, "required")

    # Traverse optional dependencies (extras) of the root package
    opt_deps = root_entry.get("optional-dependencies", {})
    if isinstance(opt_deps, Mapping):
        for extra_name in sorted(opt_deps):
            extra_list = opt_deps[extra_name]
            if isinstance(extra_list, list):
                for dep in extra_list:
                    if isinstance(dep, Mapping):
                        enqueue_dep(root_ref, dep, "optional")

    while queue:
        entry, extra_name, scope = queue.popleft()
        entry_ref = _make_bom_ref(str(entry["name"]), str(entry["version"]))
        if extra_name is None:
            dep_list = entry.get("dependencies", [])
        else:
            opt_map = entry.get("optional-dependencies", {})
            dep_list = opt_map.get(extra_name, []) if isinstance(opt_map, Mapping) else []
        if isinstance(dep_list, list):
            for dep in dep_list:
                if isinstance(dep, Mapping):
                    enqueue_dep(entry_ref, dep, scope)

    components: list[dict[str, Any]] = []
    for ref in sorted(entries_by_ref):
        entry = entries_by_ref[ref]
        name = str(entry["name"])
        version = str(entry["version"])
        component: dict[str, Any] = {
            "type": "library",
            "bom-ref": ref,
            "name": name,
            "version": version,
            "purl": ref,
            "scope": scopes.get(ref, "required"),
        }
        ext_refs = _extract_lock_external_refs(entry)
        if ext_refs:
            component["externalReferences"] = ext_refs
        components.append(component)

    dependencies: list[dict[str, Any]] = [
        {"ref": ref, "dependsOn": sorted(deps)} for ref, deps in sorted(depends_on.items())
    ]
    return components, dependencies


def generate_sbom(
    package_dir_name: str,
    *,
    repo_root: Path = ROOT,
    dist_dir: Path | None = None,
    lockfile_path: Path | None = None,
) -> tuple[dict[str, Any], Path]:
    """Generate a deterministic CycloneDX 1.5 JSON SBOM dict and default output path."""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", package_dir_name):
        raise SbomError(f"Invalid package directory name: {package_dir_name!r}")

    package_path = repo_root / "packages" / package_dir_name
    pyproject_path = package_path / "pyproject.toml"
    if not pyproject_path.is_file():
        raise SbomError(
            f"Missing pyproject.toml for package '{package_dir_name}': {pyproject_path}"
        )

    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project_cfg = pyproject.get("project", {})
    pkg_name = str(project_cfg.get("name", "")).strip()
    pkg_version = str(project_cfg.get("version", "")).strip()
    if not pkg_name or not pkg_version:
        raise SbomError(f"Missing project.name or project.version in {pyproject_path}")

    resolved_dist_dir = dist_dir if dist_dir is not None else package_path / "dist"
    resolved_lockfile = lockfile_path if lockfile_path is not None else repo_root / "uv.lock"
    if not resolved_lockfile.is_file():
        raise SbomError(f"Missing uv.lock file: {resolved_lockfile}")

    wheel_path, sdist_path = _locate_distributions(resolved_dist_dir)
    wheel_meta = _read_wheel_metadata(wheel_path)
    sdist_meta = _read_sdist_metadata(sdist_path)

    for label, meta in (("wheel", wheel_meta), ("sdist", sdist_meta)):
        meta_name = str(meta.get("Name", "")).strip()
        meta_ver = str(meta.get("Version", "")).strip()
        if normalize_name(meta_name) != normalize_name(pkg_name) or meta_ver != pkg_version:
            raise SbomError(
                f"{label} metadata mismatch for {package_dir_name}: "
                f"expected {pkg_name}=={pkg_version}, got {meta_name}=={meta_ver}"
            )

    wheel_sha256 = _sha256_file(wheel_path)
    sdist_sha256 = _sha256_file(sdist_path)

    lock_data = tomllib.loads(resolved_lockfile.read_text(encoding="utf-8"))
    lock_index = _build_lock_index(lock_data)
    root_candidates = lock_index.get(normalize_name(pkg_name), [])
    if not root_candidates:
        raise SbomError(f"Package '{pkg_name}' not found in {resolved_lockfile}")
    root_entry = next(
        (c for c in root_candidates if str(c.get("version", "")) == pkg_version),
        root_candidates[0],
    )

    components, dependencies = _collect_dependency_graph(lock_index, root_entry)
    root_ref = _make_bom_ref(pkg_name, pkg_version)

    root_external_refs = sorted(
        [
            {
                "type": "distribution",
                "url": wheel_path.name,
                "comment": "Built Python wheel distribution",
                "hashes": [{"alg": "SHA-256", "content": wheel_sha256}],
            },
            {
                "type": "distribution",
                "url": sdist_path.name,
                "comment": "Built Python source distribution",
                "hashes": [{"alg": "SHA-256", "content": sdist_sha256}],
            },
        ],
        key=lambda r: str(r["url"]),
    )

    root_properties: list[dict[str, str]] = [
        {"name": "imednet:package-dir", "value": f"packages/{package_dir_name}"},
    ]
    requires_python = str(wheel_meta.get("Requires-Python", "")).strip()
    if requires_python:
        root_properties.append({"name": "imednet:requires-python", "value": requires_python})

    root_component: dict[str, Any] = {
        "type": "library",
        "bom-ref": root_ref,
        "name": pkg_name,
        "version": pkg_version,
        "purl": root_ref,
        "externalReferences": root_external_refs,
        "properties": root_properties,
    }
    summary = str(wheel_meta.get("Summary", "")).strip()
    if summary:
        root_component["description"] = summary

    metadata: dict[str, Any] = {
        "tools": {
            "components": [
                {
                    "type": "application",
                    "name": GENERATOR_NAME,
                    "version": GENERATOR_VERSION,
                }
            ]
        },
        "component": root_component,
    }

    canonical_seed = json.dumps(
        {
            "bomFormat": "CycloneDX",
            "specVersion": CYCLONEDX_SPEC_VERSION,
            "version": 1,
            "metadata": metadata,
            "components": components,
            "dependencies": dependencies,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    serial_number = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, canonical_seed)}"

    sbom: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": CYCLONEDX_SPEC_VERSION,
        "serialNumber": serial_number,
        "version": 1,
        "metadata": metadata,
        "components": components,
        "dependencies": dependencies,
    }

    validate_sbom(
        sbom,
        expected_name=pkg_name,
        expected_version=pkg_version,
        expected_dist_hashes={wheel_path.name: wheel_sha256, sdist_path.name: sdist_sha256},
    )

    default_output = resolved_dist_dir / f"{pkg_name}-{pkg_version}.cdx.json"
    return sbom, default_output


def validate_sbom(
    sbom: Mapping[str, Any],
    *,
    expected_name: str | None = None,
    expected_version: str | None = None,
    expected_dist_hashes: Mapping[str, str] | None = None,
) -> None:
    """Validate that a CycloneDX 1.5 JSON SBOM payload is non-empty and structurally sound."""
    if not isinstance(sbom, Mapping):
        raise SbomError("SBOM root must be a JSON object")
    if sbom.get("bomFormat") != "CycloneDX":
        raise SbomError(f"Invalid bomFormat: {sbom.get('bomFormat')!r}")
    if sbom.get("specVersion") != CYCLONEDX_SPEC_VERSION:
        raise SbomError(f"Invalid specVersion: {sbom.get('specVersion')!r}")
    if sbom.get("version") != 1:
        raise SbomError(f"Invalid CycloneDX version: {sbom.get('version')!r}")

    serial = str(sbom.get("serialNumber", ""))
    if not UUID_URN_RE.fullmatch(serial):
        raise SbomError(f"Invalid CycloneDX serialNumber: {serial!r}")

    metadata = sbom.get("metadata")
    if not isinstance(metadata, Mapping):
        raise SbomError("SBOM metadata must be an object")
    root_comp = metadata.get("component")
    if not isinstance(root_comp, Mapping):
        raise SbomError("SBOM metadata.component must be an object")

    root_name = str(root_comp.get("name", "")).strip()
    root_ver = str(root_comp.get("version", "")).strip()
    root_ref = str(root_comp.get("bom-ref", "")).strip()
    root_purl = str(root_comp.get("purl", "")).strip()
    if not root_name or not root_ver or not root_ref or not root_purl:
        raise SbomError("SBOM metadata.component missing required identity fields")
    if expected_name is not None and normalize_name(root_name) != normalize_name(expected_name):
        raise SbomError(f"SBOM component name {root_name!r} != expected {expected_name!r}")
    if expected_version is not None and root_ver != expected_version:
        raise SbomError(f"SBOM component version {root_ver!r} != expected {expected_version!r}")

    ext_refs = root_comp.get("externalReferences")
    if not isinstance(ext_refs, list) or not ext_refs:
        raise SbomError("SBOM metadata.component must include distribution externalReferences")
    found_hashes: dict[str, str] = {}
    for ref in ext_refs:
        if not isinstance(ref, Mapping):
            continue
        url = str(ref.get("url", "")).strip()
        hashes = ref.get("hashes")
        if isinstance(hashes, list):
            for h in hashes:
                if isinstance(h, Mapping) and h.get("alg") == "SHA-256":
                    found_hashes[url] = str(h.get("content", "")).lower()

    if expected_dist_hashes is not None:
        for filename, expected_sha in expected_dist_hashes.items():
            actual_sha = found_hashes.get(filename)
            if actual_sha != expected_sha.lower():
                raise SbomError(
                    f"SBOM distribution hash mismatch for {filename}: "
                    f"expected {expected_sha}, got {actual_sha!r}"
                )

    components = sbom.get("components")
    if not isinstance(components, list) or not components:
        raise SbomError("SBOM components list must be non-empty")
    seen_refs: set[str] = {root_ref}
    for comp in components:
        if not isinstance(comp, Mapping):
            raise SbomError("Each SBOM component must be an object")
        for field in ("type", "bom-ref", "name", "version", "purl"):
            if not str(comp.get(field, "")).strip():
                raise SbomError(f"SBOM component missing required field '{field}': {comp!r}")
        comp_ref = str(comp["bom-ref"])
        if comp_ref in seen_refs:
            raise SbomError(f"Duplicate SBOM bom-ref detected: {comp_ref!r}")
        seen_refs.add(comp_ref)

    dependencies = sbom.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        raise SbomError("SBOM dependencies list must be non-empty")
    dep_refs = {str(d.get("ref", "")) for d in dependencies if isinstance(d, Mapping)}
    if root_ref not in dep_refs:
        raise SbomError(f"SBOM dependencies missing root component entry for {root_ref!r}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate and validate a deterministic CycloneDX 1.5 JSON SBOM for a package."
    )
    parser.add_argument(
        "--package",
        help="Workspace package directory name under packages/ (e.g., core, plugins-tui).",
    )
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=None,
        help="Directory containing the built wheel and sdist (defaults to packages/<package>/dist).",
    )
    parser.add_argument(
        "--lockfile",
        type=Path,
        default=None,
        help="Path to uv.lock (defaults to repository root uv.lock).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output path for the generated CycloneDX JSON file.",
    )
    parser.add_argument(
        "--validate-only",
        type=Path,
        default=None,
        help="Validate an existing CycloneDX JSON SBOM file without generating a new one.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for deterministic CycloneDX SBOM generation and validation."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.validate_only is not None:
            payload = json.loads(args.validate_only.read_text(encoding="utf-8"))
            validate_sbom(payload)
            print(f"Validated CycloneDX SBOM: {args.validate_only}")
            return 0

        if not args.package:
            raise SbomError("--package is required unless --validate-only is specified")

        sbom, default_output = generate_sbom(
            args.package,
            repo_root=ROOT,
            dist_dir=args.dist_dir,
            lockfile_path=args.lockfile,
        )
        output_path = args.output if args.output is not None else default_output
        output_path.parent.mkdir(parents=True, exist_ok=True)
        rendered = json.dumps(sbom, indent=2) + "\n"
        output_path.write_text(rendered, encoding="utf-8")

        # Re-read and validate serialized JSON to ensure disk artifact integrity
        validate_sbom(json.loads(output_path.read_text(encoding="utf-8")))
        print(
            f"Generated and validated CycloneDX 1.5 SBOM: {output_path} "
            f"({len(sbom['components'])} components)"
        )
        return 0
    except (
        OSError,
        json.JSONDecodeError,
        tomllib.TOMLDecodeError,
        zipfile.BadZipFile,
        tarfile.TarError,
        SbomError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
