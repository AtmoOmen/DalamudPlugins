#!/usr/bin/env python3
"""Publish a private Dalamud plugin release archive directly to Cloudflare R2 and update main pluginmaster.json."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


def run_cmd(args: list[str], cwd: Path | None = None) -> str:
    resolved = shutil.which(args[0])
    if resolved is None:
        raise RuntimeError(f"Executable not found in PATH: {args[0]}")
    result = subprocess.run(
        [resolved, *args[1:]],
        cwd=str(cwd) if cwd else None,
        text=True,
        encoding="utf-8",
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(args)}\n{detail}")
    return result.stdout


def parse_version(version_text: str) -> tuple[int, int, int, int]:
    parts = [p for p in version_text.strip().split(".") if p]
    if len(parts) < 3 or len(parts) > 4:
        raise RuntimeError(f"Unsupported AssemblyVersion format: {version_text}")
    nums = [int(p) for p in parts]
    while len(nums) < 4:
        nums.append(0)
    return (nums[0], nums[1], nums[2], nums[3])


def normalize_version(version_text: str) -> str:
    return ".".join(str(x) for x in parse_version(version_text))


def read_plugin_manifest_from_zip(zip_path: Path) -> tuple[str, str, int]:
    if not zip_path.is_file():
        raise RuntimeError(f"Release zip not found: {zip_path}")

    candidates: list[tuple[str, dict[str, Any]]] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if "/" in name or not name.lower().endswith(".json"):
                continue
            try:
                data = json.loads(zf.read(info).decode("utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if (
                str(data.get("InternalName", "")).strip()
                and str(data.get("AssemblyVersion", "")).strip()
                and data.get("DalamudApiLevel") is not None
            ):
                candidates.append((name, data))

    if not candidates:
        raise RuntimeError(f"No valid plugin manifest JSON found at root of {zip_path}")

    chosen = candidates[0][1]
    for filename, data in candidates:
        internal = str(data["InternalName"]).strip()
        if filename.lower() == f"{internal.lower()}.json":
            chosen = data
            break

    internal_name = str(chosen["InternalName"]).strip()
    assembly_version = normalize_version(str(chosen["AssemblyVersion"]).strip())
    api_level = int(chosen["DalamudApiLevel"])
    return internal_name, assembly_version, api_level


def verify_r2_rule(repo_dir: Path, internal_name: str) -> None:
    rules_path = repo_dir / ".github" / "plugin-release-rules.json"
    if not rules_path.is_file():
        raise RuntimeError(f"Rules file not found: {rules_path}")

    rules_data = json.loads(rules_path.read_text(encoding="utf-8"))
    for rule in rules_data.get("plugins", []) or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("internalName", "")).strip() == internal_name:
            if str(rule.get("distribution", "")).strip().lower() == "r2":
                return
            raise RuntimeError(f"Plugin {internal_name} is not configured for distribution='r2'")

    raise RuntimeError(f"Plugin {internal_name} is not declared in {rules_path}")


def upload_zip_to_r2(bucket: str, key: str, zip_path: Path) -> None:
    cmd = [
        "wrangler",
        "r2",
        "object",
        "put",
        f"{bucket}/{key}",
        "--file",
        str(zip_path),
        "--content-type",
        "application/zip",
        "--cache-control",
        IMMUTABLE_CACHE_CONTROL,
        "--remote",
    ]
    print(f"[r2] Uploading {zip_path} -> {bucket}/{key}")
    run_cmd(cmd)


def update_manifest_entries(
    entries: list[dict[str, Any]],
    internal_name: str,
    assembly_version: str,
    api_level: int,
    download_url: str,
) -> list[dict[str, Any]]:
    matched_indices = [
        idx
        for idx, item in enumerate(entries)
        if isinstance(item, dict) and str(item.get("InternalName", "")).strip() == internal_name
    ]
    if not matched_indices:
        raise RuntimeError(f"No existing entry for {internal_name} in pluginmaster.json")

    main_idx = max(
        matched_indices,
        key=lambda idx: int(entries[idx].get("DalamudApiLevel") or 0),
    )
    main_entry = entries[main_idx]
    main_api_level = int(main_entry.get("DalamudApiLevel") or 0)

    exact_idx = next(
        (idx for idx in matched_indices if int(entries[idx].get("DalamudApiLevel") or 0) == api_level),
        None,
    )

    if api_level == main_api_level or exact_idx is not None:
        target_idx = main_idx if api_level == main_api_level else exact_idx
        assert target_idx is not None
        target = dict(entries[target_idx])
        target["AssemblyVersion"] = assembly_version
        target["DownloadLinkInstall"] = download_url
        target["DownloadLinkUpdate"] = download_url
        entries[target_idx] = target
        return entries

    if api_level > main_api_level:
        new_main = dict(main_entry)
        new_main["DalamudApiLevel"] = api_level
        new_main["AssemblyVersion"] = assembly_version
        new_main["DownloadLinkInstall"] = download_url
        new_main["DownloadLinkUpdate"] = download_url

        frozen_old = dict(main_entry)
        old_name = str(frozen_old.get("Name", internal_name)).strip()
        suffix = f" (API {main_api_level})"
        if not old_name.endswith(suffix):
            frozen_old["Name"] = f"{old_name}{suffix}"

        entries[main_idx] = frozen_old
        entries.insert(main_idx, new_main)
        return entries

    raise RuntimeError(
        f"DalamudApiLevel {api_level} is lower than current main API {main_api_level} "
        f"and no existing API {api_level} entry exists for {internal_name}"
    )


def push_main_manifest(
    repo_dir: Path,
    internal_name: str,
    assembly_version: str,
    api_level: int,
    download_url: str,
    dry_run: bool,
) -> None:
    run_cmd(["git", "-C", str(repo_dir), "fetch", "origin", "main"])
    raw_manifest = run_cmd(["git", "-C", str(repo_dir), "show", "origin/main:pluginmaster.json"])
    entries = json.loads(raw_manifest)
    if not isinstance(entries, list):
        raise RuntimeError("origin/main:pluginmaster.json is not a JSON array")

    updated_entries = update_manifest_entries(
        entries=entries,
        internal_name=internal_name,
        assembly_version=assembly_version,
        api_level=api_level,
        download_url=download_url,
    )
    new_content = json.dumps(updated_entries, indent=2, ensure_ascii=False) + "\n"

    if new_content == raw_manifest:
        print("[git] pluginmaster.json unchanged, skip push")
        return

    if dry_run:
        print(f"[dry-run] Would update origin/main pluginmaster.json for {internal_name} {assembly_version} (API {api_level})")
        return

    with tempfile.TemporaryDirectory(prefix="pluginmaster-worktree-") as tmp_dir:
        worktree_dir = Path(tmp_dir) / "main"
        tmp_branch = f"publish-main-{worktree_dir.parent.name}"
        run_cmd(["git", "-C", str(repo_dir), "worktree", "add", "--detach", str(worktree_dir)])
        try:
            run_cmd(["git", "-C", str(worktree_dir), "checkout", "--orphan", tmp_branch])
            run_cmd(["git", "-C", str(worktree_dir), "rm", "-rf", "--ignore-unmatch", "."])
            manifest_file = worktree_dir / "pluginmaster.json"
            manifest_file.write_bytes(new_content.encode("utf-8"))
            run_cmd(["git", "-C", str(worktree_dir), "add", "pluginmaster.json"])
            commit_msg = f"chore: 发布 {internal_name} {assembly_version} (API {api_level})"
            run_cmd(["git", "-C", str(worktree_dir), "commit", "-m", commit_msg])
            run_cmd(["git", "-C", str(worktree_dir), "push", "--force", "origin", "HEAD:main"])
            print(f"[git] Pushed origin/main: {commit_msg}")
            run_cmd(["gh", "workflow", "run", "sync-r2.yml", "--ref", "master"], cwd=repo_dir)
            print("[gh] Triggered sync-r2.yml on master")
        finally:
            subprocess.run(
                ["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(worktree_dir)],
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "-C", str(repo_dir), "branch", "-D", tmp_branch],
                capture_output=True,
                text=True,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish private plugin zip to R2 and update main pluginmaster.json")
    parser.add_argument("--zip", required=True, help="Path to release latest.zip")
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parent.parent),
        help="Path to DalamudPlugins repository",
    )
    parser.add_argument("--bucket", default="dalamud-plugins-distribute", help="R2 bucket name")
    parser.add_argument("--cdn-base-url", default="https://plugins.atmoomen.top", help="CDN base URL")
    parser.add_argument("--dry-run", action="store_true", help="Validate only without uploading or pushing")
    args = parser.parse_args()

    zip_path = Path(args.zip).resolve()
    repo_dir = Path(args.repo).resolve()
    cdn_base_url = args.cdn_base_url.rstrip("/")

    internal_name, assembly_version, api_level = read_plugin_manifest_from_zip(zip_path)
    verify_r2_rule(repo_dir, internal_name)

    object_key = f"releases/{internal_name}/{assembly_version}/latest.zip"
    download_url = f"{cdn_base_url}/{object_key}"

    if args.dry_run:
        print(f"[dry-run] Verified {zip_path} -> {internal_name} {assembly_version} (API {api_level})")
        print(f"[dry-run] Target R2 object: {args.bucket}/{object_key}")
    else:
        upload_zip_to_r2(args.bucket, object_key, zip_path)

    push_main_manifest(
        repo_dir=repo_dir,
        internal_name=internal_name,
        assembly_version=assembly_version,
        api_level=api_level,
        download_url=download_url,
        dry_run=args.dry_run,
    )

    print(f"[done] Release URL: {download_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
