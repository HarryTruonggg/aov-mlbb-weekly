"""Weekly follower snapshot for the AOV vs MLBB report. Free: no AI.

Writes one row per brand and platform into the raw_followers tab and one status
line per brand/platform into crawl_log. Public data only.

Runs after crawl.py in the "Weekly crawl" workflow (same secrets):
    GOOGLE_SERVICE_ACCOUNT_JSON  service-account JSON (string)
    YT_API_KEY                   YouTube Data API key
    APIFY_TOKEN                  optional, Facebook fallback
    SHEET_ID                     Google Sheet id
    WEEK                         optional Monday (YYYY-MM-DD); default = last week

MLBB Facebook is a global page (its count covers every region), so it is NOT read
here: a person types the VN count in the input_followers tab.
"""
import json, os, re, sys, datetime as dt, traceback
import requests

ACCOUNTS = [
    # brand, platform, handle / page
    ("AOV", "Facebook", "LienquanMobile"),
    ("AOV", "TikTok", "lienquanmobile_garena"),
    ("AOV", "YouTube", "@GarenaLienQuanMobileVN"),
    ("MLBB", "TikTok", "mobilelegendsvn_funtap"),
    ("MLBB", "YouTube", "@MobileLegendsBangBangVN"),
]
FOLLOWER_COLS = ["week", "brand", "platform", "account", "followers", "collected_at", "collector"]
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}
VN = dt.timezone(dt.timedelta(hours=7))


def report_week(override=None):
    """Monday (VN time) of the week that just ended, or the override."""
    if override:
        d = dt.date.fromisoformat(override)
        if d.weekday() != 0:
            raise SystemExit(f"WEEK must be a Monday, got {override}")
        return d
    today = dt.datetime.now(VN).date()
    return today - dt.timedelta(days=today.weekday() + 7)


def youtube(handle):
    r = requests.get("https://www.googleapis.com/youtube/v3/channels",
                     params={"part": "statistics", "forHandle": handle, "key": os.environ["YT_API_KEY"]}, timeout=30)
    r.raise_for_status()
    items = r.json().get("items") or []
    return (int(items[0]["statistics"]["subscriberCount"]) if items else None), "gh-actions-youtube-api"


def tiktok(handle):
    # 1) yt-dlp metadata (already used by crawl.py)
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True, "playlistend": 1, "extract_flat": True}) as ydl:
            info = ydl.extract_info(f"https://www.tiktok.com/@{handle}", download=False)
        for k in ("channel_follower_count", "follower_count"):
            if info.get(k):
                return int(info[k]), "gh-actions-ytdlp"
    except Exception:
        pass
    # 2) profile page JSON
    html = requests.get(f"https://www.tiktok.com/@{handle}", headers=UA, timeout=30).text
    m = re.search(r'"followerCount":(\d+)', html)
    if m:
        return int(m.group(1)), "gh-actions-tiktok-page"
    # 3) Social Blade daily table
    html = requests.get(f"https://socialblade.com/tiktok/user/{handle}", headers=UA, timeout=30).text
    rows = re.findall(r"(\d{4}-\d{2}-\d{2})</div>.*?([\d,]{4,})", html, re.S)
    return (int(rows[-1][1].replace(",", "")), "socialblade") if rows else (None, "")


def facebook(page):
    html = requests.get(f"https://www.facebook.com/{page}", headers=UA, timeout=30).text
    m = re.search(r'"text":"([\d.,]+)\s*([KM]?)\s*followers"', html) or re.search(r'([\d.,]+)\s*([KM]?)\s*followers', html)
    if m:
        n = float(m.group(1).replace(",", ""))
        return int(n * {"K": 1e3, "M": 1e6}.get(m.group(2), 1)), "gh-actions-fb-page"
    token = os.environ.get("APIFY_TOKEN")
    if token:  # Apify pages scraper (uses free credit)
        r = requests.post("https://api.apify.com/v2/acts/apify~facebook-pages-scraper/run-sync-get-dataset-items",
                          params={"token": token}, json={"startUrls": [{"url": f"https://www.facebook.com/{page}"}]}, timeout=300)
        if r.ok and r.json():
            it = r.json()[0]
            n = it.get("followers") or it.get("followersCount") or it.get("likes")
            if n:
                return int(n), "gh-actions-apify"
    return None, ""


def open_sheet():
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]),
                                                  scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return gspread.authorize(creds).open_by_key(os.environ["SHEET_ID"])


def main():
    week = report_week(os.environ.get("WEEK") or None).isoformat()
    now = dt.datetime.now(VN).replace(microsecond=0).isoformat()
    book = open_sheet()
    ws = book.worksheet("raw_followers")
    head = ws.row_values(1)
    if head[:len(FOLLOWER_COLS)] != FOLLOWER_COLS:
        raise SystemExit(f"Tab raw_followers has unexpected columns: {head}")
    have = {(r[0].lstrip("'"), r[1], r[2]) for r in ws.get_all_values()[1:] if len(r) > 2}
    fetch = {"YouTube": youtube, "TikTok": tiktok, "Facebook": facebook}
    rows, logs = [], []
    for brand, platform, handle in ACCOUNTS:
        if (week, brand, platform) in have:
            logs.append([now, week, brand, f"{platform} followers", 0, "ok", "already in raw_followers"])
            continue
        try:
            if platform == "YouTube" and not os.environ.get("YT_API_KEY"):
                raise RuntimeError("YT_API_KEY is not set")
            n, collector = fetch[platform](handle)
            status, msg = ("ok", "") if n else ("failed", "count not found -> fill via the signed-in browser")
        except Exception as e:  # keep going on one failure
            traceback.print_exc()
            n, collector, status, msg = None, "", "failed", str(e)[:200]
        account = f"facebook.com/{handle}" if platform == "Facebook" else ("@" + handle.lstrip("@"))
        if n:
            rows.append([week, brand, platform, account, n, now, collector])
        logs.append([now, week, brand, f"{platform} followers", 1 if n else 0, status, msg])
    if rows:
        ws.append_rows(rows, value_input_option="RAW")
    book.worksheet("crawl_log").append_rows(logs, value_input_option="RAW")
    print(json.dumps({"week": week, "rows": rows, "log": logs}, ensure_ascii=False, indent=1))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### Followers, week {week}\n| Brand | Platform | Status | Note |\n|---|---|---|---|\n"
                    + "".join(f"| {l[2]} | {l[3]} | {l[5]} | {l[6]} |\n" for l in logs))


if __name__ == "__main__":
    main()
