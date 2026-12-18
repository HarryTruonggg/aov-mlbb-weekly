"""Import the weekly crawler exports (xlsx: Summary / Posts / Comments) from a Google Drive folder into the report sheet.

Runs on GitHub Actions before the free crawler. No AI, no paid API.
  1. List .xlsx files (or Google Sheets) in the Drive inbox folder.
  2. Parse each one (parse_exports.py) and keep posts of completed weeks only (Mon 00:00 - Sun 23:59 Vietnam time).
  3. Append new posts to raw_posts and new comments to raw_comments (skip ones already there, by URL / post id / comment id).
  4. Write one crawl_log line per file (collector "export"), then move the file to the "imported" subfolder.
A file that fails stays in the inbox and is logged as failed.

Env: GOOGLE_SERVICE_ACCOUNT_JSON (secret), SHEET_ID, DRIVE_INBOX_ID, DRIVE_DONE_ID, optional INCLUDE_CURRENT_WEEK=1.
"""
import io, json, os, re, sys, tempfile, datetime as dt, traceback
import requests
from parse_exports import parse, key_of

VN = dt.timezone(dt.timedelta(hours=7))
RAW_COLS = ["week", "brand", "platform", "post_id", "url", "published_date", "format", "format_group", "is_video", "caption",
            "views", "reactions_likes", "comments", "shares", "saves", "engagement", "collected_at", "collector"]
COMMENT_COLS = ["week", "platform", "post_id", "comment_id", "published_at", "likes", "text", "collected_at", "collector"]
LOG_COLS = ["run_at", "week", "brand", "platform", "rows_added", "status", "message"]
DRIVE = "https://www.googleapis.com/drive/v3/files"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def sig(platform, published_date, caption):
    """Same post seen by two tools with different ids: platform + date + first words of the caption."""
    words = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (caption or "").lower())).strip()[:60]
    return f"{platform}|{published_date}|{words}"


def creds():
    from google.oauth2.service_account import Credentials
    return Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])


def drive_session(c):
    from google.auth.transport.requests import AuthorizedSession
    return AuthorizedSession(c)


def list_inbox(s, folder):
    q = f"'{folder}' in parents and trashed=false and (mimeType='{XLSX}' or mimeType='application/vnd.google-apps.spreadsheet')"
    r = s.get(DRIVE, params={"q": q, "fields": "files(id,name,mimeType)", "pageSize": 100,
                             "supportsAllDrives": "true", "includeItemsFromAllDrives": "true", "orderBy": "name"})
    r.raise_for_status()
    return r.json().get("files", [])


def download(s, f):
    if f["mimeType"] == XLSX:
        r = s.get(f"{DRIVE}/{f['id']}", params={"alt": "media", "supportsAllDrives": "true"})
    else:
        r = s.get(f"{DRIVE}/{f['id']}/export", params={"mimeType": XLSX})
    r.raise_for_status()
    tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    tmp.write(r.content); tmp.close()
    return tmp.name


def move(s, f, src, dst):
    r = s.patch(f"{DRIVE}/{f['id']}", params={"addParents": dst, "removeParents": src, "supportsAllDrives": "true"})
    r.raise_for_status()


def yt_is_short(video_id):
    try:
        r = requests.head(f"https://www.youtube.com/shorts/{video_id}", allow_redirects=False, timeout=15,
                          headers={"User-Agent": "Mozilla/5.0"})
        return r.status_code == 200
    except requests.RequestException:
        return False


def main():
    c = creds()
    s = drive_session(c)
    import gspread
    book = gspread.authorize(c).open_by_key(os.environ["SHEET_ID"])
    ws_posts, ws_comments, ws_log = book.worksheet("raw_posts"), book.worksheet("raw_comments"), book.worksheet("crawl_log")
    for ws, cols in ((ws_posts, RAW_COLS), (ws_comments, COMMENT_COLS), (ws_log, LOG_COLS)):
        if ws.row_values(1)[:len(cols)] != cols:
            sys.exit(f"Tab {ws.title} has unexpected columns")

    existing = ws_posts.get_all_values()[1:]
    by_url = {key_of(r[4]): (r[3], r[0]) for r in existing if len(r) > 4 and r[4]}
    by_id = {(r[2], r[3]) for r in existing if len(r) > 3}
    by_sig = {sig(r[2], r[5], r[9]): r[3] for r in existing if len(r) > 9 and r[9]}
    seen_comments = {r[3] for r in ws_comments.get_all_values()[1:] if len(r) > 3}

    now = dt.datetime.now(VN)
    this_monday = (now.date() - dt.timedelta(days=now.weekday())).isoformat()
    include_current = os.environ.get("INCLUDE_CURRENT_WEEK") == "1"
    now_iso = now.replace(microsecond=0).isoformat()
    inbox, done = os.environ["DRIVE_INBOX_ID"], os.environ["DRIVE_DONE_ID"]

    files = list_inbox(s, inbox)
    print(f"{len(files)} file(s) in the inbox")
    new_posts, new_comments, log = [], [], []
    for f in files:
        try:
            d = parse(download(s, f), collector="export")
            added, skipped_current, weeks = 0, 0, set()
            id_map = {}  # export post_id -> post_id used in the sheet
            for p in d["posts"]:
                if p["week"] >= this_monday and not include_current:
                    skipped_current += 1
                    continue
                k = key_of(p["url"])
                ps = sig(p["platform"], p["published_date"], p["caption"]) if p["caption"] else None
                if k in by_url or (p["platform"], p["post_id"]) in by_id or (ps and ps in by_sig):
                    id_map[p["post_id"]] = by_url[k][0] if k in by_url else (by_sig.get(ps) or p["post_id"])
                    continue
                if p["platform"] == "YouTube" and yt_is_short(p["post_id"]):
                    p.update(format="Short", format_group="Reels/Shorts", url=f"https://www.youtube.com/shorts/{p['post_id']}")
                new_posts.append(p); added += 1; weeks.add(p["week"])
                by_url[k] = (p["post_id"], p["week"]); by_id.add((p["platform"], p["post_id"]))
                if ps:
                    by_sig[ps] = p["post_id"]
                id_map[p["post_id"]] = p["post_id"]
            for cm in d["comments"]:
                pid = id_map.get(cm["post_id"])
                if not pid or cm["comment_id"] in seen_comments:
                    continue
                cm["post_id"] = pid
                new_comments.append(cm); seen_comments.add(cm["comment_id"])
            since = d["since"][:16]
            for w in sorted(weeks) or [""]:
                partial = since and w and since > w  # export window starts after the week began
                note = f"export {f['name']}; posts since {since}" + ("; window starts after the week began, early posts may be missing" if partial else "")
                if skipped_current:
                    note += f"; {skipped_current} post(s) of the current week left for next Monday"
                log.append([now_iso, w, d["brand"], d["platform"], added if w else 0, "partial" if partial else "ok", note])
            move(s, f, inbox, done)
        except Exception as e:
            traceback.print_exc()
            log.append([now_iso, "", "", "", 0, "failed", f"export {f['name']}: {str(e)[:250]}"])

    if new_posts:
        ws_posts.append_rows([[p[k] for k in RAW_COLS] for p in new_posts], value_input_option="RAW")
    if new_comments:
        ws_comments.append_rows([[cm[k] for k in COMMENT_COLS] for cm in new_comments], value_input_option="RAW")
    if log:
        ws_log.append_rows(log, value_input_option="RAW")
    summary = "\n".join(f"| {l[1]} | {l[2]} | {l[3]} | {l[4]} | {l[5]} | {l[6]} |" for l in log)
    print(f"{len(new_posts)} posts, {len(new_comments)} comments added\n{summary}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(f"### Import exports\n{len(files)} file(s), {len(new_posts)} posts, {len(new_comments)} comments added\n\n"
                     f"| Week | Brand | Platform | Rows | Status | Note |\n|---|---|---|---|---|---|\n{summary}\n")


if __name__ == "__main__":
    main()
