#!/usr/bin/env python3
"""Build a public/free-to-watch channel catalogue for AaRAv's existing Shaka player.

Imports only HTTPS HLS/MP4/WebM stream URLs from configured public sources.
It deliberately drops DASH/MPD, DRM keys, cookies, auth headers and tokenized URLs.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import ipaddress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, parse_qsl
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

ROOT = Path(__file__).resolve().parents[1]
SOURCES_FILE = ROOT / "channel-sources.json"
DATA_FILE = ROOT / "channel-data.json"
SOURCE_OUT = ROOT / "data" / "sources"
USER_AGENT = "AaRav-Channel-Hub/1.0 (+public-channel-catalogue)"
MAX_BYTES = 18 * 1024 * 1024
TIMEOUT = 35
SUPPORTED_SUFFIXES = (".m3u8", ".mp4", ".webm")
BLOCKED_QUERY_KEYS = {
    "token", "access_token", "auth", "authorization", "cookie", "hdnea",
    "hdnea__", "signature", "sig", "jwt", "key", "license", "expires",
    "expire", "exp", "hmac", "session", "sessionid", "st", "e", "hdnea_"
}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def fetch_text(url: str) -> str:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/plain,*/*"})
    with urlopen(req, timeout=TIMEOUT) as resp:
        status = getattr(resp, "status", 200)
        if status < 200 or status >= 300:
            raise RuntimeError(f"HTTP {status}")
        body = resp.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise RuntimeError("Feed exceeded the 18 MB safety limit")
        charset = resp.headers.get_content_charset() or "utf-8"
        return body.decode(charset, errors="replace")


def safe_stream_url(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 4096:
        return None
    try:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return None
        host = parsed.hostname.lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            return None
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                return None
        except ValueError:
            pass
        path = parsed.path.lower()
        if not any(path.endswith(ext) for ext in SUPPORTED_SUFFIXES):
            fmt = dict((k.lower(), v.lower()) for k, v in parse_qsl(parsed.query, keep_blank_values=True))
            if fmt.get("format") not in {"hls", "m3u8", "mp4", "webm"} and fmt.get("type") not in {"hls", "m3u8"}:
                return None
        query_keys = {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=True)}
        if query_keys.intersection(BLOCKED_QUERY_KEYS):
            return None
        return value
    except Exception:
        return None


def clean_text(value, fallback="") -> str:
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return fallback
    return re.sub(r"\s+", " ", value).strip()[:240] or fallback


def first_value(obj: dict, keys: tuple[str, ...], default=""):
    for key in keys:
        val = obj.get(key)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return val
    return default


def flatten_category(value) -> str:
    if isinstance(value, list):
        return clean_text(", ".join(clean_text(x) for x in value if clean_text(x)))
    if isinstance(value, dict):
        return clean_text(first_value(value, ("name", "title", "id")))
    return clean_text(value)


def normalize_country(value) -> str:
    if isinstance(value, dict):
        value = first_value(value, ("code", "iso", "country_code", "name"))
    return clean_text(value).upper()[:3]


def safe_logo(value) -> str:
    if not isinstance(value, str):
        return ""
    try:
        p = urlparse(value.strip())
        if p.scheme == "https" and p.hostname and not p.username and not p.password:
            return value.strip()[:2048]
    except Exception:
        pass
    return ""


def channel_id(name: str, country: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "channel"
    digest = hashlib.sha1((name.lower() + "|" + country.lower()).encode("utf-8")).hexdigest()[:8]
    return f"{base}-{country.lower() or 'xx'}-{digest}"


def canonical_key(name: str, country: str) -> str:
    clean = re.sub(r"\b(4k|uhd|fhd|hd|sd|720p|1080p|2160p)\b", " ", name.lower())
    clean = re.sub(r"[^a-z0-9]+", " ", clean).strip()
    return clean + "|" + country.lower()


def parse_m3u(text: str, source: dict) -> list[dict]:
    rows: list[dict] = []
    current = None
    has_header_options = False
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            head, _, title = line.partition(",")
            attrs = {k.lower(): v for k, v in re.findall(r'([\w-]+)="([^"]*)"', head)}
            current = {
                "name": clean_text(attrs.get("tvg-name") or title, "Unnamed channel"),
                "external_id": clean_text(attrs.get("tvg-id")),
                "logo": safe_logo(attrs.get("tvg-logo", "")),
                "category": clean_text(attrs.get("group-title") or source.get("scope", "TV")),
                "country": normalize_country(attrs.get("tvg-country") or ("IN" if source.get("scope") == "India" else "")),
                "language": clean_text(attrs.get("tvg-language")),
                "urls": []
            }
            has_header_options = False
        elif current is not None and (line.startswith("#EXTVLCOPT:") or line.startswith("#KODIPROP:") or line.startswith("#EXTHTTP:")):
            # Header injection or player-specific directives are not imported.
            has_header_options = True
        elif current is not None and not line.startswith("#"):
            url = safe_stream_url(line)
            if url and not has_header_options:
                current["urls"].append(url)
                rows.append(current)
            current = None
            has_header_options = False
    return rows


def get_json_items(data) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("channels", "data", "items", "results", "streams"):
        candidate = data.get(key)
        if isinstance(candidate, list):
            return [x for x in candidate if isinstance(x, dict)]
        if isinstance(candidate, dict):
            return [dict(v, id=k) if isinstance(v, dict) and "id" not in v else v for k, v in candidate.items() if isinstance(v, dict)]
    for value in data.values():
        if isinstance(value, list) and value and all(isinstance(x, dict) for x in value):
            return value
    return [data]


def extract_json_urls(item: dict) -> list[str]:
    urls = []
    # Only known public media URL fields are retained; credentials/DRM properties are never copied.
    for key in ("stream_url", "streamUrl", "url", "play_url", "playUrl", "src", "manifest", "hls", "m3u8"):
        value = item.get(key)
        if isinstance(value, str):
            u = safe_stream_url(value)
            if u and u not in urls:
                urls.append(u)
    for key in ("streams", "sources", "backups", "backup_streams"):
        values = item.get(key)
        if isinstance(values, dict):
            values = list(values.values())
        if isinstance(values, list):
            for entry in values:
                if isinstance(entry, str):
                    u = safe_stream_url(entry)
                elif isinstance(entry, dict):
                    raw = first_value(entry, ("url", "stream_url", "src", "manifest"))
                    u = safe_stream_url(raw)
                else:
                    u = None
                if u and u not in urls:
                    urls.append(u)
    return urls


def parse_json_feed(text: str, source: dict) -> list[dict]:
    data = json.loads(text)
    rows = []
    for item in get_json_items(data):
        name = clean_text(first_value(item, ("name", "title", "channel_name", "display_name")), "")
        if not name:
            continue
        urls = extract_json_urls(item)
        if not urls:
            continue
        country = normalize_country(first_value(item, ("country_code", "country", "broadcast_area"), ""))
        if source.get("scope") == "India" and not country:
            country = "IN"
        categories = flatten_category(item.get("categories") or item.get("category") or item.get("group"))
        if not categories:
            categories = clean_text(source.get("scope", "TV"))
        language = clean_text(first_value(item, ("language", "lang", "tvg-language")))
        availability = clean_text(first_value(item, ("availability", "status", "state")), "listed").lower()
        rows.append({
            "name": name,
            "external_id": clean_text(first_value(item, ("id", "channel_id", "tvg_id", "slug", "code"))),
            "logo": safe_logo(first_value(item, ("logo", "icon", "image", "tvg_logo"))),
            "category": categories,
            "country": country,
            "language": language,
            "urls": urls,
            "availability": availability
        })
    return rows


def normalize_rows(rows: list[dict], source: dict, synced_at: str) -> list[dict]:
    normalized = []
    seen = set()
    for row in rows:
        name = clean_text(row.get("name"), "")
        urls = []
        for u in row.get("urls", []):
            clean = safe_stream_url(u)
            if clean and clean not in urls:
                urls.append(clean)
        if not name or not urls:
            continue
        country = normalize_country(row.get("country"))
        key = canonical_key(name, country)
        if key in seen:
            continue
        seen.add(key)
        normalized.append({
            "id": channel_id(name, country),
            "name": name,
            "country": country,
            "language": clean_text(row.get("language")),
            "category": clean_text(row.get("category"), source.get("scope", "TV")),
            "logo": safe_logo(row.get("logo")),
            "stream_url": urls[0],
            "backup_streams": urls[1:],
            "source_ids": [source["id"]],
            "source_names": [source["name"]],
            "availability": clean_text(row.get("availability"), "listed").lower(),
            "format": "HLS" if ".m3u8" in urls[0].lower() else ("MP4" if ".mp4" in urls[0].lower() else "WebM"),
            "updated_at": synced_at
        })
    return normalized


def merge_sources(source_lists: dict[str, list[dict]]) -> list[dict]:
    merged: dict[str, dict] = {}
    for sid, rows in source_lists.items():
        for row in rows:
            key = canonical_key(row["name"], row.get("country", ""))
            if key not in merged:
                merged[key] = dict(row)
                merged[key]["source_ids"] = list(row.get("source_ids", []))
                merged[key]["source_names"] = list(row.get("source_names", []))
                merged[key]["backup_streams"] = list(row.get("backup_streams", []))
                merged[key]["stream_sources"] = [{"source_id": sid, "url": row["stream_url"]}]
            else:
                target = merged[key]
                for source_id in row.get("source_ids", []):
                    if source_id not in target["source_ids"]:
                        target["source_ids"].append(source_id)
                for source_name in row.get("source_names", []):
                    if source_name not in target["source_names"]:
                        target["source_names"].append(source_name)
                for url in [row.get("stream_url", ""), *row.get("backup_streams", [])]:
                    if url and url != target.get("stream_url") and url not in target["backup_streams"]:
                        target["backup_streams"].append(url)
                        target["stream_sources"].append({"source_id": sid, "url": url})
                if not target.get("logo") and row.get("logo"):
                    target["logo"] = row["logo"]
                if not target.get("language") and row.get("language"):
                    target["language"] = row["language"]
                if "sports" in (row.get("category", "").lower()) and "sports" not in target.get("category", "").lower():
                    target["category"] = row["category"]
    result = list(merged.values())
    for row in result:
        row["source_ids"] = sorted(set(row.get("source_ids", [])))
        row["source_names"] = sorted(set(row.get("source_names", [])))
    result.sort(key=lambda x: (x.get("name", "").lower(), x.get("country", "")))
    return result


def main() -> int:
    config = load_json(SOURCES_FILE, {"sources": []})
    previous = load_json(DATA_FILE, {"channels": [], "sources": []})
    previous_sources = {x.get("id"): x for x in previous.get("sources", []) if isinstance(x, dict)}
    previous_master = previous.get("channels", []) if isinstance(previous.get("channels", []), list) else []
    SOURCE_OUT.mkdir(parents=True, exist_ok=True)
    sync_at = now_iso()
    source_status = []
    source_lists: dict[str, list[dict]] = {}
    success_count = stale_count = 0

    for source in config.get("sources", []):
        sid = source.get("id", "")
        if not source.get("auto_import"):
            source_status.append({
                "id": sid,
                "name": source.get("name", sid),
                "type": source.get("type", "reference"),
                "status": "review_only",
                "channel_count": 0,
                "last_fetched": None,
                "last_success": None,
                "message": "Not auto-imported: source format or rights require manual review."
            })
            continue

        source_path = SOURCE_OUT / f"{sid}.json"
        previous_source_json = load_json(source_path, {"channels": []})
        try:
            raw = fetch_text(source["url"])
            if source["type"] == "m3u":
                parsed_rows = parse_m3u(raw, source)
            elif source["type"] == "json":
                parsed_rows = parse_json_feed(raw, source)
            else:
                raise RuntimeError("Unsupported source type")
            normalized = normalize_rows(parsed_rows, source, sync_at)
            if not normalized:
                raise RuntimeError("Feed fetched successfully but no eligible public HLS/MP4/WebM records were found")
            source_lists[sid] = normalized
            source_path.write_text(json.dumps({
                "schema_version": 1,
                "source_id": sid,
                "source_name": source.get("name"),
                "source_url": source.get("url"),
                "generated_at": sync_at,
                "channels": normalized
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            old = previous_sources.get(sid, {})
            source_status.append({
                "id": sid,
                "name": source.get("name", sid),
                "type": source.get("type"),
                "status": "ok",
                "channel_count": len(normalized),
                "last_fetched": sync_at,
                "last_success": sync_at,
                "message": "Feed fetched; only non-tokenized HTTPS HLS/MP4/WebM links retained."
            })
            success_count += 1
        except Exception as exc:
            old_rows = previous_source_json.get("channels", []) if isinstance(previous_source_json, dict) else []
            if old_rows:
                source_lists[sid] = old_rows
                stale_count += 1
                old = previous_sources.get(sid, {})
                source_status.append({
                    "id": sid,
                    "name": source.get("name", sid),
                    "type": source.get("type"),
                    "status": "stale",
                    "channel_count": len(old_rows),
                    "last_fetched": sync_at,
                    "last_success": old.get("last_success"),
                    "message": f"Fetch failed; retained the previous catalogue snapshot. Reason: {str(exc)[:180]}"
                })
            else:
                source_status.append({
                    "id": sid,
                    "name": source.get("name", sid),
                    "type": source.get("type"),
                    "status": "error",
                    "channel_count": 0,
                    "last_fetched": sync_at,
                    "last_success": None,
                    "message": str(exc)[:220]
                })
            print(f"[WARN] {sid}: {exc}", file=sys.stderr)

    channels = merge_sources(source_lists)
    # If all configured sources fail on the first run, do not erase any existing output.
    if not channels and previous_master:
        channels = previous_master
    last_successful_sync = sync_at if success_count else previous.get("last_successful_sync")
    # IMPORTANT: channels must be the first array-valued property. The existing
    # player selects the first nested array of objects before matching `id`.
    output = {
        "schema_version": 1,
        "channels": channels,
        "generated_at": sync_at,
        "last_successful_sync": last_successful_sync,
        "summary": {
            "unique_channels": len(channels),
            "source_feeds": len(config.get("sources", [])),
            "successful_sources": success_count,
            "stale_sources": stale_count
        },
        "sources": source_status
    }
    DATA_FILE.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(output["summary"], indent=2))
    return 0 if channels or success_count else 1


if __name__ == "__main__":
    raise SystemExit(main())
