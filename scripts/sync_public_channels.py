#!/usr/bin/env python3
import hashlib
import json
import os
import re
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "channel-sources.json")
OUT_DIR = os.path.join(ROOT, "data", "sources")
os.makedirs(OUT_DIR, exist_ok=True)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AaRAvChannelHubBot/2.0)",
    "Accept": "*/*",
}


def fetch_text(url, timeout=25):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_m3u(text, source_id, default_category="General"):
    channels = []
    seen_urls = set()
    lines = text.splitlines()
    current_meta = None

    attr_re = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')

    for raw_line in lines:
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
                "lang": attrs.get("tvg-language", "").strip(),
            }
        elif not line.startswith("#") and current_meta:
            url = line
            if url.startswith(("http://", "https://")) and url not in seen_urls:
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
                    }
                )
            current_meta = None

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
    skip_keywords = ("willow", "iptv-org", "package", "manifest", "schema")

    for key, url in pattern.findall(js_text):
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

    print(f"[EVORA] Discovered {len(discovered)} live JSON feed(s)")
    return discovered


def main():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index_sources = []

    # 1. Sync public M3U playlists into separate lightweight JSON files
    for src in cfg.get("sync_sources", []):
        sid = src["id"]
        out_file = os.path.join(OUT_DIR, f"{sid}.json")
        status = "ok"
        error_msg = ""
        channels = []

        try:
            raw = fetch_text(src["url"], timeout=30)
            channels = parse_m3u(raw, sid, src.get("category", "General"))
            if not channels:
                raise ValueError("0 valid streams parsed")

            payload = {
                "id": sid,
                "name": src["name"],
                "updated_at": now_iso,
                "count": len(channels),
                "channels": channels,
            }
            with open(out_file, "w", encoding="utf-8") as wf:
                json.dump(payload, wf, ensure_ascii=False, separators=(",", ":"))
            print(f"[OK] {sid}: {len(channels)} channels saved")
        except Exception as exc:
            status = "stale"
            error_msg = str(exc)[:180]
            print(f"[WARN] {sid} failed ({error_msg}); preserving previous snapshot if present")
            if os.path.exists(out_file):
                try:
                    with open(out_file, "r", encoding="utf-8") as ef:
                        prev = json.load(ef)
                        channels = prev.get("channels", [])
                except Exception:
                    channels = []

        index_sources.append(
            {
                "id": sid,
                "name": src["name"],
                "badge": src.get("badge", "IPTV"),
                "category": src.get("category", "Global"),
                "mode": "sync",
                "file": f"{sid}.json",
                "count": len(channels),
                "status": status,
                "error": error_msg,
            }
        )

    # 2. Auto-discover EVORA live JSON endpoints (FanCode, SonyLIV, etc.)
    evora_feeds = discover_evora_live_feeds(cfg.get("evora_config_url", ""))
    evora_out = os.path.join(OUT_DIR, "evora-live-feeds.json")
    if evora_feeds or not os.path.exists(evora_out):
        with open(evora_out, "w", encoding="utf-8") as ef:
            json.dump({"updated_at": now_iso, "feeds": evora_feeds}, ef, ensure_ascii=False, indent=2)

    # 3. Write compact master index (only ~2 KB)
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

    print(f"[DONE] Index updated at {now_iso}")


if __name__ == "__main__":
    main()
