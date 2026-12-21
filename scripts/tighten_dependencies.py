#!/usr/bin/env python3
from __future__ import annotations

import argparse
import email
import json
import re
import shutil
import sys
import tomllib
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_REQ_PART_RE = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(?:\(([^)]*)\)|(.*))?$"
)
_EXCLUSION_CLAUSE_RE = re.compile(r"^!=[0-9A-Za-z.*+-]+$")


def normalize_package_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def get_internal_packages(manifest_path: Path) -> dict[str, dict[str, Any]]:
    with manifest_path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    base_dir = manifest_path.parent
    internal_packages: dict[str, dict[str, Any]] = {}
    for folder, version in manifest.items():
        pyproject_path = base_dir / folder / "pyproject.toml"
        if pyproject_path.exists():
            with pyproject_path.open("rb") as f:
                data = tomllib.load(f)
            pkg_name = data.get("project", {}).get("name")
            if pkg_name:
                internal_packages[pkg_name] = {
                    "version": version,
                    "folder": folder,
                    "pyproject_path": pyproject_path,
                }
    return internal_packages


def compute_upper_bound(version_str: str) -> str:
    parts = version_str.split(".")
    major = int(parts[0])
    minor = int(parts[1])
    if major == 0:
        return f"<0.{minor + 1}.0"
    return f"<{major + 1}.0.0"


def rewrite_spec(current_spec: str, pkg_version: str) -> str:
    lower_bound = f">={pkg_version}"
    upper_bound = compute_upper_bound(pkg_version)
    if not current_spec or not current_spec.strip():
        return f"{lower_bound},{upper_bound}"

    exclusions: list[str] = []
    for clause in current_spec.split(","):
        c_strip = re.sub(r"\s+", "", clause.strip())
        if not c_strip:
            continue
        if c_strip.startswith("!="):
            exclusions.append(c_strip)
        elif c_strip.startswith((">=", "~=", "==", "<=", "<", ">", "^")):
            continue
        else:
            exclusions.append(c_strip)

    return ",".join([lower_bound, *exclusions, upper_bound])


_TOML_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|\[|\]|#.*$')
_TOML_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_TOML_OPT_KEY_RE = re.compile(r"^\s*(?:[A-Za-z0-9_-]+|\"[^\"]+\"|'[^']+')\s*=")


def process_dependency(dep_str: str, internal_packages: dict[str, Any]) -> str:
    req_part, sep, marker_part = dep_str.partition(";")
    req_stripped = req_part.strip()

    for pkg_name, pkg_info in internal_packages.items():
        pkg_version = pkg_info["version"]
        pattern = rf"^({re.escape(pkg_name)})\s*(\[[^\]]*\])?\s*(?:\(([^)]*)\)|([><=~^!].*))?$"
        match = re.match(pattern, req_stripped)
        if match:
            name = match.group(1)
            extras = re.sub(r"\s+", "", match.group(2) or "")
            spec = (match.group(3) if match.group(3) is not None else match.group(4)) or ""
            new_spec = rewrite_spec(spec, pkg_version)
            rewritten = f"{name}{extras}{new_spec}"
            if sep:
                return f"{rewritten}; {marker_part.strip()}"
            return rewritten
    return dep_str


def _rewrite_toml_dependency_tables(content: str, deps_to_replace: dict[str, str]) -> str:
    current_section = ""
    in_dep_array = False
    array_depth = 0
    out_lines: list[str] = []

    for line in content.splitlines(keepends=True):
        if array_depth == 0:
            sec_match = _TOML_SECTION_RE.match(line)
            if sec_match:
                current_section = sec_match.group(1).strip()
                in_dep_array = False
                out_lines.append(line)
                continue
            in_dep_array = (
                current_section == "project" and bool(re.match(r"^\s*dependencies\s*=", line))
            ) or (
                current_section == "project.optional-dependencies"
                and bool(_TOML_OPT_KEY_RE.match(line))
            )

        if not in_dep_array:
            out_lines.append(line)
            continue

        def _replace_token(match: re.Match[str]) -> str:
            nonlocal array_depth
            tok = match.group(0)
            if tok == "[":
                array_depth += 1
                return tok
            if tok == "]":
                array_depth = max(0, array_depth - 1)
                return tok
            if tok.startswith(('"', "'")):
                quote = tok[0]
                inner = tok[1:-1]
                if inner in deps_to_replace:
                    return f"{quote}{deps_to_replace[inner]}{quote}"
            return tok

        out_lines.append(_TOML_TOKEN_RE.sub(_replace_token, line))
        if array_depth == 0:
            in_dep_array = False

    return "".join(out_lines)


def tighten_file(pyproject_path: Path, internal_packages: dict[str, Any]) -> bool:
    with pyproject_path.open("rb") as f:
        data = tomllib.load(f)

    deps_to_replace: dict[str, str] = {}

    for dep in data.get("project", {}).get("dependencies", []):
        new_dep = process_dependency(dep, internal_packages)
        if new_dep != dep:
            deps_to_replace[dep] = new_dep

    opt_deps = data.get("project", {}).get("optional-dependencies", {})
    for deps in opt_deps.values():
        for dep in deps:
            new_dep = process_dependency(dep, internal_packages)
            if new_dep != dep:
                deps_to_replace[dep] = new_dep

    if not deps_to_replace:
        return False

    content = pyproject_path.read_text(encoding="utf-8")
    new_content = _rewrite_toml_dependency_tables(content, deps_to_replace)

    if new_content != content:
        backup_path = pyproject_path.with_suffix(".toml.bak")
        shutil.copy2(pyproject_path, backup_path)
        pyproject_path.write_text(new_content, encoding="utf-8")
        print(f"Tightened dependencies in {pyproject_path}")
        return True
    return False


def restore_files(internal_packages: dict[str, Any]) -> None:
    for pkg_info in internal_packages.values():
        pyproject_path = pkg_info["pyproject_path"]
        backup_path = pyproject_path.with_suffix(".toml.bak")
        if backup_path.exists():
            shutil.copy2(backup_path, pyproject_path)
            backup_path.unlink()
            print(f"Restored {pyproject_path} from backup")


def parse_requires_dist_entry(raw_req: str) -> tuple[str, list[str], str | None, bool]:
    """Parse a PEP 508 ``Requires-Dist`` header into ``(norm_name, clauses, marker, is_direct_url)``."""
    req_part, sep, marker_part = raw_req.partition(";")
    marker = re.sub(r"\s+", " ", marker_part.strip()).replace('"', "'") if sep else None

    if "@" in req_part:
        name_part, _, _ = req_part.partition("@")
        base_name = name_part.split("[", 1)[0].strip()
        return normalize_package_name(base_name), [], marker, True

    match = _REQ_PART_RE.match(req_part.strip())
    if not match:
        raise ValueError(f"Malformed Requires-Dist header: {raw_req!r}")

    norm_name = normalize_package_name(match.group(1))
    raw_spec = (match.group(3) if match.group(3) is not None else match.group(4)) or ""
    clauses = [
        re.sub(r"\s+", "", clause.strip()) for clause in raw_spec.split(",") if clause.strip()
    ]
    return norm_name, clauses, marker, False


def _discover_wheel_paths(targets: Iterable[Path], base_dir: Path) -> list[Path]:
    target_list = list(targets)
    if not target_list:
        default_dist = base_dir / "dist"
        if default_dist.is_dir() and any(default_dist.glob("*.whl")):
            target_list = [default_dist]
        else:
            target_list = sorted((base_dir / "packages").glob("*/dist"))

    wheels: list[Path] = []
    seen: set[Path] = set()
    for target in target_list:
        if target.is_file() and target.suffix == ".whl":
            resolved = target.resolve()
            if resolved not in seen:
                seen.add(resolved)
                wheels.append(target)
        elif target.is_dir():
            for whl in sorted(target.glob("*.whl")):
                resolved = whl.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    wheels.append(whl)
        elif not target.exists():
            raise ValueError(f"Wheel verification target does not exist: {target}")

    if not wheels:
        raise ValueError(
            f"No wheel files (.whl) found to verify in {[str(t) for t in target_list]}"
        )
    return wheels


def verify_wheel_file(wheel_path: Path, internal_by_norm: dict[str, dict[str, Any]]) -> None:
    """Inspect ``METADATA`` in *wheel_path* and reject stale or conflicting internal bounds."""
    with zipfile.ZipFile(wheel_path) as zf:
        meta_entries = [name for name in zf.namelist() if name.endswith(".dist-info/METADATA")]
        if len(meta_entries) != 1:
            raise ValueError(
                f"Wheel '{wheel_path.name}' must contain exactly one .dist-info/METADATA "
                f"(found {meta_entries})"
            )
        msg = email.message_from_bytes(zf.read(meta_entries[0]))

    requires_dist = msg.get_all("Requires-Dist", []) or []
    seen_specs_by_pkg: dict[str, dict[tuple[str, ...], list[str]]] = {}
    seen_markers_by_pkg: dict[str, set[str]] = {}

    for raw_req in requires_dist:
        norm_name, clauses, marker, is_direct_url = parse_requires_dist_entry(raw_req)
        pkg_info = internal_by_norm.get(norm_name)
        if pkg_info is None:
            continue

        canonical_name = pkg_info["canonical_name"]
        pkg_version = pkg_info["version"]
        expected_lower = f">={pkg_version}"
        expected_upper = compute_upper_bound(pkg_version)

        if is_direct_url:
            raise ValueError(
                f"Wheel '{wheel_path.name}' has direct URL internal dependency {raw_req!r}; "
                f"expected version range '{expected_lower},{expected_upper}'"
            )

        if not clauses:
            raise ValueError(
                f"Wheel '{wheel_path.name}' has unconstrained internal Requires-Dist {raw_req!r}; "
                f"expected '{expected_lower},{expected_upper}'"
            )

        exclusions = [c for c in clauses if c.startswith("!=")]
        non_exclusions = [c for c in clauses if not c.startswith("!=")]

        invalid_exclusions = [c for c in exclusions if not _EXCLUSION_CLAUSE_RE.fullmatch(c)]
        if invalid_exclusions:
            raise ValueError(
                f"Wheel '{wheel_path.name}' has invalid exclusion clause(s) {invalid_exclusions} "
                f"in Requires-Dist {raw_req!r}"
            )

        expected_pair = {expected_lower, expected_upper}
        if len(non_exclusions) != 2 or set(non_exclusions) != expected_pair:
            raise ValueError(
                f"Wheel '{wheel_path.name}' has stale or mismatched internal bounds in "
                f"Requires-Dist {raw_req!r} for '{canonical_name}': "
                f"expected '{expected_lower},{expected_upper}', got '{','.join(clauses)}'"
            )

        marker_key = marker or "<base>"
        pkg_markers = seen_markers_by_pkg.setdefault(norm_name, set())
        if marker_key in pkg_markers:
            raise ValueError(
                f"Wheel '{wheel_path.name}' declares duplicate internal Requires-Dist entries "
                f"for '{canonical_name}' under marker {marker_key!r}"
            )
        pkg_markers.add(marker_key)

        canonical_spec = tuple(sorted(set(clauses)))
        seen_specs_by_pkg.setdefault(norm_name, {}).setdefault(canonical_spec, []).append(raw_req)

    for norm_name, spec_map in seen_specs_by_pkg.items():
        if len(spec_map) > 1:
            canonical_name = internal_by_norm[norm_name]["canonical_name"]
            details = "; ".join(f"{','.join(spec)}: {reqs}" for spec, reqs in spec_map.items())
            raise ValueError(
                f"Wheel '{wheel_path.name}' declares conflicting internal Requires-Dist bounds "
                f"for '{canonical_name}' across dependencies/extras: {details}"
            )


def verify_wheels(
    targets: Iterable[Path],
    internal_packages: dict[str, dict[str, Any]],
    *,
    base_dir: Path = Path("."),
) -> list[Path]:
    """Verify internal ``Requires-Dist`` bounds across all wheels in *targets*."""
    internal_by_norm = {
        normalize_package_name(pkg_name): {**pkg_info, "canonical_name": pkg_name}
        for pkg_name, pkg_info in internal_packages.items()
    }
    wheels = _discover_wheel_paths(targets, base_dir)
    for wheel_path in wheels:
        verify_wheel_file(wheel_path, internal_by_norm)
        print(f"Verified tightened internal Requires-Dist bounds in {wheel_path.name}")
    return wheels


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Tighten internal SemVer dependencies")
    parser.add_argument(
        "--rewrite", action="store_true", help="Rewrite pyproject.toml files to use tight bounds"
    )
    parser.add_argument(
        "--restore", action="store_true", help="Restore pyproject.toml files from backups"
    )
    parser.add_argument(
        "--verify-wheels",
        nargs="*",
        type=Path,
        default=None,
        metavar="PATH",
        help="Verify internal Requires-Dist bounds in built wheel files or directories",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional path to .release-please-manifest.json",
    )

    args = parser.parse_args(argv)

    manifest_path = args.manifest or Path(".release-please-manifest.json")
    if not manifest_path.exists() and args.manifest is None:
        repo_manifest = Path(__file__).resolve().parent.parent / ".release-please-manifest.json"
        if repo_manifest.exists():
            manifest_path = repo_manifest

    if not manifest_path.exists():
        print(f"Manifest not found at {manifest_path}", file=sys.stderr)
        sys.exit(1)

    internal_packages = get_internal_packages(manifest_path)

    if args.restore:
        restore_files(internal_packages)
    elif args.rewrite:
        for pkg_info in internal_packages.values():
            tighten_file(pkg_info["pyproject_path"], internal_packages)
    elif args.verify_wheels is not None:
        try:
            verify_wheels(args.verify_wheels, internal_packages, base_dir=manifest_path.parent)
        except Exception as exc:
            print(f"Wheel dependency verification failed: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
