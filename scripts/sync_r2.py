#!/usr/bin/env python3
"""Sync Dalamud pluginmaster.json, release archives, and icons to Cloudflare R2."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

META_STATE_KEY = ".meta/sync-state.json"
PLUGINMASTER_KEY = "pluginmaster.json"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
MANIFEST_CACHE_CONTROL = "public, max-age=60, must-revalidate"
RETENTION_DAYS = 14
ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")

CONTENT_TYPE_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
}
EXT_TO_CONTENT_TYPE = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def create_s3_client(account_id: str, access_key: str, secret_key: str):
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(retries={"max_attempts": 3, "mode": "standard"}),
    )


def load_pluginmaster(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not data:
        raise RuntimeError(f"Invalid or empty pluginmaster.json: {path}")

    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise RuntimeError(f"Entry #{idx} is not a JSON object")
        for field in ("InternalName", "AssemblyVersion"):
            if not str(entry.get(field, "")).strip():
                raise RuntimeError(f"Entry #{idx} missing required field: {field}")
        if not (
            str(entry.get("DownloadLinkInstall", "")).strip()
            or str(entry.get("DownloadLinkUpdate", "")).strip()
        ):
            raise RuntimeError(f"Entry #{idx} ({entry['InternalName']}) missing download link")

    return data


def r2_get_bytes(s3: Any, bucket: str, key: str) -> bytes | None:
    try:
        resp = s3.get_object(Bucket=bucket, Key=key)
        return resp["Body"].read()
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def r2_list_keys(s3: Any, bucket: str, prefix: str) -> set[str]:
    keys: set[str] = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            keys.add(obj["Key"])
    return keys


def build_http_headers(url: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"User-Agent": "DalamudPlugins-R2-Sync/1.0"}
    github_token = os.environ.get("GITHUB_TOKEN", "").strip()
    host = urllib.parse.urlsplit(url).hostname or ""
    if github_token and (
        host == "github.com"
        or host.endswith(".github.com")
        or host.endswith(".githubusercontent.com")
    ):
        headers["Authorization"] = f"Bearer {github_token}"
    if extra:
        headers.update(extra)
    return headers


def fetch_url_with_retries(
    url: str,
    extra_headers: dict[str, str] | None = None,
    attempts: int = 3,
    timeout: int = 120,
) -> tuple[int, dict[str, str], bytes]:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, headers=build_http_headers(url, extra_headers))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                resp_headers = {k.lower(): v for k, v in exc.headers.items()}
                return 304, resp_headers, b""
            last_error = exc
            if exc.code in (400, 401, 403, 404, 410):
                raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
        except Exception as exc:
            last_error = exc

        if attempt < attempts:
            time.sleep(2 * attempt)

    raise RuntimeError(f"Failed fetching {url} after {attempts} attempts: {last_error}")


def load_rules(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    rules: dict[str, dict[str, Any]] = {}
    for item in data.get("plugins", []) or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("internalName", "")).strip()
        if name:
            rules[name] = item
    return rules


def sync_releases(
    s3: Any,
    bucket: str,
    entries: list[dict[str, Any]],
    existing_keys: set[str],
    cdn_base_url: str,
    rules_by_name: dict[str, dict[str, Any]],
    force_recheck: bool,
) -> set[str]:
    referenced_keys: set[str] = set()
    processed: set[str] = set()

    for entry in entries:
        internal_name = str(entry["InternalName"]).strip()
        version = str(entry["AssemblyVersion"]).strip()
        key = f"releases/{internal_name}/{version}/latest.zip"
        referenced_keys.add(key)

        if key in processed:
            continue
        processed.add(key)

        source_url = (
            str(entry.get("DownloadLinkInstall", "")).strip()
            or str(entry.get("DownloadLinkUpdate", "")).strip()
        )
        rule = rules_by_name.get(internal_name, {})
        is_r2_direct = (
            str(rule.get("distribution", "")).strip().lower() == "r2"
            or source_url.startswith(f"{cdn_base_url}/")
        )

        if is_r2_direct:
            if key not in existing_keys:
                raise RuntimeError(f"R2 direct release object missing in bucket: {key}")
            print(f"[verify] {key} present in R2 (direct)")
            continue

        if key in existing_keys and not force_recheck:
            print(f"[skip] {key} already exists in R2")
            continue

        print(f"[sync] Downloading {source_url} -> {key}")
        status, _, body = fetch_url_with_retries(source_url)
        if status != 200 or not body:
            raise RuntimeError(f"Invalid download response for {key}: status={status}, size={len(body)}")
        if len(body) < 4 or not any(body.startswith(magic) for magic in ZIP_MAGICS):
            raise RuntimeError(f"Downloaded file for {key} is not a valid ZIP archive")

        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ContentType="application/zip",
            CacheControl=IMMUTABLE_CACHE_CONTROL,
        )
        existing_keys.add(key)
        print(f"[uploaded] {key} ({len(body)} bytes)")

    return referenced_keys


def detect_icon_extension(url: str, content_type: str) -> str:
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in CONTENT_TYPE_TO_EXT:
        return CONTENT_TYPE_TO_EXT[mime]
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    if suffix in EXT_TO_CONTENT_TYPE:
        return suffix
    return ".png"


def sync_icons(
    s3: Any,
    bucket: str,
    entries: list[dict[str, Any]],
    existing_keys: set[str],
    icon_state: dict[str, dict[str, str]],
    force_recheck: bool,
) -> tuple[dict[tuple[str, str], str], set[str]]:
    url_to_key: dict[tuple[str, str], str] = {}
    referenced_keys: set[str] = set()

    for entry in entries:
        icon_url = str(entry.get("IconUrl", "")).strip()
        if not icon_url:
            continue
        internal_name = str(entry["InternalName"]).strip()
        pair = (internal_name, icon_url)
        if pair in url_to_key:
            continue

        state_id = f"{internal_name}|{icon_url}"
        cached = icon_state.get(state_id, {})
        cached_key = cached.get("key", "")
        extra_headers: dict[str, str] = {}
        if not force_recheck and cached_key and cached_key in existing_keys:
            if cached.get("etag"):
                extra_headers["If-None-Match"] = cached["etag"]
            if cached.get("lastModified"):
                extra_headers["If-Modified-Since"] = cached["lastModified"]

        status, resp_headers, body = fetch_url_with_retries(icon_url, extra_headers=extra_headers)
        if status == 304 and cached_key and cached_key in existing_keys:
            url_to_key[pair] = cached_key
            referenced_keys.add(cached_key)
            print(f"[skip] icon {cached_key} (304 Not Modified)")
            continue

        if status != 200 or not body:
            raise RuntimeError(f"Invalid icon response for {icon_url}: status={status}, size={len(body)}")

        digest = hashlib.sha256(body).hexdigest()[:8]
        ext = detect_icon_extension(icon_url, resp_headers.get("content-type", ""))
        key = f"icons/{internal_name}-{digest}{ext}"
        content_type = EXT_TO_CONTENT_TYPE.get(ext, "application/octet-stream")

        if key not in existing_keys or force_recheck:
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                CacheControl=IMMUTABLE_CACHE_CONTROL,
            )
            existing_keys.add(key)
            print(f"[uploaded] icon {key} ({len(body)} bytes)")
        else:
            print(f"[reuse] icon {key}")

        icon_state[state_id] = {
            "key": key,
            "etag": resp_headers.get("etag", ""),
            "lastModified": resp_headers.get("last-modified", ""),
        }
        url_to_key[pair] = key
        referenced_keys.add(key)

    return url_to_key, referenced_keys


def build_cdn_manifest(
    entries: list[dict[str, Any]],
    cdn_base_url: str,
    icon_map: dict[tuple[str, str], str],
) -> bytes:
    rewritten: list[dict[str, Any]] = []
    for entry in entries:
        clone = dict(entry)
        internal_name = str(clone["InternalName"]).strip()
        version = str(clone["AssemblyVersion"]).strip()
        release_url = f"{cdn_base_url}/releases/{internal_name}/{version}/latest.zip"
        clone["DownloadLinkInstall"] = release_url
        clone["DownloadLinkUpdate"] = release_url

        icon_url = str(clone.get("IconUrl", "")).strip()
        if icon_url:
            icon_key = icon_map[(internal_name, icon_url)]
            clone["IconUrl"] = f"{cdn_base_url}/{icon_key}"

        rewritten.append(clone)

    return (json.dumps(rewritten, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def purge_cache_urls(zone_id: str, token: str, urls: list[str]) -> None:
    deduped = list(dict.fromkeys(url for url in urls if url))
    if not deduped:
        return

    for idx in range(0, len(deduped), 30):
        batch = deduped[idx : idx + 30]
        payload = json.dumps({"files": batch}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache",
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        if not result.get("success"):
            raise RuntimeError(f"Cloudflare purge_cache failed: {result}")
        for url in batch:
            print(f"[purged] {url}")


def reconcile_retention(
    s3: Any,
    bucket: str,
    existing_keys: set[str],
    referenced_keys: set[str],
    state: dict[str, Any],
    now: datetime,
    rules_by_name: dict[str, dict[str, Any]],
    cdn_base_url: str,
) -> list[str]:
    unreferenced: dict[str, str] = state.setdefault("unreferencedSince", {})
    for key in referenced_keys:
        unreferenced.pop(key, None)

    purged_urls: list[str] = []
    cutoff = now - timedelta(days=RETENTION_DAYS)
    for key in sorted(existing_keys - referenced_keys):
        if key.startswith("releases/"):
            parts = key.split("/", 2)
            plugin_name = parts[1] if len(parts) >= 2 else ""
            if bool(rules_by_name.get(plugin_name, {}).get("immediatePurge", False)):
                s3.delete_object(Bucket=bucket, Key=key)
                unreferenced.pop(key, None)
                purged_urls.append(f"{cdn_base_url}/{key}")
                print(f"[deleted-immediate] unreferenced object {key}")
                continue

        since_raw = unreferenced.get(key)
        if not since_raw:
            unreferenced[key] = now.isoformat()
            continue

        since_dt = datetime.fromisoformat(since_raw)
        if since_dt <= cutoff:
            s3.delete_object(Bucket=bucket, Key=key)
            unreferenced.pop(key, None)
            print(f"[deleted] expired unreferenced object {key} (since {since_raw})")

    for stale_key in list(unreferenced.keys()):
        if stale_key not in existing_keys:
            unreferenced.pop(stale_key, None)

    return purged_urls


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Dalamud pluginmaster and assets to R2")
    parser.add_argument("--pluginmaster", required=True, help="Path to source pluginmaster.json")
    parser.add_argument("--rules", default="", help="Path to plugin-release-rules.json")
    parser.add_argument("--force-recheck", action="store_true", help="Re-download and re-upload all assets")
    parser.add_argument("--force-purge", action="store_true", help="Force manifest upload and CDN cache purge")
    args = parser.parse_args()

    account_id = require_env("R2_ACCOUNT_ID")
    access_key = require_env("R2_ACCESS_KEY_ID")
    secret_key = require_env("R2_SECRET_ACCESS_KEY")
    zone_id = require_env("CF_ZONE_ID")
    purge_token = require_env("CF_PURGE_API_TOKEN")
    bucket = os.environ.get("R2_BUCKET_NAME", "dalamud-plugins-distribute").strip()
    cdn_base_url = os.environ.get("CDN_BASE_URL", "https://plugins.atmoomen.top").strip().rstrip("/")

    entries = load_pluginmaster(Path(args.pluginmaster))
    rules_by_name = load_rules(Path(args.rules) if args.rules else None)
    s3 = create_s3_client(account_id, access_key, secret_key)

    raw_state = r2_get_bytes(s3, bucket, META_STATE_KEY)
    state: dict[str, Any] = json.loads(raw_state.decode("utf-8")) if raw_state else {}
    icon_state: dict[str, dict[str, str]] = state.setdefault("icons", {})
    state.setdefault("unreferencedSince", {})

    existing_releases = r2_list_keys(s3, bucket, "releases/")
    existing_icons = r2_list_keys(s3, bucket, "icons/")

    referenced_releases = sync_releases(
        s3=s3,
        bucket=bucket,
        entries=entries,
        existing_keys=existing_releases,
        cdn_base_url=cdn_base_url,
        rules_by_name=rules_by_name,
        force_recheck=args.force_recheck,
    )
    icon_map, referenced_icons = sync_icons(
        s3=s3,
        bucket=bucket,
        entries=entries,
        existing_keys=existing_icons,
        icon_state=icon_state,
        force_recheck=args.force_recheck,
    )

    manifest_bytes = build_cdn_manifest(entries, cdn_base_url, icon_map)
    current_manifest = r2_get_bytes(s3, bucket, PLUGINMASTER_KEY)

    purge_urls: list[str] = []
    if current_manifest != manifest_bytes or args.force_recheck or args.force_purge:
        s3.put_object(
            Bucket=bucket,
            Key=PLUGINMASTER_KEY,
            Body=manifest_bytes,
            ContentType="application/json; charset=utf-8",
            CacheControl=MANIFEST_CACHE_CONTROL,
        )
        print(f"[uploaded] {PLUGINMASTER_KEY} ({len(manifest_bytes)} bytes)")
        purge_urls.append(f"{cdn_base_url}/{PLUGINMASTER_KEY}")
    else:
        print(f"[skip] {PLUGINMASTER_KEY} unchanged")

    referenced_all = referenced_releases | referenced_icons
    existing_all = existing_releases | existing_icons
    purge_urls.extend(
        reconcile_retention(
            s3=s3,
            bucket=bucket,
            existing_keys=existing_all,
            referenced_keys=referenced_all,
            state=state,
            now=datetime.now(timezone.utc),
            rules_by_name=rules_by_name,
            cdn_base_url=cdn_base_url,
        )
    )
    if purge_urls:
        purge_cache_urls(zone_id, purge_token, purge_urls)

    active_icon_ids = {
        f"{str(e['InternalName']).strip()}|{str(e.get('IconUrl', '')).strip()}"
        for e in entries
        if str(e.get("IconUrl", "")).strip()
    }
    for state_id in list(icon_state.keys()):
        if state_id not in active_icon_ids:
            icon_state.pop(state_id, None)

    new_state_bytes = (json.dumps(state, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if new_state_bytes != raw_state:
        s3.put_object(
            Bucket=bucket,
            Key=META_STATE_KEY,
            Body=new_state_bytes,
            ContentType="application/json; charset=utf-8",
            CacheControl="no-store",
        )
        print(f"[uploaded] {META_STATE_KEY}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
