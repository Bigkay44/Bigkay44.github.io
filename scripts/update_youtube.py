#!/usr/bin/env python3
"""Scheduled updater (GitHub Actions, every ~5 min): pulls YouTube stats
for the Saud & Shaqran channel into data.json and appends notification
events for anything new since the previous run:
- new comments (with author + text, fetched from the API),
- new likes on any episode,
- +100 views accumulated on any episode (tracked per-episode via views_mark),
- new subscribers, newly published episodes.
Events carry a category: cat=action (comment, links to its episode),
cat=win (subscriber / publish / views / like), cat=alert (e.g. low Flow).
Also maintains:
- history: smart-thinned growth snapshots {t, subs, views, eps{id:views}}
  (all points for 24h, hourly to 7d, daily after; hard cap),
- per-episode smart metrics: published_at (snippet), growth_24h (from
  history), vph (views per hour since publish), outlier (views vs the
  channel's per-episode mean).
X, TikTok, flow and studio sections of data.json are left untouched
(flow balance is updated manually by the team manager after production;
this script only reads it to raise a low-balance alert, at most daily).
Requires env YOUTUBE_API_KEY (YouTube Data API v3). Stdlib only."""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CHANNEL_ID = "UCX_NewOFsyfRNzKz4AgwkuQ"
API = "https://www.googleapis.com/youtube/v3"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
DATA = os.path.join(ROOT, "data.json")
MAX_EVENTS = 60
HISTORY_CAP = 2000
TZ = ZoneInfo("Asia/Riyadh")


def get(path, params):
    params = dict(params)
    params["key"] = os.environ["YOUTUBE_API_KEY"]
    url = f"{API}/{path}?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace("\n", " ").strip())


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def prune_history(hist, now):
    """Smart thinning: keep every point <24h old, one per hour to 7 days,
    one per day beyond that; never exceed HISTORY_CAP (drop oldest)."""
    hist = sorted(hist, key=lambda h: str(h.get("t", "")))
    out, seen_hour, seen_day = [], set(), set()
    for h in reversed(hist):  # newest first so thinning keeps the latest per bucket
        t = parse_ts(h.get("t"))
        if t is None:
            continue
        age = now - t
        if age <= timedelta(hours=24):
            out.append(h)
        elif age <= timedelta(days=7):
            key = t.strftime("%Y-%m-%dT%H")
            if key not in seen_hour:
                seen_hour.add(key); out.append(h)
        else:
            key = t.strftime("%Y-%m-%d")
            if key not in seen_day:
                seen_day.add(key); out.append(h)
    out.reverse()
    return out[-HISTORY_CAP:]


def compute_episode_metrics(episodes, hist, now):
    """Fill growth_24h / vph / outlier in place from history + published_at."""
    published = [e for e in episodes if e.get("views", 0) > 0]
    mean = (sum(e["views"] for e in published) / len(published)) if published else 0
    # reference snapshot: the newest history point at least 24h old,
    # otherwise the oldest point available (growth is then partial, >=0)
    ref = None
    for h in hist:
        t = parse_ts(h.get("t"))
        if t and (now - t) >= timedelta(hours=24):
            ref = h  # hist is chronological; keep the latest such point
    if ref is None and hist:
        ref = hist[0]
    ref_eps = (ref or {}).get("eps", {})
    for e in episodes:
        if mean:
            e["outlier"] = round(e.get("views", 0) / mean, 2) if e.get("views", 0) > 0 else None
        pub = parse_ts(e.get("published_at")) if e.get("published_at") else None
        if pub:
            hours = max((now - pub).total_seconds() / 3600.0, 0.05)
            e["vph"] = round(e.get("views", 0) / hours, 1)
        old = ref_eps.get(e.get("id"))
        e["growth_24h"] = (e.get("views", 0) - old) if old is not None else None
    return episodes


def newest_comments(video_id, count):
    """Return up to `count` newest top-level comments as event texts."""
    out = []
    try:
        res = get("commentThreads", {
            "part": "snippet", "videoId": video_id,
            "order": "time", "maxResults": min(max(count, 1), 5),
        })
        for it in res.get("items", []):
            sn = it["snippet"]["topLevelComment"]["snippet"]
            author = esc(sn.get("authorDisplayName", ""))
            if sn.get("authorChannelId", {}).get("value") == CHANNEL_ID:
                continue
            text = esc(sn.get("textDisplay", ""))[:120]
            out.append((author, text))
    except Exception as e:  # comments disabled or API hiccup: count-only event
        print(f"comment fetch failed for {video_id}: {e}", file=sys.stderr)
    return out


def refresh_comments(episodes):
    """Fetch the newest top-level comments across all episodes into one
    unified list (newest first, cap 60) for the app's comments view."""
    out = []
    for e in episodes:
        vid = e.get("id")
        if not vid:
            continue
        try:
            res = get("commentThreads", {
                "part": "snippet", "videoId": vid,
                "order": "time", "maxResults": 10,
            })
        except Exception as ex:  # comments disabled or API hiccup: skip episode
            print(f"comments list failed for {vid}: {ex}", file=sys.stderr)
            continue
        for it in res.get("items", []):
            sn = it["snippet"]["topLevelComment"]["snippet"]
            if sn.get("authorChannelId", {}).get("value") == CHANNEL_ID:
                continue
            out.append({
                "author": esc(sn.get("authorDisplayName", "")),
                "text": esc(sn.get("textDisplay", ""))[:300],
                "city": e.get("city", ""),
                "video_id": vid,
                "cid": it["snippet"]["topLevelComment"].get("id", ""),
                "t": sn.get("publishedAt", ""),
                "likes": int(sn.get("likeCount", 0)),
            })
    out.sort(key=lambda c: str(c.get("t", "")), reverse=True)
    return out[:60]


def ep_event(now, kind, cat, text, ep=None):
    ev = {"t": now, "kind": kind, "cat": cat, "text": text}
    if ep and ep.get("id"):
        ev["video_id"] = ep["id"]
        ev["url"] = f"https://www.youtube.com/watch?v={ep['id']}"
    return ev


def main():
    if not os.environ.get("YOUTUBE_API_KEY"):
        print("YOUTUBE_API_KEY is not set", file=sys.stderr)
        return 1
    with open(DATA, encoding="utf-8") as f:
        data = json.load(f)

    yt = data.setdefault("youtube", {})
    episodes = yt.get("episodes", [])
    old_eps = {e["id"]: dict(e) for e in episodes if e.get("id")}
    old_subs = yt.get("subscribers")
    baseline = not data.get("events_baseline")

    ch = get("channels", {"part": "statistics,contentDetails", "id": CHANNEL_ID})
    items = ch.get("items", [])
    if not items:
        print("Channel not found", file=sys.stderr)
        return 1
    stats = items[0]["statistics"]
    yt["subscribers"] = int(stats.get("subscriberCount", yt.get("subscribers", 0)))

    # Total views: the channel-level viewCount lags Studio badly, so sum the
    # view counts of every public video in the uploads playlist instead.
    uploads = items[0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    if uploads:
        all_ids = []
        token = None
        while True:
            params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
            if token:
                params["pageToken"] = token
            pl = get("playlistItems", params)
            for it in pl.get("items", []):
                vid = it.get("contentDetails", {}).get("videoId")
                if vid:
                    all_ids.append(vid)
            token = pl.get("nextPageToken")
            if not token:
                break
        total = 0
        for i in range(0, len(all_ids), 50):
            chunk = all_ids[i:i + 50]
            vids = get("videos", {"part": "statistics", "id": ",".join(chunk), "maxResults": 50})
            for v in vids.get("items", []):
                total += int(v.get("statistics", {}).get("viewCount", 0))
        yt["total_views"] = total
    else:
        yt["total_views"] = int(stats.get("viewCount", yt.get("total_views", 0)))

    ids = [e["id"] for e in episodes if e.get("id")]
    if ids:
        vids = get("videos", {"part": "statistics,snippet", "id": ",".join(ids), "maxResults": 50})
        by_id = {v["id"]: v for v in vids.get("items", [])}
        for e in episodes:
            v = by_id.get(e["id"])
            if v:
                s = v.get("statistics", {})
                e["views"] = int(s.get("viewCount", e["views"]))
                e["likes"] = int(s.get("likeCount", e["likes"]))
                e["comments"] = int(s.get("commentCount", e["comments"]))
                pub = v.get("snippet", {}).get("publishedAt")
                if pub:
                    e["published_at"] = pub
    yt["total_likes"] = sum(e.get("likes", 0) for e in episodes)
    yt["total_comments"] = sum(e.get("comments", 0) for e in episodes)

    now_dt = datetime.now(TZ)
    now = now_dt.isoformat(timespec="seconds")
    new_events = []

    if baseline:
        # First run of the events engine: set checkpoints silently.
        for e in episodes:
            e["views_mark"] = e.get("views", 0)
        data["events_baseline"] = True
        data.setdefault("events", [])
    else:
        if old_subs is not None and yt["subscribers"] > old_subs:
            d = yt["subscribers"] - old_subs
            txt = ("🎉 مشترك جديد! صار عدد المشتركين <b>%d</b>" % yt["subscribers"]) if d == 1 \
                else ("🎉 +%d مشتركين جدد! صار العدد <b>%d</b>" % (d, yt["subscribers"]))
            new_events.append({"t": now, "kind": "subs", "cat": "win", "text": txt})
        for e in episodes:
            old = old_eps.get(e["id"])
            if old is None:
                continue
            city = esc(e.get("city", ""))
            # newly published (was scheduled/unlisted at 0, now has views)
            if old.get("views", 0) == 0 and e.get("views", 0) > 0:
                new_events.append(ep_event(now, "publish", "win",
                    "🚀 نُشرت حلقة <b>%s</b> وبدأت تجمع المشاهدات." % city, e))
                e["views_mark"] = e["views"]
            # +100 views accumulated since last notified checkpoint
            mark = e.get("views_mark", old.get("views", 0))
            gained = e.get("views", 0) - mark
            if gained >= 100:
                new_events.append(ep_event(now, "views", "win",
                    "📈 حلقة <b>%s</b> زادت <b>%d مشاهدة</b> — وصلت %d."
                    % (city, gained, e["views"]), e))
                e["views_mark"] = e["views"]
            elif "views_mark" not in e:
                e["views_mark"] = mark
            # new likes
            dl = e.get("likes", 0) - old.get("likes", 0)
            if dl == 1:
                new_events.append(ep_event(now, "like", "win",
                    "❤️ إعجاب جديد على حلقة <b>%s</b>." % city, e))
            elif dl > 1:
                new_events.append(ep_event(now, "like", "win",
                    "❤️ +%d إعجاب جديد على حلقة <b>%s</b>." % (dl, city), e))
            # new comments (with text when fetchable)
            dc = e.get("comments", 0) - old.get("comments", 0)
            if dc > 0:
                found = newest_comments(e["id"], dc)
                if found:
                    for author, text in found[:dc]:
                        new_events.append(ep_event(now, "comment", "action",
                            "💬 تعليق جديد من <b>%s</b> على حلقة <b>%s</b>: «%s»"
                            % (author, city, text), e))
                else:
                    new_events.append(ep_event(now, "comment", "action",
                        "💬 %d تعليق جديد على حلقة <b>%s</b>." % (dc, city), e))

    # Flow low-balance alert (cat=alert), at most once per 24h.
    flow = data.get("flow") or {}
    if flow.get("per_episode"):
        remaining = int(flow.get("balance", 0)) // int(flow["per_episode"])
        last = parse_ts(data.get("flow_alert_at")) if data.get("flow_alert_at") else None
        if remaining <= 3 and (last is None or (now_dt - last) >= timedelta(hours=24)):
            new_events.append({"t": now, "kind": "flow", "cat": "alert",
                "text": "⚠️ رصيد Flow يكفي <b>%d حلقات</b> فقط — يلزم قرار شحن أو خط احتياطي." % remaining})
            data["flow_alert_at"] = now

    if new_events:
        data["events"] = (new_events + data.get("events", []))[:MAX_EVENTS]

    # History snapshot + smart episode metrics.
    hist = data.get("history") or []
    hist.append({"t": now, "subs": yt.get("subscribers", 0), "views": yt.get("total_views", 0),
                 "eps": {e["id"]: e.get("views", 0) for e in episodes if e.get("id")}})
    data["history"] = prune_history(hist, now_dt)
    compute_episode_metrics(episodes, data["history"], now_dt)

    data["comments"] = refresh_comments(episodes)

    data["updated_at"] = now
    data["source"] = "GitHub Actions — YouTube API"
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("data.json updated:", now, "| new events:", len(new_events),
          "| history points:", len(data["history"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
