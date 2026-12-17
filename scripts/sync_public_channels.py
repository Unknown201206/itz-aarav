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
    """Keep only public non-tokenized HLS/MP4/WebM links; exclude DRM/DASH/token streams."""
    if not isinstance(url, str):
        return False
    low = url.strip().lower()
    if not low.startswith(("http://", "https://")):
        return False
    if ".mpd" in low or "__hdnea" in low or "drm" in low or "token=" in low or "cookie=" in low:
        return False
    return True


def fetch_text(url, timeout=25):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        return resp.read().decode("utf-8", errors="replace")


def probe_stream(url, timeout=3.5):
    """Fast HEAD -> small GET check. Returns 'alive' or 'dead'."""
    for method in ("HEAD", "GET"):
        try:
            req_headers = dict(HEADERS)
            if method == "GET":
                req_headers["Range"] = "bytes=0-1024"
            req = urllib.request.Request(url, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                code = getattr(resp, "status", 200)
                if 200 <= code < 400:
                    return "alive"
                if method == "HEAD" and code in (400, 403, 405, 501):
                    continue
                return "dead"
        except urllib.error.HTTPError as he:
            if method == "HEAD" and he.code in (400, 403, 405, 501):
                continue
            return "dead"
        except Exception:
            if method == "HEAD":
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

    index_payload = {
        "updated_at": now_iso,
        "repo": cfg.get("repo", "Unknown201206/itz-aarav"),
        "branch": cfg.get("branch", "main"),
        "sync_sources": index_sources,
    }
    with open(os.path.join(OUT_DIR, "index.json"), "w", encoding="utf-8") as idxf:
        json.dump(index_payload, idxf, ensure_ascii=False, indent=2)

    print(f"[DONE] All sources synced & health-checked at {now_iso}")


if __name__ == "__main__":
    main()
