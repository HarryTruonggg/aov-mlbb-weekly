"""Weekly crawler for the AOV vs MLBB social report. Free: no AI, no paid API.

Writes public data only (tabs raw_posts and raw_comments) to the report Google Sheet,
plus one line per source to crawl_log. AI labelling happens later, in a separate step.

Sources
  YouTube : YouTube Data API v3 (free key)  -> posts, numbers, top comments
  TikTok  : yt-dlp (best effort; TikTok sometimes blocks cloud servers) -> posts, numbers
  Facebook: Apify (free plan credit): apify/facebook-posts-scraper for posts + numbers (incl. video views),
            dami_studio/facebook-comments-scraper for top comments. If Apify fails or credit runs out,
            the source is logged as "failed" and the AI step falls back to the signed-in browser.

Env: GOOGLE_SERVICE_ACCOUNT_JSON, YT_API_KEY, APIFY_TOKEN (secrets), SHEET_ID, optional WEEK=YYYY-MM-DD (a Monday).
"""
import json, os, re, sys, statistics, datetime as dt, traceback
import requests

VN = dt.timezone(dt.timedelta(hours=7))
CHANNELS = {
    "AOV":  {"youtube": "@GarenaLienQuanMobileVN", "tiktok": "lienquanmobile_garena", "facebook": "https://www.facebook.com/LienquanMobile"},
    "MLBB": {"youtube": "@MobileLegendsBangBangVN", "tiktok": "mobilelegendsvn_funtap", "facebook": "https://www.facebook.com/MobileLegendsGameVN"},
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


# ---------------- Facebook (Apify, free plan credit) ----------------
APIFY = "https://api.apify.com/v2/"
FB_POSTS_ACTOR = "apify~facebook-posts-scraper"            # $0.005/post on the free plan, no date-filter add-on used
FB_COMMENTS_ACTOR = "dami_studio~facebook-comments-scraper"  # $0.00025/comment
FB_POSTS_LIMIT = 70          # newest posts read per page; a week is usually 35-50
FB_COMMENT_POSTS = 5         # per brand: posts with the most comments
FB_COMMENTS_PER_POST = 50
FB_LOW_SHARE = 0.8           # fewer posts than 80% of the usual week -> log "partial" so the AI step spot-checks
OTHER_LOW_SHARE = 0.5        # TikTok / YouTube post counts swing more: warn below 50% of the usual week, or when nothing is read
FB_USUAL_WEEKS = 4           # usual week = median of the last 4 weeks already in raw_posts


def apify_run(actor, run_input, token, max_wait=900):
    """Start an Apify actor, wait for it, return its dataset items. Raises on failure (incl. no credit)."""
    import time
    r = requests.post(f"{APIFY}acts/{actor}/runs", params={"token": token, "waitForFinish": 60}, json=run_input, timeout=90)
    if r.status_code in (402, 403):
        raise RuntimeError(f"Apify refused the run ({r.status_code}): {r.text[:200]}")
    r.raise_for_status()
    run = r.json()["data"]
    waited = 0
    while run["status"] in ("READY", "RUNNING") and waited < max_wait:
        time.sleep(15); waited += 15
        run = requests.get(f"{APIFY}actor-runs/{run['id']}", params={"token": token}, timeout=30).json()["data"]
    if run["status"] != "SUCCEEDED":
        raise RuntimeError(f"Apify run {run['id']} ended {run['status']}: {run.get('statusMessage', '')[:200]}")
    items = requests.get(f"{APIFY}datasets/{run['defaultDatasetId']}/items", params={"token": token, "clean": "true", "format": "json"}, timeout=60)
    items.raise_for_status()
    return items.json()


def fb_format(it):
    url = it.get("url") or ""
    if "/reel/" in url:
        return "Reel"
    if it.get("liveViewerCount"):
        return "Live"
    if it.get("isVideo") or any((m or {}).get("__typename") == "Video" for m in it.get("media") or []):
        return "Video"
    return "Photo"


def fb_rows(items, brand, start, end, now_iso):
    rows, oldest = [], None
    for it in items:
        ts = it.get("timestamp")
        if not ts or not it.get("postId"):
            continue
        t = dt.datetime.fromtimestamp(ts, VN)
        oldest = t if oldest is None or t < oldest else oldest
        if not (start <= t < end):
            continue
        rows.append(make_row(brand=brand, platform="Facebook", post_id=str(it["postId"]), url=it.get("url") or "",
                             published_date=t.date().isoformat(), format=fb_format(it), caption=(it.get("text") or "")[:1000],
                             views=it.get("viewsCount"), reactions_likes=it.get("likes"), comments=it.get("comments"),
                             shares=it.get("shares"), collected_at=now_iso, collector="gh-actions-apify"))
    complete = oldest is not None and oldest < start
    return rows, complete


def crawl_facebook(brand, page_url, token, start, end, now_iso):
    items = apify_run(FB_POSTS_ACTOR, {"startUrls": [{"url": page_url}], "resultsLimit": FB_POSTS_LIMIT}, token)
    if not items:
        raise RuntimeError("Apify returned no Facebook posts")
    rows, complete = fb_rows(items, brand, start, end, now_iso)
    return rows, complete


def usual_count(all_rows, brand, week, platform="Facebook"):
    """Median number of posts per week on one platform for this brand over the last weeks already in raw_posts."""
    counts = {}
    for r in all_rows:
        if len(r) > 2 and r[1] == brand and r[2] == platform:
            w = r[0].lstrip("'")
            if w and w < week:
                counts[w] = counts.get(w, 0) + 1
    last = [counts[w] for w in sorted(counts)[-FB_USUAL_WEEKS:]]
    return statistics.median(last) if last else None


def fb_coverage_note(rows, brand, week, start, all_rows):
    """Apify's posts scraper can silently skip posts (seen with posts carrying Meta's "AI content" label).
    Compare the week's post count with the usual week and list days with no post read.
    Returns "" when the count looks normal, else a note for crawl_log."""
    usual = usual_count(all_rows, brand, week)
    if not usual or len(rows) >= FB_LOW_SHARE * usual:
        return ""
    days = {r["published_date"] for r in rows}
    empty = [(start + dt.timedelta(days=i)).date().isoformat() for i in range(7)]
    empty = [d for d in empty if d not in days]
    note = f"{len(rows)} posts read vs usual {usual:g}; spot-check the page for missing posts (e.g. Meta 'AI content' label)"
    return note + (f"; no posts read on {', '.join(empty)}" if empty else "")


def low_count_note(n_read, brand, week, platform, all_rows):
    """TikTok / YouTube: "" when the count looks normal, else a note. A low count is a data-quality question first, not a drop in activity."""
    usual = usual_count(all_rows, brand, week, platform)
    if not usual or (n_read and n_read >= OTHER_LOW_SHARE * usual):
        return ""
    return f"{n_read} posts read vs usual {usual:g}; check the channel for missing posts"


def crawl_facebook_comments(rows, token, week, now_iso):
    top = sorted([r for r in rows if r["comments"] not in ("", 0) and r["url"]], key=lambda r: -int(r["comments"]))[:FB_COMMENT_POSTS]
    if not top:
        return []
    by_url = {r["url"]: r for r in top}
    items = apify_run(FB_COMMENTS_ACTOR, {"startUrls": [{"url": u} for u in by_url], "resultsLimit": FB_COMMENTS_PER_POST,
                                          "viewOption": "RANKED_UNFILTERED"}, token)
    out = []
    for c in items:
        if c.get("ok") is False or c.get("recordType") == "diagnostic":
            continue
        src = by_url.get(c.get("inputUrl")) or next((r for r in top if str(r["post_id"]) == str(c.get("postId"))), None)
        if not src:
            continue
        out.append({"week": week, "platform": "Facebook", "post_id": src["post_id"], "comment_id": str(c.get("commentId") or c.get("id") or ""),
                    "published_at": c.get("date") or "", "likes": int(c.get("likesCount") or 0), "text": (c.get("text") or "")[:2000],
                    "collected_at": now_iso, "collector": "gh-actions-apify"})
    return out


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


def url_key(url):
    return re.sub(r"^https?://(www\.|m\.)?", "", (url or "").lower()).split("?")[0].rstrip("/")


def sig(platform, published_date, caption):
    """Same post seen by two tools with different ids: platform + date + first words of the caption."""
    words = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (caption or "").lower())).strip()[:60]
    return f"{platform}|{published_date}|{words}"


def main():
    week_monday = report_week(override=os.environ.get("WEEK") or None)
    week = week_monday.isoformat()
    start, end = week_bounds(week_monday)
    now_iso = dt.datetime.now(VN).replace(microsecond=0).isoformat()
    key = os.environ.get("YT_API_KEY", "")
    apify = os.environ.get("APIFY_TOKEN", "")
    book = open_sheet()
    ws_posts, ws_comments, ws_log = tab(book, "raw_posts", RAW_COLS), tab(book, "raw_comments", COMMENT_COLS), tab(book, "crawl_log", LOG_COLS)
    all_posts = ws_posts.get_all_values()[1:]
    existing = {(r[2], r[3]) for r in all_posts if len(r) > 3}
    seen_urls = {url_key(r[4]) for r in all_posts if len(r) > 4 and r[4]}
    seen_sigs = {sig(r[2], r[5], r[9]) for r in all_posts if len(r) > 9 and r[9]}
    is_new = lambda r: ((r["platform"], r["post_id"]) not in existing and url_key(r["url"]) not in seen_urls
                        and (not r.get("caption") or sig(r["platform"], r["published_date"], r["caption"]) not in seen_sigs))
    # brand + platform pairs already imported from the user's crawler export for this week: skip them (saves Apify credit)
    covered = {(r[2], r[3]) for r in ws_log.get_all_values()[1:]
               if len(r) > 6 and r[1] == week and r[5] == "ok" and r[6].startswith("export ")}
    log, new_rows, new_comments = [], [], []

    for brand, ch in CHANNELS.items():
        for platform in ("YouTube", "TikTok", "Facebook"):
            if (brand, platform) in covered:
                log.append([now_iso, week, brand, platform, 0, "ok", "covered by export, crawler skipped"])
        for platform, fn in (("YouTube", lambda: crawl_youtube(brand, ch["youtube"], key, start, end, now_iso)),
                             ("TikTok", lambda: crawl_tiktok(brand, ch["tiktok"], start, end, now_iso))):
            if (brand, platform) in covered:
                continue
            try:
                if platform == "YouTube" and not key:
                    raise RuntimeError("YT_API_KEY is not set")
                found = fn()
                rows = [r for r in found if is_new(r)]
                for r in rows:
                    r["week"] = week
                new_rows += rows
                if platform == "YouTube" and rows:
                    new_comments += crawl_youtube_comments(rows, key, week, now_iso)
                low = low_count_note(len(found), brand, week, platform, all_posts)
                log.append([now_iso, week, brand, platform, len(rows), "partial" if low else "ok", low])
            except Exception as e:  # keep going: one source failing must not stop the others
                traceback.print_exc()
                log.append([now_iso, week, brand, platform, 0, "failed", str(e)[:300]])
        if (brand, "Facebook") in covered:
            continue
        try:
            if not apify:
                raise RuntimeError("APIFY_TOKEN is not set")
            fb, complete = crawl_facebook(brand, ch["facebook"], apify, start, end, now_iso)
            fb_new = [r for r in fb if is_new(r)]
            for r in fb_new:
                r["week"] = week
            new_rows += fb_new
            note = "" if complete else f"read the newest {FB_POSTS_LIMIT} posts only; older posts of the week may be missing"
            low = fb_coverage_note(fb, brand, week, start, all_posts)
            if low:
                complete = False
                note = (note + "; " if note else "") + low
            try:
                new_comments += crawl_facebook_comments(fb, apify, week, now_iso) if fb_new else []
            except Exception as e:
                note = (note + "; " if note else "") + f"comments failed: {str(e)[:150]}"
            log.append([now_iso, week, brand, "Facebook", len(fb_new), "ok" if complete else "partial", note])
        except Exception as e:
            traceback.print_exc()
            log.append([now_iso, week, brand, "Facebook", 0, "failed", f"{str(e)[:250]} -> fill via the signed-in browser"])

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
