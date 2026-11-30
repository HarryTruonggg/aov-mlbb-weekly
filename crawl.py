"""Weekly crawler for the AOV vs MLBB social report. Free: no AI, no paid API.

Writes public data only (tabs raw_posts and raw_comments) to the report Google Sheet,
plus one line per source to crawl_log. AI labelling happens later, in a separate step.

Sources
  YouTube : YouTube Data API v3 (free key)  -> posts, numbers, top comments
  TikTok  : yt-dlp (best effort; TikTok sometimes blocks cloud servers) -> posts, numbers
  Facebook: not crawled here (needs a signed-in browser). Logged as "skipped".

Env: GOOGLE_SERVICE_ACCOUNT_JSON (secret), YT_API_KEY (secret), SHEET_ID, optional WEEK=YYYY-MM-DD (a Monday).
"""
import json, os, sys, datetime as dt, traceback
import requests

VN = dt.timezone(dt.timedelta(hours=7))
CHANNELS = {
    "AOV":  {"youtube": "@GarenaLienQuanMobileVN", "tiktok": "lienquanmobile_garena"},
    "MLBB": {"youtube": "@MobileLegendsBangBangVN", "tiktok": "mobilelegendsvn_funtap"},
}
RAW_COLS = ["week", "brand", "platform", "post_id", "url", "published_date", "format", "format_group", "is_video", "caption",
            "views", "reactions_likes", "comments", "shares", "saves", "engagement", "collected_at", "collector"]
COMMENT_COLS = ["week", "platform", "post_id", "comment_id", "published_at", "likes", "text", "collected_at", "collector"]
LOG_COLS = ["run_at", "week", "brand", "platform", "rows_added", "status", "message"]
COMMENTS_TOP_POSTS = 5      # per brand: posts with the most comments get their comments read
COMMENTS_PER_POST = 60


def report_week(today=None, override=None):
    """Monday (VN time) of the week that just ended, or the override."""
    if override:
        d = dt.date.fromisoformat(override)
        if d.weekday() != 0:
            raise SystemExit(f"WEEK must be a Monday, got {override}")
        return d
    today = today or dt.datetime.now(VN).date()
    return today - dt.timedelta(days=today.weekday() + 7)


def week_bounds(monday):
    start = dt.datetime.combine(monday, dt.time(0, 0), VN)
    return start, start + dt.timedelta(days=7)


def num(v):
    return "" if v is None or v == "" else int(v)


def engagement(row):
    return sum(int(row[k]) for k in ("reactions_likes", "comments", "shares", "saves") if row.get(k) not in (None, ""))


def make_row(**kw):
    row = {c: "" for c in RAW_COLS}
    row.update(kw)
    for k in ("views", "reactions_likes", "comments", "shares", "saves"):
        row[k] = num(row[k])
    row["engagement"] = engagement(row)
    fmt = row["format"]
    row["format_group"] = "Photo" if fmt in ("Photo", "Carousel") else ("Video" if fmt in ("Video", "Live") else "Reels/Shorts")
    row["is_video"] = "FALSE" if row["format_group"] == "Photo" else "TRUE"
    return row


# ---------------- YouTube (Data API v3) ----------------
YT = "https://www.googleapis.com/youtube/v3/"


def yt_get(path, key, **params):
    r = requests.get(YT + path, params={**params, "key": key}, timeout=30)
    r.raise_for_status()
    return r.json()


def yt_is_short(video_id):
    """youtube.com/shorts/<id> answers 200 for a Short and redirects for a normal video."""
    try:
        r = requests.head(f"https://www.youtube.com/shorts/{video_id}", allow_redirects=False, timeout=15,
                          headers={"User-Agent": "Mozilla/5.0"})
        return r.status_code == 200
    except requests.RequestException:
        return None


def crawl_youtube(brand, handle, key, start, end, now_iso):
    ch = yt_get("channels", key, part="contentDetails", forHandle=handle)
    if not ch.get("items"):
        raise RuntimeError(f"channel {handle} not found")
    uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token = [], None
    while True:
        page = yt_get("playlistItems", key, part="contentDetails", playlistId=uploads, maxResults=50, **({"pageToken": token} if token else {}))
        stop = False
        for it in page["items"]:
            t = dt.datetime.fromisoformat(it["contentDetails"]["videoPublishedAt"].replace("Z", "+00:00"))
            if t >= end:
                continue
            if t < start:
                stop = True
                continue
            ids.append(it["contentDetails"]["videoId"])
        token = page.get("nextPageToken")
        if stop or not token:
            break
    rows = []
    for i in range(0, len(ids), 50):
        vids = yt_get("videos", key, part="snippet,statistics,liveStreamingDetails", id=",".join(ids[i:i + 50]))
        for v in vids["items"]:
            s, st = v["snippet"], v.get("statistics", {})
            t = dt.datetime.fromisoformat(s["publishedAt"].replace("Z", "+00:00")).astimezone(VN)
            short = yt_is_short(v["id"])
            fmt = "Live" if v.get("liveStreamingDetails") else ("Short" if short else "Video")
            rows.append(make_row(brand=brand, platform="YouTube", post_id=v["id"],
                                 url=(f"https://www.youtube.com/shorts/{v['id']}" if short else f"https://www.youtube.com/watch?v={v['id']}"),
                                 published_date=t.date().isoformat(), format=fmt, caption=s.get("title", ""),
                                 views=st.get("viewCount"), reactions_likes=st.get("likeCount"), comments=st.get("commentCount"),
                                 collected_at=now_iso, collector="gh-actions-youtube-api"))
    return rows


def crawl_youtube_comments(rows, key, week, now_iso):
    out = []
    top = sorted([r for r in rows if r["comments"] not in ("", 0)], key=lambda r: -int(r["comments"]))[:COMMENTS_TOP_POSTS]
    for r in top:
        try:
            data = yt_get("commentThreads", key, part="snippet", videoId=r["post_id"], maxResults=min(100, COMMENTS_PER_POST),
                          order="relevance", textFormat="plainText")
        except requests.HTTPError:
            continue  # comments turned off
        for it in data.get("items", []):
            c = it["snippet"]["topLevelComment"]
            sn = c["snippet"]
            out.append({"week": week, "platform": "YouTube", "post_id": r["post_id"], "comment_id": c["id"],
                        "published_at": sn.get("publishedAt", ""), "likes": int(sn.get("likeCount", 0)),
                        "text": sn.get("textDisplay", "")[:2000], "collected_at": now_iso, "collector": "gh-actions-youtube-api"})
    return out


# ---------------- TikTok (yt-dlp, best effort) ----------------
def crawl_tiktok(brand, handle, start, end, now_iso):
    import yt_dlp
    opts = {"quiet": True, "skip_download": True, "playlistend": 60, "ignoreerrors": True, "extract_flat": False}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.tiktok.com/@{handle}", download=False)
    entries = [e for e in (info or {}).get("entries") or [] if e]
    if not entries:
        raise RuntimeError("TikTok returned no videos (likely blocked from this server)")
    rows = []
    for e in entries:
        ts = e.get("timestamp")
        if not ts:
            continue
        t = dt.datetime.fromtimestamp(ts, VN)
        if not (start <= t < end):
            continue
        is_photo = bool(e.get("formats") is None and e.get("thumbnails") and not e.get("duration"))
        rows.append(make_row(brand=brand, platform="TikTok", post_id=str(e["id"]),
                             url=e.get("webpage_url") or f"https://www.tiktok.com/@{handle}/video/{e['id']}",
                             published_date=t.date().isoformat(), format="Carousel" if is_photo else "TikTok video",
                             caption=(e.get("description") or e.get("title") or "")[:1000],
                             views=e.get("view_count"), reactions_likes=e.get("like_count"), comments=e.get("comment_count"),
                             shares=e.get("repost_count"), saves=e.get("save_count"),
                             collected_at=now_iso, collector="gh-actions-ytdlp"))
    return rows


# ---------------- Google Sheet ----------------
def open_sheet():
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]),
                                                  scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return gspread.authorize(creds).open_by_key(os.environ["SHEET_ID"])


def tab(book, name, cols):
    import gspread
    try:
        ws = book.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(name, rows=2000, cols=len(cols))
        ws.append_row(cols, value_input_option="RAW")
    head = ws.row_values(1)
    if head[:len(cols)] != cols:
        raise RuntimeError(f"Tab {name} has unexpected columns: {head}")
    return ws


def main():
    week_monday = report_week(override=os.environ.get("WEEK") or None)
    week = week_monday.isoformat()
    start, end = week_bounds(week_monday)
    now_iso = dt.datetime.now(VN).replace(microsecond=0).isoformat()
    key = os.environ.get("YT_API_KEY", "")
    book = open_sheet()
    ws_posts, ws_comments, ws_log = tab(book, "raw_posts", RAW_COLS), tab(book, "raw_comments", COMMENT_COLS), tab(book, "crawl_log", LOG_COLS)
    existing = {(r[2], r[3]) for r in ws_posts.get_all_values()[1:] if len(r) > 3}
    log, new_rows, new_comments = [], [], []

    for brand, ch in CHANNELS.items():
        for platform, fn in (("YouTube", lambda: crawl_youtube(brand, ch["youtube"], key, start, end, now_iso)),
                             ("TikTok", lambda: crawl_tiktok(brand, ch["tiktok"], start, end, now_iso))):
            try:
                if platform == "YouTube" and not key:
                    raise RuntimeError("YT_API_KEY is not set")
                rows = [r for r in fn() if (platform, r["post_id"]) not in existing]
                for r in rows:
                    r["week"] = week
                new_rows += rows
                if platform == "YouTube" and rows:
                    new_comments += crawl_youtube_comments(rows, key, week, now_iso)
                log.append([now_iso, week, brand, platform, len(rows), "ok", ""])
            except Exception as e:  # keep going: one source failing must not stop the others
                traceback.print_exc()
                log.append([now_iso, week, brand, platform, 0, "failed", str(e)[:300]])
        log.append([now_iso, week, brand, "Facebook", 0, "skipped", "Facebook needs a signed-in browser; filled by the AI step or by hand."])

    if new_rows:
        ws_posts.append_rows([[r[c] for c in RAW_COLS] for r in new_rows], value_input_option="RAW")
    if new_comments:
        ws_comments.append_rows([[c[k] for k in COMMENT_COLS] for c in new_comments], value_input_option="RAW")
    ws_log.append_rows(log, value_input_option="RAW")

    summary = "\n".join(f"| {l[2]} | {l[3]} | {l[4]} | {l[5]} | {l[6]} |" for l in log)
    print(f"Week {week}: {len(new_rows)} posts, {len(new_comments)} comments\n{summary}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### Week {week}\n{len(new_rows)} posts, {len(new_comments)} comments added\n\n| Brand | Platform | Rows | Status | Note |\n|---|---|---|---|---|\n{summary}\n")
    if all(l[5] != "ok" for l in log):
        sys.exit("Every source failed")


if __name__ == "__main__":
    main()
