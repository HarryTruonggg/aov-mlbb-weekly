"""Parse the social-crawler xlsx exports (Summary / Posts / Comments) into raw_posts / raw_comments rows."""
import re, sys, hashlib, datetime as dt
from urllib.parse import urlparse, parse_qs
import openpyxl

ACCOUNTS = {  # account URL (lower-case, no trailing slash) -> brand
    "facebook.com/lienquanmobile": "AOV", "youtube.com/@garenalienquanmobilevn": "AOV", "tiktok.com/@lienquanmobile_garena": "AOV",
    "facebook.com/mobilelegendsgamevn": "MLBB", "youtube.com/@mobilelegendsbangbangvn": "MLBB", "tiktok.com/@mobilelegendsvn_funtap": "MLBB",
}
PLATFORM = {"facebook report": "Facebook", "tiktok report": "TikTok", "youtube report": "YouTube"}


def week_of(d):
    return (d.date() - dt.timedelta(days=d.weekday())).isoformat()


def key_of(url):
    return re.sub(r"^https?://(www\.|m\.)?", "", (url or "").lower()).rstrip("/")


def post_id_and_format(platform, url):
    p = urlparse(url)
    parts = [x for x in p.path.split("/") if x]
    if platform == "YouTube":
        if "shorts" in parts:
            return parts[parts.index("shorts") + 1], "Short"
        return parse_qs(p.query).get("v", [parts[-1] if parts else url])[0], "Video"
    if platform == "TikTok":
        kind = "Carousel" if "photo" in parts else "TikTok video"
        return parts[-1], kind
    # Facebook
    if "reel" in parts:
        return parts[parts.index("reel") + 1], "Reel"
    if "videos" in parts:
        return parts[parts.index("videos") + 1], "Video"
    if "photo" in parts or "photos" in parts or p.query.startswith("fbid"):
        return parse_qs(p.query).get("fbid", [parts[-1]])[0], "Photo"
    return parts[-1] if parts else url, "Photo"


def cell_link(c):
    return c.hyperlink.target if c.hyperlink and c.hyperlink.target and c.hyperlink.target.startswith("http") else None


def num(v):
    if v in (None, ""):
        return ""
    try:
        return int(float(str(v).replace(",", "")))
    except ValueError:
        return ""


def parse(path, collector="crawler-export"):
    wb = openpyxl.load_workbook(path)
    summ = {str(r[0]).strip().lower(): r[1] for r in wb["Summary"].iter_rows(values_only=True) if r and r[0]}
    title = next((k for k in summ if k.endswith("report")), "")
    platform = PLATFORM.get(title)
    brand = ACCOUNTS.get(key_of(summ.get("url", "")))
    if not platform or not brand:
        raise ValueError(f"{path}: unknown platform/account ({title!r}, {summ.get('url')!r})")
    scraped = summ.get("scraped at (ict)")
    scraped_iso = scraped.replace(microsecond=0).isoformat() + "+07:00" if isinstance(scraped, dt.datetime) else ""

    ws = wb["Posts"]
    head = [str(c.value or "").strip().lower() for c in ws[1]]
    col = lambda *names: next((i for i, h in enumerate(head) if any(h.startswith(n) for n in names)), None)
    i_time, i_text, i_views, i_likes = col("posted"), col("content", "title"), col("views"), col("likes")
    i_comm, i_shares = col("comments"), col("shares")
    i_link = next((i for i, h in enumerate(head) if h == "post"), None)
    posts, by_no = [], {}
    for row in ws.iter_rows(min_row=2):
        url = cell_link(row[i_link]) if i_link is not None else None
        t = row[i_time].value
        if not url or not isinstance(t, dt.datetime):
            continue
        pid, fmt = post_id_and_format(platform, url)
        r = {"week": week_of(t), "brand": brand, "platform": platform, "post_id": str(pid), "url": url,
             "published_date": t.date().isoformat(), "format": fmt, "caption": str(row[i_text].value or "")[:1000],
             "views": num(row[i_views].value) if i_views is not None else "", "reactions_likes": num(row[i_likes].value),
             "comments": num(row[i_comm].value), "shares": num(row[i_shares].value) if i_shares is not None else "", "saves": "",
             "collected_at": scraped_iso, "collector": collector}
        r["format_group"] = "Photo" if fmt in ("Photo", "Carousel") else ("Video" if fmt in ("Video", "Live") else "Reels/Shorts")
        r["is_video"] = "FALSE" if r["format_group"] == "Photo" else "TRUE"
        r["engagement"] = sum(int(r[k]) for k in ("reactions_likes", "comments", "shares", "saves") if r[k] != "")
        posts.append(r)
        by_no[str(row[0].value)] = r

    comments = []
    ws = wb["Comments"]
    for row in ws.iter_rows(min_row=2):
        no, when = str(row[0].value), row[1].value
        if when in (None, "") or row[2].value in (None, "") or str(when).startswith("#") or no not in by_no:
            continue  # group header rows
        p = by_no[no]
        link = cell_link(row[6]) or ""
        q = parse_qs(urlparse(link).query)
        cid = (q.get("reply_comment_id") or q.get("comment_id") or q.get("lc") or [""])[0] or hashlib.sha1(f"{p['post_id']}|{when}|{row[2].value}|{row[3].value}".encode()).hexdigest()[:16]
        comments.append({"week": p["week"], "platform": platform, "post_id": p["post_id"], "comment_id": cid,
                         "published_at": str(when), "likes": num(row[4].value) or 0, "text": str(row[3].value or "")[:2000],
                         "collected_at": scraped_iso, "collector": collector, "type": str(row[5].value or "")})
    return {"platform": platform, "brand": brand, "scraped_at": scraped_iso, "since": str(summ.get("posts since (ict)")), "posts": posts, "comments": comments}


if __name__ == "__main__":
    for f in sys.argv[1:]:
        d = parse(f)
        fm = {}
        for p in d["posts"]:
            fm[p["format"]] = fm.get(p["format"], 0) + 1
        print(f"{d['brand']:4} {d['platform']:8} posts={len(d['posts']):3} comments={len(d['comments']):3} formats={fm} since={d['since'][:16]}")
        for p in d["posts"][:2]:
            print("   ", p["post_id"], p["format"], p["published_date"], p["views"], p["engagement"], p["url"][:60])
        if d["comments"]:
            c = d["comments"][0]; print("    comment:", c["comment_id"], c["type"], c["text"][:40])
