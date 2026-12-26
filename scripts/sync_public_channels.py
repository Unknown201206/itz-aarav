#!/usr/bin/env python3
import concurrent.futures
import hashlib
import json
import os
import re
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "channel-sources.json")
OUT_DIR = os.path.join(ROOT, "data", "sources")
os.makedirs(OUT_DIR, exist_ok=True)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "*/*",
}

SSL_CTX = ssl.create_default_context()


def is_safe_public_stream(url):
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "0.0.0.0"):
        return False
    return True


def fetch_text(url, timeout=25):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return resp.read().decode("utf-8", errors="replace")


def probe_stream(url, timeout=4.0):
    """Verify real manifest/media bytes without blind HTTP 200 or false geo-block dead marks."""
    import zlib

    for use_range in (True, False):
        try:
            req_headers = dict(HEADERS)
            req_headers["Accept-Encoding"] = "identity"
            if use_range:
                req_headers["Range"] = "bytes=0-8191"

            req = urllib.request.Request(url, headers=req_headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                code = getattr(resp, "status", 200)
                if code < 200 or code >= 400:
                    if use_range and code in (400, 405, 416, 501):
                        continue
                    if code in (401, 403, 429, 451):
                        return "unknown"
                    return "dead"

                raw = resp.read(8192)
                if not raw:
                    return "dead"

                cenc = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in cenc or raw[:2] == b"\x1f\x8b":
                    try:
                        raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw)
                    except Exception:
                        pass

                ctype = (resp.headers.get("Content-Type") or "").lower()
                final_url = (resp.geturl() or url).lower().split("?", 1)[0]
                text_sample = raw.decode("utf-8", errors="ignore").lstrip("\ufeff \t\r\n")
                low_sample = text_sample.lower()

                if (
                    low_sample.startswith("<!doctype html")
                    or low_sample.startswith("<html")
                    or ("text/html" in ctype and not low_sample.startswith("#extm3u"))
                ):
                    return "dead"

                if "<error>" in low_sample and "<code" in low_sample:
                    return "dead"

                is_hls = (
                    final_url.endswith((".m3u8", ".m3u"))
                    or "mpegurl" in ctype
                    or low_sample.startswith("#extm3u")
                )
                if is_hls:
                    if "#extm3u" not in low_sample:
                        return "dead"
                    lines = text_sample.splitlines()[1:]
                    has_entry = any(
                        ln.strip() and (
                            not ln.strip().startswith("#")
                            or ln.strip().upper().startswith(("#EXT-X-STREAM-INF", "#EXTINF"))
                        )
                        for ln in lines
                    )
                    return "alive" if (has_entry or len(raw) >= 4096) else "dead"

                if final_url.endswith(".mpd") or "dash+xml" in ctype:
                    return "alive" if "<mpd" in low_sample else "dead"

                is_media = (
                    "video/" in ctype
                    or "audio/" in ctype
                    or "octet-stream" in ctype
                    or "mp2t" in ctype
                    or final_url.endswith((".ts", ".m4s", ".mp4", ".webm", ".aac", ".mp3"))
                )
                if is_media:
                    return "alive"

                return "unknown"

        except urllib.error.HTTPError as he:
            if use_range and he.code in (400, 405, 416, 501):
                continue
            if he.code in (401, 403, 429, 451):
                return "unknown"
            return "dead"
        except TimeoutError:
            return "dead"
        except Exception:
            if use_range:
                continue
            return "dead"

    return "dead"


def health_check_channels(channels, limit=500):
    """Check up to `limit` streams concurrently without slowing down GitHub Actions."""
    to_check = channels[:limit]
    for ch in channels[limit:]:
        ch["health"] = "unknown"

    with concurrent.futures.ThreadPoolExecutor(max_workers=40) as pool:
        future_map = {pool.submit(probe_stream, ch["url"]): ch for ch in to_check}
        for fut in concurrent.futures.as_completed(future_map):
            ch = future_map[fut]
            try:
                ch["health"] = fut.result()
            except Exception:
                ch["health"] = "dead"

    # Sort alive first, then unknown, then dead
    order = {"alive": 0, "unknown": 1, "dead": 2}
    channels.sort(key=lambda c: order.get(c.get("health", "unknown"), 1))
    return channels


def parse_m3u(text, source_id, default_category="General"):
    channels = []
    seen_urls = set()
    current_meta = None
    attr_re = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTINF:"):
            attrs = dict(attr_re.findall(line))
            comma_idx = line.rfind(",")
            name = line[comma_idx + 1 :].strip() if comma_idx != -1 else attrs.get("tvg-name", "Unnamed")
            name = re.sub(r"\s+", " ", name).strip() or "Unnamed"
            current_meta = {
                "name": name,
                "logo": attrs.get("tvg-logo", "").strip(),
                "group": attrs.get("group-title", "").strip() or default_category,
                "country": attrs.get("tvg-country", "").strip(),
            }
        elif not line.startswith("#") and current_meta:
            url = line.strip()
            if is_safe_public_stream(url) and url not in seen_urls:
                seen_urls.add(url)
                cid = hashlib.md5(f"{source_id}:{url}".encode("utf-8")).hexdigest()[:12]
                channels.append(
                    {
                        "id": cid,
                        "name": current_meta["name"],
                        "logo": current_meta["logo"],
                        "group": current_meta["group"],
                        "country": current_meta["country"],
                        "url": url,
                        "health": "unknown",
                    }
                )
            current_meta = None

    return channels


def parse_json_feed(text, source_id, default_category="General"):
    data = json.loads(text)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = next((v for v in data.values() if isinstance(v, list)), [])
    else:
        items = []

    channels = []
    seen_urls = set()

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        url = (
            item.get("url")
            or item.get("stream_url")
            or item.get("stream")
            or (item.get("streams")[0].get("url") if isinstance(item.get("streams"), list) and item["streams"] and isinstance(item["streams"][0], dict) else "")
            or ""
        ).strip()

        if not is_safe_public_stream(url) or url in seen_urls:
            continue
        seen_urls.add(url)

        name = str(item.get("name") or item.get("title") or f"Channel {idx + 1}").strip()
        cid = hashlib.md5(f"{source_id}:{url}".encode("utf-8")).hexdigest()[:12]
        channels.append(
            {
                "id": cid,
                "name": name,
                "logo": str(item.get("logo") or item.get("tvg_logo") or "").strip(),
                "group": str(item.get("category") or item.get("group") or default_category).strip(),
                "country": str(item.get("country") or "").strip(),
                "url": url,
                "health": "unknown",
            }
        )

    return channels

def discover_evora_live_feeds(config_url):
    """Extract live JSON feed URLs (FanCode, SonyLIV, etc.) from EVORA's config.js."""
    discovered = []
    if not config_url:
        return discovered

    try:
        js_text = fetch_text(config_url, timeout=20)
    except Exception as exc:
        print(f"[EVORA] Skipped config.js discovery: {exc}")
        return discovered

    # Match key/variable names paired with https://...json URLs
    pattern = re.compile(
        r'([a-zA-Z0-9_$-]{2,40})\s*[:=]\s*["\'`](https?://[^"\'`\s]+\.json(?:\?[^"\'`\s]*)?)["\'`]',
        re.IGNORECASE,
    )
    seen = set()
    skip_keywords = ("iptv-org", "package", "manifest", "schema")

    def normalize_url(u):
        return u.strip().replace("/refs/heads/main/", "/main/").rstrip("/")

    for key, raw_url in pattern.findall(js_text):
        url = normalize_url(raw_url)
        low_url = url.lower()
        low_key = key.lower()
        if url in seen or any(k in low_url for k in skip_keywords):
            continue
        seen.add(url)

        label = re.sub(r"[_-]+", " ", key).strip().title()
        if "fancode" in low_url or "fancode" in low_key:
            label = f"FanCode ({label})" if "fancode" not in label.lower() else label
        elif "sony" in low_url or "sony" in low_key:
            label = f"SonyLIV ({label})" if "sony" not in label.lower() else label

        slug = "evora-" + re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:24]
        discovered.append(
            {
                "id": slug,
                "name": label,
                "badge": "EVORA LIVE",
                "category": "Sports",
                "mode": "live_api",
                "url": url,
            }
        )

    print(f"[EVORA] Discovered {len(discovered)} unique live JSON feed(s)")
    return discovered


def discover_evora_repo_files(owner="saptarshiorg", repo="saptarshiorg.github.io", branch="main"):
    """List all .m3u, .m3u8, .json, and .js files across the entire repo & subfolders."""
    tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    try:
        data = json.loads(fetch_text(tree_url, timeout=25))
    except Exception as exc:
        print(f"[EVORA-TREE] Skipped repo scan: {exc}")
        return []

    keep_ext = (".m3u", ".m3u8", ".json", ".js")
    raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/"

    files = []
    for entry in data.get("tree", []):
        path = entry.get("path", "")
        if entry.get("type") == "blob" and path.lower().endswith(keep_ext):
            files.append({"path": path, "url": raw_base + quote(path)})

    print(f"[EVORA-TREE] Found {len(files)} file(s) across repo & subfolders")
    return files


def main():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_sources = []

    for src in cfg.get("sync_sources", []):
        sid = src["id"]
        out_file = os.path.join(OUT_DIR, f"{sid}.json")
        status = "ok"
        error_msg = ""
        channels = []

        try:
            raw = fetch_text(src["url"], timeout=30)
            if src.get("format") == "json":
                channels = parse_json_feed(raw, sid, src.get("category", "General"))
            else:
                channels = parse_m3u(raw, sid, src.get("category", "General"))

            if not channels:
                raise ValueError("0 valid public streams parsed")

            limit = int(src.get("health_check_limit", 400))
            channels = health_check_channels(channels, limit=limit)
            alive_count = sum(1 for c in channels if c.get("health") == "alive")

            payload = {
                "id": sid,
                "name": src["name"],
                "updated_at": now_iso,
                "count": len(channels),
                "alive_count": alive_count,
                "channels": channels,
            }
            with open(out_file, "w", encoding="utf-8") as wf:
                json.dump(payload, wf, ensure_ascii=False, separators=(",", ":"))
            print(f"[OK] {sid}: {alive_count}/{len(channels)} alive")
        except Exception as exc:
            status = "stale"
            error_msg = str(exc)[:180]
            print(f"[WARN] {sid} failed ({error_msg}); keeping previous snapshot")
            if os.path.exists(out_file):
                try:
                    with open(out_file, "r", encoding="utf-8") as ef:
                        prev = json.load(ef)
                        channels = prev.get("channels", [])
                except Exception:
                    channels = []

        alive_count = sum(1 for c in channels if c.get("health") == "alive")
        index_sources.append(
            {
                "id": sid,
                "name": src["name"],
                "badge": src.get("badge", "IPTV"),
                "category": src.get("category", "Global"),
                "mode": "sync",
                "file": f"{sid}.json",
                "count": len(channels),
                "alive_count": alive_count,
                "status": status,
                "error": error_msg,
            }
        )

    # 2. Auto-discover EVORA live JSON endpoints + scan all repo subfolders
    evora_feeds = discover_evora_live_feeds(cfg.get("evora_config_url", ""))
    evora_repo_files = discover_evora_repo_files("saptarshiorg", "saptarshiorg.github.io", "main")
    evora_out = os.path.join(OUT_DIR, "evora-live-feeds.json")
    if evora_feeds or evora_repo_files or not os.path.exists(evora_out):
        with open(evora_out, "w", encoding="utf-8") as ef:
            json.dump(
                {
                    "updated_at": now_iso,
                    "feeds": evora_feeds,
                    "repo_files": evora_repo_files,
                },
                ef,
                ensure_ascii=False,
                indent=2,
            )

    index_payload = {
        "updated_at": now_iso,
        "repo": cfg.get("repo", "Unknown201206/itz-aarav"),
        "branch": cfg.get("branch", "main"),
        "live_sources": cfg.get("live_sources", []),
        "evora_sources": evora_feeds,
        "sync_sources": index_sources,
    }
    with open(os.path.join(OUT_DIR, "index.json"), "w", encoding="utf-8") as idxf:
        json.dump(index_payload, idxf, ensure_ascii=False, indent=2)

    print(f"[  DONE  ]   All  Sources  Synced  &  Health - Checked  at   {now_iso}")


if __name__ == "__main__":
    main()
