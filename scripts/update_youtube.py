#!/usr/bin/env python3
"""Hourly updater: pulls YouTube stats for the Saud & Shaqran channel
into data.json. X and TikTok sections are left untouched.
Requires env YOUTUBE_API_KEY (YouTube Data API v3). Stdlib only."""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

CHANNEL_ID = "UCX_NewOFsyfRNzKz4AgwkuQ"
API = "https://www.googleapis.com/youtube/v3"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
DATA = os.path.join(ROOT, "data.json")


def get(path, params):
    params = dict(params)
    params["key"] = os.environ["YOUTUBE_API_KEY"]
    url = f"{API}/{path}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def main():
    if not os.environ.get("YOUTUBE_API_KEY"):
        print("YOUTUBE_API_KEY is not set", file=sys.stderr)
        return 1
    with open(DATA, encoding="utf-8") as f:
        data = json.load(f)

    ch = get("channels", {"part": "statistics", "id": CHANNEL_ID})
    items = ch.get("items", [])
    if not items:
        print("Channel not found", file=sys.stderr)
        return 1
    stats = items[0]["statistics"]
    yt = data.setdefault("youtube", {})
    yt["subscribers"] = int(stats.get("subscriberCount", yt.get("subscribers", 0)))
    yt["total_views"] = int(stats.get("viewCount", yt.get("total_views", 0)))

    episodes = yt.get("episodes", [])
    ids = [e["id"] for e in episodes if e.get("id")]
    if ids:
        vids = get("videos", {"part": "statistics", "id": ",".join(ids), "maxResults": 50})
        by_id = {v["id"]: v.get("statistics", {}) for v in vids.get("items", [])}
        for e in episodes:
            s = by_id.get(e["id"])
            if s:
                e["views"] = int(s.get("viewCount", e["views"]))
                e["likes"] = int(s.get("likeCount", e["likes"]))
                e["comments"] = int(s.get("commentCount", e["comments"]))

    data["updated_at"] = datetime.now(ZoneInfo("Asia/Riyadh")).isoformat(timespec="seconds")
    data["source"] = "GitHub Actions — YouTube API"
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print("data.json updated:", data["updated_at"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
