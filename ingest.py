"""Fetch YouTube data into the library and exchange scores with Claude.

  python ingest.py channel <url> [--no-comments] [--recheck-comments]
                                       all new videos of a channel; comments only for eligible ones
  python ingest.py video <url>         one video + its channel + all comments
  python ingest.py comments            fetch comments for eligible videos that have none yet
  python ingest.py refresh [--all]     update views/likes for videos marked interested/watched;
                                       --all = every non-duplicate clip (~13 units per 600 clips)
  python ingest.py import-status <file.json>   {"video_id": "watched|interested|not_interested"} -> user_status
  python ingest.py pull-status         copy the statuses saved by the website (Cloudflare Worker) into user_status
  python ingest.py stats               per-channel summary + estimated quota for missing comments
  python ingest.py export-scoring [--channel TEXT] [--limit N] [--ids a,b] [--all]
                                       compact unscored videos + deduplicated comments for Claude
  python ingest.py ranked [--score N] [--channel TEXT]
                                       compact list of scored videos (for tie-breaking)
  python ingest.py import-scores <file.json>
  python ingest.py set-ties <file.json>    {"video_id": tie_rank, ...} (1 = บนสุดในกลุ่มคะแนนเท่ากัน)
  python ingest.py set-series <file.json>   [{"series": "ชื่อเรื่อง", "videos": [id ตามลำดับ]}]
                                       = เรื่องเดียวกันต่างช่อง/ต่างฉบับ (แต่ละฉบับคือคลิปเดี่ยวหรือชุดตอน)
  python ingest.py set-sets <file.json>   [{"title", "note"?, "parts": [{"id", "label"?, "counted"?, "overlap"?}]}]
                                       ชุดตอน = เรื่องเดียวที่ช่องเดียวลงเป็นหลายคลิป (รวมเวลาไม่นับซ้ำ ให้ผ่าน 10 ชม.)
  python ingest.py remove-set <set_id>
  python ingest.py set-finished <file.json>   {"video_id": {"finished": true|false|null, "note": "..."}}
                                       ป้าย "จบแล้ว" จากคอมเมนต์ (ไม่เกี่ยวกับคะแนน)
  python ingest.py finish-verdicts <file.json>   {"id": ["done"|"open"|"unsure", "เหตุผล"?]}
  python ingest.py channel-verdicts <file.json>  new subscriptions: {"UC…": ["manga"|"other"|"unsure", "เหตุผล"?]}
  python ingest.py screen-baseline               one-off: also screen channels the viewer followed before it was first seen
                                       ผลตรวจ "เรื่องจบจริง" จาก finish pack (done = เข้าคลังแม้ไม่ถึง 10 ชม.)
  python ingest.py set-duplicate <id> <of> [--clear]
                                       mark a re-upload Claude confirmed (kept across mark_duplicates)
  python ingest.py set-language <channel id|title> <th|zh|en|other|auto>
                                       audio language of a channel (default: guessed from titles);
                                       anything but th goes to the site's "other languages" tab
  python ingest.py quota              units used today (Pacific day)

The whole update (subscriptions -> new clips -> comments -> site) is `python update.py`.
Eligible = not a duplicate, longer than 10 h, views above an age-based bar (see db.ELIGIBLE_SQL);
a set (ชุดตอน) counts its parts' hours without overlaps and is represented by its lead clip.
Quota rules: re-running a channel stops at the first already-known page; comments are fetched
once per eligible video (unless --recheck-comments finds the count grew 10%+).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

from googleapiclient.errors import HttpError

import db
import yt_api

ROOT = Path(__file__).parent
DUPLICATE_DURATION_TOLERANCE = 3  # seconds; titles must match exactly


def load_api_key() -> str:
    key = os.environ.get("YOUTUBE_API_KEY", "")
    if key:
        return key
    secrets = ROOT / ".streamlit" / "secrets.toml"
    if secrets.exists():
        import tomllib
        return tomllib.loads(secrets.read_text(encoding="utf-8")).get("YOUTUBE_API_KEY", "")
    return ""


def _channel_row(ch: dict, source_url: str | None = None) -> dict:
    handle = ch["snippet"].get("customUrl")
    if handle and not handle.isascii():  # YouTube drops Thai tone marks in customUrl -> link would not open
        handle = None
    return {
        "channel_id": ch["id"],
        "title": ch["snippet"]["title"],
        "handle": handle,
        "url": f"https://www.youtube.com/{handle}" if handle else f"https://www.youtube.com/channel/{ch['id']}",
        "source_url": source_url,
        "thumbnail_url": yt_api.best_thumb(ch["snippet"].get("thumbnails", {})),
        "uploads_playlist": ch["contentDetails"]["relatedPlaylists"]["uploads"],
        "last_fetched_at": db.now_iso(),
    }


def mark_duplicates(con) -> int:
    """Same exact title (whitespace-trimmed) and duration within a few seconds = same clip.
    The copy with the most views stays; the others point to it via duplicate_of."""
    con.execute("UPDATE videos SET duplicate_of = manual_duplicate_of")
    groups: dict[str, list] = {}
    for r in con.execute("SELECT video_id, title, duration_seconds, view_count FROM videos "
                         "WHERE manual_duplicate_of IS NULL"):
        groups.setdefault(" ".join(r["title"].split()), []).append(r)
    marked = 0
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda r: -(r["view_count"] or 0))
        keepers: list = []
        for r in rows:
            match = next((k for k in keepers
                          if abs((k["duration_seconds"] or 0) - (r["duration_seconds"] or 0))
                          <= DUPLICATE_DURATION_TOLERANCE), None)
            if match:
                con.execute("UPDATE videos SET duplicate_of = ? WHERE video_id = ?",
                            (match["video_id"], r["video_id"]))
                marked += 1
            else:
                keepers.append(r)
    con.commit()
    return marked


def _fetch_comments_into(con, yt, video_ids: list[str], log, sample: bool = False) -> None:
    for i, vid in enumerate(video_ids, 1):
        before = yt_api.units_used
        try:
            rows = yt_api.fetch_comment_sample(yt, vid) if sample else yt_api.fetch_all_comments(yt, vid)
            db.replace_comments(con, vid, rows, status="sample" if sample else "ok")
            log(f"  คอมเมนต์ {i}/{len(video_ids)}: {vid} ได้ {len(rows)} รายการ "
                f"({yt_api.units_used - before} units)")
        except HttpError as e:
            reason = yt_api.error_reason(e)
            if reason == "quotaExceeded":
                raise
            if reason == "commentsDisabled":
                db.replace_comments(con, vid, [], status=reason)
            else:
                con.execute(
                    "UPDATE videos SET comments_fetched_at = ?, comments_status = ? WHERE video_id = ?",
                    (db.now_iso(), reason, vid),
                )
            log(f"  คอมเมนต์ {i}/{len(video_ids)}: {vid} ข้าม ({yt_api.ERROR_TH.get(reason, reason)})")
        _log_quota(con, yt_api.units_used - before)
        con.commit()


_units_logged = 0


def _log_quota(con, units: int) -> None:
    global _units_logged
    db.add_quota(con, units)
    _units_logged += units


def flush_quota(con) -> None:
    """Log units spent outside comment fetching (channels/playlists/videos)."""
    _log_quota(con, yt_api.units_used - _units_logged)
    con.commit()


def _ensure_channel(con, yt, channel_id: str) -> None:
    if not con.execute("SELECT 1 FROM channels WHERE channel_id = ?", (channel_id,)).fetchone():
        row = _channel_row(yt_api.fetch_channel(yt, channel_id=channel_id))
        row["last_fetched_at"] = None  # only one video was fetched, not the channel's list
        db.upsert_channel(con, row)


def _missing_comment_ids(con, channel_id: str | None = None) -> list[str]:
    sql = f"SELECT v.video_id FROM videos v WHERE {db.NEEDS_COMMENTS_SQL}"
    args: tuple = ()
    if channel_id:
        sql += " AND v.channel_id = ?"
        args = (channel_id,)
    return [r["video_id"] for r in con.execute(sql + " ORDER BY v.view_count DESC", args)]


def ingest_video(con, yt, url: str, log=print) -> str:
    vid = yt_api.parse_video_id(url)
    if not vid:
        raise ValueError("อ่านรหัสวิดีโอจากลิงก์ไม่ได้")
    rows = yt_api.fetch_videos(yt, [vid])
    if not rows:
        raise ValueError(yt_api.ERROR_TH["videoNotFound"])
    _ensure_channel(con, yt, rows[0]["channel_id"])
    db.upsert_videos(con, rows)
    con.commit()
    log(f"วิดีโอ: {rows[0]['title']}")
    _fetch_comments_into(con, yt, [vid], log)
    return vid


def ingest_channel(con, yt, url: str, max_videos: int = 5000, recheck_comments: bool = False,
                   fetch_comments: bool = True, log=print) -> list[str]:
    ch = yt_api.fetch_channel(yt, url)
    if not ch:
        raise ValueError(yt_api.ERROR_TH["channelNotFound"])
    row = _channel_row(ch, url.strip())
    db.upsert_channel(con, row)
    known = {r["video_id"] for r in con.execute(
        "SELECT video_id FROM videos WHERE channel_id = ?", (ch["id"],))}
    new_ids = yt_api.fetch_new_video_ids(yt, row["uploads_playlist"], known, max_videos)
    videos = yt_api.fetch_videos(yt, new_ids)
    db.upsert_videos(con, videos)
    con.commit()
    dups = mark_duplicates(con)
    eligible = con.execute(f"SELECT COUNT(*) FROM videos v WHERE v.channel_id = ? AND {db.ELIGIBLE_SQL}",
                           (ch["id"],)).fetchone()[0]
    log(f"ช่อง: {row['title']} | คลิปใหม่ {len(videos)} (มีอยู่แล้ว {len(known)}) | "
        f"เข้าเกณฑ์ {eligible} | คลิปซ้ำในคลังทั้งหมด {dups}")
    if len(videos) < len(new_ids):
        log(f"  ข้าม {len(new_ids) - len(videos)} คลิปที่เป็น private/ถูกลบ")
    if not fetch_comments:
        return [v["video_id"] for v in videos]

    targets = _missing_comment_ids(con, ch["id"])
    if recheck_comments:
        targets += [r["video_id"] for r in con.execute(
            f"""SELECT v.video_id FROM videos v
               WHERE v.channel_id = ? AND {db.ELIGIBLE_SQL} AND v.comments_status = 'ok'
                 AND v.comment_count > 1.1 * (SELECT COUNT(*) FROM comments c WHERE c.video_id = v.video_id) + 5""",
            (ch["id"],))]
    _fetch_comments_into(con, yt, targets, log)
    return [v["video_id"] for v in videos]


def _eligible_ids(con) -> set[str]:
    return {r["video_id"] for r in con.execute(f"SELECT v.video_id FROM videos v WHERE {db.ELIGIBLE_SQL}")}


SMART_REFRESH_GONE_DAYS = 30


def _refresh_video_ids(con, yt, ids: list[str]) -> tuple[list[dict], list[str]]:
    """Fetch metadata for `ids` (1 unit per 50), upsert live/unavailable ones, and mark missing ones gone."""
    if not ids:
        return [], []
    rows = yt_api.fetch_videos(yt, ids)
    db.upsert_videos(con, rows)
    got = {r["video_id"] for r in rows}
    missing = [i for i in ids if i not in got]
    blocked = [r["video_id"] for r in rows if r.get("unavailable_reason")]
    # videos.list returns nothing for deleted/private clips -> hide them (a later refresh that gets the
    # clip back clears gone_at again in upsert_videos)
    con.executemany(
        "UPDATE videos SET gone_at = COALESCE(gone_at, ?), gone_reason = COALESCE(gone_reason, 'not_found') WHERE video_id = ?",
        [(db.now_iso(), i) for i in missing],
    )
    con.commit()
    live_rows = [r for r in rows if not r.get("unavailable_reason")]
    return live_rows, missing + blocked


def refresh_stats(con, yt, statuses: list[str], log=print, all_videos: bool = False, smart: bool = False,
                  library_only: bool = False) -> int:
    """Update views/likes/comment counts (1 unit per 50 clips). With smart=True (used by update.py),
    only refresh clips that can affect eligibility or display (>=10 h, set parts, user_status, or
    finished stories) plus gone clips checked >30 days ago; short standalone clips are refreshed on
    demand when they join a candidate set."""
    if library_only:
        ids = [r["video_id"] for r in con.execute(f"""
            SELECT DISTINCT v.video_id FROM videos v
            WHERE {db.IN_LIBRARY_SQL}
               OR v.video_id IN (
                    SELECT video_id FROM videos
                    WHERE duplicate_of IS NULL AND gone_at IS NULL
                      AND duration_seconds >= {db.MIN_DURATION_SECONDS}
                      AND (julianday('now') - julianday(published_at)) <= {db.RISING_MAX_AGE_DAYS}
                      AND COALESCE(view_count, 0) >= {db.RISING_MIN_VIEWS}
               )""")]
    elif all_videos and smart:
        ids = [r["video_id"] for r in con.execute(f"""
            SELECT video_id FROM videos
            WHERE duplicate_of IS NULL
              AND (gone_at IS NULL OR stats_updated_at IS NULL
                   OR julianday('now') - julianday(stats_updated_at) >= {SMART_REFRESH_GONE_DAYS})
              AND (duration_seconds >= {db.MIN_DURATION_SECONDS}
                   OR video_id IN (SELECT video_id FROM set_parts)
                   OR video_id IN (SELECT video_id FROM user_status)
                   OR video_id IN (SELECT video_id FROM finish_checks WHERE verdict = 'done'))""")]
    elif all_videos:
        ids = [r["video_id"] for r in con.execute("SELECT video_id FROM videos WHERE duplicate_of IS NULL")]
    else:
        marks = ",".join("?" * len(statuses))
        ids = [r["video_id"] for r in con.execute(
            f"SELECT video_id FROM user_status WHERE status IN ({marks})", statuses)]
    before = _eligible_ids(con)
    rows, gone = _refresh_video_ids(con, yt, ids)
    log(f"อัปเดตยอดวิว/ไลก์ {len(rows)} คลิป"
        + (f" · ไม่พบบน YouTube / ถูกบล็อก {len(gone)} คลิป — ซ่อนจากเว็บ" if gone else ""))
    if all_videos or library_only:
        after = _eligible_ids(con)
        scored = {r["video_id"] for r in con.execute("SELECT video_id FROM scores")}
        new = sorted(after - before)
        log(f"เข้าเกณฑ์ใหม่ {len(new)} คลิป (ต้องดึงคอมเมนต์+ให้คะแนน: {len([i for i in new if i not in scored])}) · "
            f"หลุดเกณฑ์ {len(before - after)} คลิป")
        for i in new:
            log(f"  + {i}")
    return len(rows)


def print_stats(con) -> None:
    rows = con.execute(f"""
        SELECT c.title, COUNT(*) AS total,
          SUM(v.duplicate_of IS NOT NULL) AS dups,
          SUM(CASE WHEN {db.ELIGIBLE_SQL} THEN 1 ELSE 0 END) AS eligible,
          SUM(CASE WHEN {db.ELIGIBLE_SQL} AND v.comments_fetched_at IS NOT NULL THEN 1 ELSE 0 END) AS with_comments,
          SUM(CASE WHEN {db.ELIGIBLE_SQL} AND v.comments_fetched_at IS NULL
                   THEN (COALESCE(v.comment_count, 0) + 99) / 100 + 1 ELSE 0 END) AS est_units,
          SUM(CASE WHEN {db.ELIGIBLE_SQL} AND s.video_id IS NOT NULL THEN 1 ELSE 0 END) AS scored,
          SUM(CASE WHEN {db.ELIGIBLE_SQL} THEN v.view_count ELSE 0 END) AS eligible_views
        FROM videos v JOIN channels c USING (channel_id) LEFT JOIN scores s USING (video_id)
        GROUP BY c.channel_id ORDER BY c.title""").fetchall()
    print("ช่อง | คลิปทั้งหมด | ซ้ำ | เข้าเกณฑ์ | มีคอมเมนต์แล้ว | ให้คะแนนแล้ว | โควตาที่ต้องใช้ดึงคอมเมนต์ที่ขาด (ประมาณ)")
    for r in rows:
        print(f"{r['title']} | {r['total']} | {r['dups']} | {r['eligible']} | {r['with_comments']} | "
              f"{r['scored']} | ~{r['est_units']}")
    print(f"โควตาวันนี้ (นับจากโค้ด): {db.quota_today(con)} / 10,000")


# ------------------------------------------------------------------ export for Claude

_MENTION = re.compile(r"@[\w.\-฀-๿]+")
_LETTER = re.compile(r"[A-Za-zก-ฮ]")
_NOISE = re.compile(r"^[\d\s:.,!?~\-+*/#()\[\]5]*$")


def _norm(text: str) -> str:
    return " ".join(_MENTION.sub("", text or "").replace("​", "").split())


def _is_noise(text: str) -> bool:
    """Emoji/laughs/timestamps only, e.g. '555', '😂😂', '6:38:51'."""
    letters = _LETTER.findall(text)
    return len(letters) < 2 or bool(_NOISE.match(text))


def _short(n) -> str:
    if n is None:
        return "-"
    for div, suf in ((1_000_000, "M"), (1_000, "K")):
        if n >= div:
            return f"{n / div:.1f}{suf}"
    return str(n)


_NEG = re.compile(r"ไม่สนุก|น่าเบื่อ|เบื่อ|น้ำ|ยืด|ช้า|เสียง|พากย์|ข้าม|ตัด|ขาด|หาย|งง|ขยะ|กาก|ห่วย|เสียเวลา|"
                  r"ไม่ไหว|ไม่จบ|ซ้ำ|มั่ว|โง่|ไร้สาระ|ลาก|พูด|คุย")
_SEQUEL = re.compile(r"ต่อ|ภาค|ss ?\d|ซีซั่?น|season|ep|รอ|จบ", re.I)
_PRAISE = re.compile(r"สนุก|ชอบ|ดี|มันส์|มัน|เยี่ยม|สุดยอด|เพลิน|ฮา|ขำ|ดาว|เริ่ด|ปัง|แนะนำ|thank|good", re.I)
SHORT_LEN = 30


def compact_comments(rows, max_len: int = 160, max_reply_len: int = 100, max_replies: int = 3,
                     max_long: int = 50) -> tuple[list[str], int]:
    """Token-lean view of a video's comments for scoring. Author names are never included.

    - exact duplicates (after removing @mentions/extra spaces) are merged as ×n
    - emoji / laugh / timestamp-only comments are dropped and counted as noise
    - short (<=30 chars), low-like comments that only praise or ask for a sequel become counts;
      short comments with complaint words are always kept verbatim
    - longer comments: top 50 by likes, plus every remaining one that contains a complaint word
    - kept threads are numbered #1, #2, ... and their replies #1.1, #1.2 (at most 3 per thread,
      most-liked first), shown under threads with 3+ likes, a complaint word, or 2+ replies
    """
    tops: OrderedDict[str, dict] = OrderedDict()
    replies: dict[str, list[str]] = {}
    noise = 0
    for r in rows:
        text = _norm(r["text"])
        if _is_noise(text):
            noise += 1
            continue
        if r["parent_id"]:
            replies.setdefault(r["parent_id"], []).append((r["like_count"] or 0, text[:max_reply_len]))
            continue
        key = text.lower()
        g = tops.setdefault(key, {"text": text, "n": 0, "likes": 0, "ids": []})
        g["n"] += 1
        g["likes"] += r["like_count"] or 0
        g["ids"].append(r["comment_id"])

    praise = sequel = 0
    short_other: list[str] = []
    long_groups = []
    for g in tops.values():
        has_replies = any(replies.get(cid) for cid in g["ids"])
        if len(g["text"]) <= SHORT_LEN and g["likes"] < 2 and not has_replies:
            if _NEG.search(g["text"]):
                short_other.append(g["text"] + (f" ×{g['n']}" if g["n"] > 1 else ""))
            elif _SEQUEL.search(g["text"]):
                sequel += g["n"]
            elif _PRAISE.search(g["text"]):
                praise += g["n"]
            else:
                short_other.append(g["text"] + (f" ×{g['n']}" if g["n"] > 1 else ""))
        else:
            long_groups.append(g)

    lines = []
    ranked = sorted(long_groups, key=lambda g: (-g["likes"], -g["n"]))
    kept = ranked[:max_long] + [g for g in ranked[max_long:] if _NEG.search(g["text"])]
    for no, g in enumerate(kept, 1):
        dup = f" ×{g['n']}" if g["n"] > 1 else ""
        lines.append(f"#{no} [{g['likes']}] {g['text'][:max_len]}{dup}")
        reps = sorted((x for cid in g["ids"] for x in replies.get(cid, [])), key=lambda x: -x[0])
        # replies show how the crowd reacted (agreed / pushed back): keep them under popular threads,
        # under complaints, and under threads that drew 2+ replies
        if not reps or not (g["likes"] >= 3 or _NEG.search(g["text"]) or len(reps) >= 2):
            continue
        seen: set[str] = set()
        for rl, rep in reps:
            if rep.lower() not in seen and len(seen) < max_replies:
                seen.add(rep.lower())
                lines.append(f"  #{no}.{len(seen)} [{rl}] {rep}")
    if len(kept) < len(ranked):
        lines.append(f"(+{len(ranked) - len(kept)} more neutral/positive longer comments omitted)")
    lines.append(f"short: praise={praise} sequel_request={sequel}"
                 + (f" | {' | '.join(short_other)}" if short_other else ""))
    return lines, noise


# Rule-based counts over every top-level comment, so the scorer sees the crowd's balance before
# reading individual comments. Each category shows comments/likes (likes = how many agreed).
SIGNALS = {
    "praise": re.compile(r"(?<!ไม่)(สนุก|ชอบ|มันส์|เยี่ยม|สุดยอด|เพลิน|ปัง|เริ่ด|ดีมาก|คุ้ม|ดูวน|ดูจบ)|good|thank", re.I),
    "sequel": re.compile(r"ภาค ?ต่อ|ภาค ?\d|ขอต่อ|ต่อด่วน|ซีซั่?น|season|ss ?\d|รอ(ภาค|ตอน)", re.I),
    "audio": re.compile(r"เสียง ?(หาย|เงียบ|เบา|แตก|ไม่มี|ไม่ได้ยิน|ไม่ตรง)|ไม่มีเสียง|ไม่พากย์|พากย์หาย|ไม่มีซับ|ซับหาย"),
    "skip": re.compile(r"ข้าม|ตัดต่อ|ตัดจบ|ตอนหาย|ขาดหาย|เนื้อเรื่องหาย|หายไป ?\d|ไม่ต่อเนื่อง|กระโดด|ขาดตอน"),
    "filler": re.compile(r"น้ำ ?(เยอะ|มาก|ท่วม|ลาย)|ยืด|ลากยาว|เดินเรื่องช้า|เอาแต่พูด|พูดเยอะ|คุยเยอะ|(?<!ไม่)น่าเบื่อ"),
    "dislike": re.compile(r"ไม่สนุก|ไม่ชอบ|ห่วย|ขยะ|เสียเวลา|ไม่ไหว|ไม่สมเหตุสมผล|มั่ว|งง|เลิกดู"),
}


FINISH = {
    "done": re.compile(r"(?<!ยังไม่)(?<!ไม่)จบ ?(แล้ว|สมบูรณ์|บริบูรณ์|ดี|สวย|ครบ|แฮปปี้)|ดูจบแล้ว|ตอนจบ|จบเรื่อง|happy ?end", re.I),
    "open": re.compile(r"ยังไม่จบ|ไม่จบ|ค้างไว้|ค้างคา|จบห้วน|ตัดจบ|รอ ?(ภาค|ตอน|ss|ซีซั่?น)|มีต่อ(ไหม|มั้ย|ป่าว)|"
                       r"ต่อ(ไหม|มั้ย)|ภาค ?ต่อ|ภาค ?\d", re.I),
}


def finish_signals(rows, examples: int = 3) -> str:
    """Whether viewers say the story ends in this clip/set (for the "จบแล้ว" tag, not the score):
    counts + the most-liked short examples of each side."""
    out = []
    for k, rx in FINISH.items():
        hits = sorted(((r["like_count"] or 0, _norm(r["text"])) for r in rows if rx.search(_norm(r["text"]))),
                      key=lambda x: -x[0])
        ex = " | ".join(f"[{lk}] {t[:70]}" for lk, t in hits[:examples])
        out.append(f"{k}={len(hits)}" + (f" ({ex})" if ex else ""))
    return "finish: " + " · ".join(out)


def comment_signals(rows) -> str:
    counts = {k: [0, 0] for k in SIGNALS}
    for r in rows:
        if r["parent_id"]:
            continue
        text = _norm(r["text"])
        for k, rx in SIGNALS.items():
            if rx.search(text):
                counts[k][0] += 1
                counts[k][1] += r["like_count"] or 0
    return "signals: " + " ".join(f"{k}={n}/{_short(l)}👍" for k, (n, l) in counts.items())


def _video_header(v, rows) -> str:
    like_pct = f"{100 * v['like_count'] / v['view_count']:.2f}%" if v["like_count"] and v["view_count"] else "-"
    return (f"ch={v['channel_title']} pub={v['published_at'][:10]} dur={(v['duration_seconds'] or 0) / 3600:.1f}h "
            f"views={_short(v['view_count'])} likes={_short(v['like_count'])} ({like_pct}) "
            f"comments={v['comment_count']} fetched={len(rows)}")


def _comment_rows(con, video_id: str):
    """Comments of a clip — for a set's lead clip, the comments of every part of the set."""
    return con.execute("SELECT comment_id, parent_id, text, like_count FROM comments WHERE video_id IN "
                       "(SELECT video_id FROM set_parts WHERE set_id = ?1 UNION SELECT ?1) "
                       "ORDER BY published_at", (video_id,)).fetchall()


def _set_header(con, video_id: str) -> list[str]:
    st = con.execute("SELECT * FROM sets WHERE set_id = ?", (video_id,)).fetchone()
    if not st:
        return []
    parts = db.set_parts(con, video_id)
    hours = sum(p["duration_seconds"] or 0 for p in parts if p["counted"]) / 3600
    lines = [f"ชุดตอน «{st['title']}» {len(parts)} คลิป รวม {hours:.1f}h (ไม่นับซ้ำ) — ให้คะแนนทั้งชุด"
             + (f" · หมายเหตุ: {st['note']}" if st["note"] else "")]
    for p in parts:
        skip = "" if p["counted"] else f"(ไม่นับเวลา: {p['overlap_note'] or 'ทับตอนอื่น'}) "
        lines.append(f"  {p['part_order']}. `{p['video_id']}` {p['label'] or ''} {(p['duration_seconds'] or 0) / 3600:.1f}h "
                     f"views={_short(p['view_count'])} {skip}| {p['title'][:70]}")
    return lines


SCORE_BANDS = [(85, 101), (70, 85), (55, 70), (40, 55), (0, 40)]


def calibration_lines(con, per_band: int = 2) -> list[str]:
    """Already-scored clips, a couple per score band, shown as numbers + the one-line reason only
    (no comments) so new clips are scored on the same scale as the old ones."""
    out = []
    for lo, hi in SCORE_BANDS:
        rows = con.execute(f"""
            SELECT v.*, c.title AS channel_title, s.score, s.reasons FROM videos v
            JOIN channels c USING (channel_id) JOIN scores s USING (video_id)
            WHERE {db.ELIGIBLE_SQL} AND s.score >= ? AND s.score < ? AND v.comments_status = 'ok'
            ORDER BY v.comment_count DESC LIMIT ?""", (lo, hi, per_band)).fetchall()
        for v in rows:
            c_rows = _comment_rows(con, v["video_id"])
            out += [f"- **{v['score']:.0f}** {v['title'][:60]} | {_video_header(v, c_rows)}",
                    f"  {comment_signals(c_rows)} | เหตุผลเดิม: {(v['reasons'] or '')[:180]}"]
    return out


def export_scoring(con, channel: str | None = None, limit: int | None = None,
                   ids: list[str] | None = None, include_scored: bool = False,
                   with_calibration: bool = False, extra: list[str] | None = None,
                   tag: str | None = None) -> Path:
    where = [db.ELIGIBLE_SQL]
    args: list = []
    if not include_scored:
        where.append("s.video_id IS NULL")
    if channel:
        where.append("(c.title LIKE ? OR c.handle LIKE ?)")
        args += [f"%{channel}%", f"%{channel}%"]
    if ids:
        where.append(f"v.video_id IN ({','.join('?' * len(ids))})")
        args += ids
    sql = f"""SELECT v.*, c.title AS channel_title FROM videos v JOIN channels c USING (channel_id)
              LEFT JOIN scores s USING (video_id) WHERE {' AND '.join(where)}
              ORDER BY c.title, v.published_at"""
    if limit:
        sql += f" LIMIT {int(limit)}"
    vids = con.execute(sql, args).fetchall()
    tag = tag or re.sub(r"\W+", "-", channel or ("ids" if ids else "all")).strip("-")
    out = ROOT / "data" / "to_score" / f"{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_{tag}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"# {len(vids)} videos. Format: #n [likes] comment ×duplicates; #n.k = reply k under thread n. "
             "signals = rule-based counts over all top-level comments (comments/likes). "
             "Noise = emoji/laugh/timestamp-only.", ""]
    if with_calibration:
        lines += ["## มาตรฐานเดิม (คลิปที่ให้คะแนนแล้ว ช่วงคะแนนละ 2 คลิป)", *calibration_lines(con), ""]
    lines += extra or []
    for v in vids:
        rows = _comment_rows(con, v["video_id"])
        body, noise = compact_comments(rows)
        lines += [
            f"## {v['video_id']} | {v['title']}",
            f"{_video_header(v, rows)} noise={noise} status={v['comments_status']}",
            *_set_header(con, v["video_id"]),
            comment_signals(rows), finish_signals(rows), *body, "",
        ]
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


# ---------------------------------------------------------------- ตอนใหม่ของชุดที่มีคะแนนแล้ว
# User 2026-11-23: a new episode does not re-score the whole set. Claude reads only the new part's comments,
# keeps the score (adds one line to the reasons) or moves it when the new part clearly changes things
# (audio broken, quality drops, the story is cut off / finally ends). A set that grew a lot is flagged for a
# full re-score instead.
REGROW_RATIO = 0.5


def export_new_parts(con, max_comments: int = 60) -> tuple[Path | None, int]:
    rows = con.execute("""SELECT p.set_id, p.video_id FROM set_parts p JOIN videos v USING (video_id)
                          JOIN scores s ON s.video_id = p.set_id
                          WHERE p.reviewed = 0 AND v.gone_at IS NULL AND v.comments_fetched_at IS NOT NULL
                          ORDER BY p.set_id, p.part_order""").fetchall()
    if not rows:
        return None, 0
    by_set: dict[str, list[str]] = OrderedDict()
    for r in rows:
        by_set.setdefault(r["set_id"], []).append(r["video_id"])
    lines = ["# ตอนใหม่ของชุดที่มีคะแนนแล้ว — อ่านเฉพาะคอมเมนต์ตอนใหม่ ไม่ต้องให้คะแนนทั้งชุดใหม่",
             "ตอบ `data/scores/newparts_<YYYYMMDD>.json` = `{\"set_id\": {\"note\": \"เพิ่มตอน 3 (วันที่): สั้นๆ\", "
             "\"score\"?: ใส่เฉพาะเมื่อตอนใหม่เปลี่ยนภาพชัด, \"finished\"?: true/false, \"finished_note\"?}}` "
             "→ `python ingest.py review-parts <file>`",
             "ไม่มีปัญหา = คงคะแนน · เสียงพัง/คุณภาพตก/ตัดจบ = หัก · มีป้าย 'ควรให้คะแนนใหม่ทั้งชุด' = "
             "`export-scoring --all --ids <set_id>` แล้ว import-scores แทน", ""]
    for sid, new_ids in by_set.items():
        sc = con.execute("SELECT score, reasons, finished FROM scores WHERE video_id = ?", (sid,)).fetchone()
        parts = db.set_parts(con, sid)
        old_h = sum(p["duration_seconds"] or 0 for p in parts if p["counted"] and p["video_id"] not in new_ids) / 3600
        new_h = sum(p["duration_seconds"] or 0 for p in parts if p["counted"] and p["video_id"] in new_ids) / 3600
        regrow = old_h > 0 and new_h / old_h > REGROW_RATIO
        lines += [f"## ชุด {sid} คะแนนเดิม {sc['score']:.0f}" + (" · ติดป้ายจบแล้ว" if sc["finished"] else "")
                  + (f" · ⚠️ ควรให้คะแนนใหม่ทั้งชุด (ยาวขึ้น {new_h:.1f}h จากเดิม {old_h:.1f}h)" if regrow else ""),
                  f"เหตุผลเดิม: {(sc['reasons'] or '')[:300]}", *_set_header(con, sid)]
        for vid in new_ids:
            v = con.execute("SELECT v.*, c.title AS channel_title FROM videos v JOIN channels c USING (channel_id) "
                            "WHERE v.video_id = ?", (vid,)).fetchone()
            c_rows = con.execute("SELECT comment_id, parent_id, text, like_count FROM comments WHERE video_id = ? "
                                 "ORDER BY published_at", (vid,)).fetchall()
            body, noise = compact_comments(c_rows)
            lines += [f"### ตอนใหม่ `{vid}` | {v['title']}", f"{_video_header(v, c_rows)} noise={noise}",
                      comment_signals(c_rows), finish_signals(c_rows), *body[:max_comments], ""]
    out = ROOT / "data" / "to_score" / f"{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_newparts.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out, len(by_set)


def review_parts(con, m: dict) -> int:
    for sid, it in m.items():
        db.review_new_parts(con, sid, it.get("note", ""), it.get("score"))
        if "finished" in it:
            db.set_finished(con, sid, it["finished"], it.get("finished_note"))
    con.commit()
    return len(m)


def print_ranked(con, score: float | None = None, channel: str | None = None) -> None:
    where, args = [db.ELIGIBLE_SQL], []
    if score is not None:
        where.append("s.score = ?"); args.append(score)
    if channel:
        where.append("(c.title LIKE ? OR c.handle LIKE ?)"); args += [f"%{channel}%"] * 2
    for r in con.execute(f"""
            SELECT v.video_id, v.title, v.view_count, v.like_count, v.published_at, v.duration_seconds,
                   s.score, s.tie_rank, s.series, s.series_order, c.title AS ch
            FROM videos v JOIN scores s USING (video_id) JOIN channels c USING (channel_id)
            WHERE {' AND '.join(where)} ORDER BY s.score DESC, s.tie_rank, v.view_count DESC""", args):
        series = f" series={r['series']}#{r['series_order']}" if r["series"] else ""
        st = con.execute("SELECT COUNT(*) n, SUM(v.duration_seconds * p.counted) d FROM set_parts p "
                         "JOIN videos v USING (video_id) WHERE p.set_id = ?", (r["video_id"],)).fetchone()
        if st["n"]:
            series += f" [ชุด {st['n']} คลิป {st['d'] / 3600:.1f}h]"
        print(f"{r['score']:.0f}/{r['tie_rank'] or '-'} {r['video_id']} {r['ch']} | views={_short(r['view_count'])} "
              f"likes={_short(r['like_count'])} {r['duration_seconds'] / 3600:.1f}h {r['published_at'][:10]}"
              f"{series} | {r['title'][:70]}")


def import_scores(con, path: Path) -> int:
    """JSON list: {video_id, score 0-100, summary, reasons, tie_rank?, series?, series_order?,
    finished? (true/false/null = ป้ายจบแล้ว ไม่เกี่ยวกับคะแนน), finished_note?}"""
    items = json.loads(path.read_text(encoding="utf-8"))
    for it in items:
        seen = len(_comment_rows(con, it["video_id"]))
        db.upsert_score(con, it["video_id"], float(it["score"]), it.get("summary", ""), it.get("reasons", ""),
                        seen, it.get("tie_rank"), it.get("series"), it.get("series_order"))
        if "finished" in it:
            db.set_finished(con, it["video_id"], it["finished"], it.get("finished_note"))
        else:  # a story judged finished by finish-verdicts keeps its tag without repeating it here
            fc = con.execute("""SELECT note FROM finish_checks WHERE verdict = 'done'
                                  AND video_id IN (SELECT video_id FROM set_parts WHERE set_id = ?1 UNION SELECT ?1)""",
                             (it["video_id"],)).fetchone()
            if fc:
                db.set_finished(con, it["video_id"], True, fc["note"])
    con.commit()
    return len(items)



# ---------------------------------------------------------------- เรื่องจบจริง (finish check)
# Cheap on purpose (user 2026-11-12): code picks at most 8 short lines per clip that talk about an ending,
# Claude only reads those lines and answers one word per clip. Titles ("ดูจบในตอน!") never count.
_FIN_TALK = re.compile(r"จบ|ต่อ|ภาค|ซีซั่?น|ss ?\d|season|ค้าง|end", re.I)
FINISH_LINES = 8
FINISH_LINE_LEN = 80


def _is_uploader(author: str | None, ch) -> bool:
    a = (author or "").lstrip("@").strip().casefold()
    return bool(a) and a in {(ch["handle"] or "").lstrip("@").casefold(), (ch["title"] or "").casefold()}


def finish_evidence(rows, ch) -> tuple[bool, list[str]]:
    """(worth reading, lines). Worth reading = a viewer says it ended, or the uploader talks about
    an ending / next part. Lines: uploader first (2), then the most-liked "ended" lines (3), then the
    most-liked other ending/continuation talk — each cut to 80 chars, duplicates dropped."""
    seen, up, done, other = set(), [], [], []
    for r in sorted(rows, key=lambda r: -(r["like_count"] or 0)):
        t = _norm(r["text"] or "")
        if not _FIN_TALK.search(t) or t[:40] in seen:
            continue
        seen.add(t[:40])
        if _is_uploader(r["author"], ch):
            up.append(f"  [ช่อง] {t[:FINISH_LINE_LEN]}")
        else:
            (done if FINISH["done"].search(t) else other).append(f"  [{r['like_count'] or 0}] {t[:FINISH_LINE_LEN]}")
    if not (up or done):
        return False, []
    pick = up[:2] + done[:3]
    return True, pick + other[:FINISH_LINES - len(pick)]


def finish_triage(con, candidates: list[str], library: list[str],
                  group_notes: dict[str, str] | None = None) -> tuple[Path | None, int, int]:
    """Writes the finish pack. Clips with no talk of an ending are settled as nosignal right here
    (no reading). Returns (pack path or None, clips to read, nosignal)."""
    blocks: dict[str, list[str]] = {"new": [], "lib": []}
    n_read = n_none = 0
    notes = group_notes or {}
    for kind, ids in (("new", candidates), ("lib", library)):
        for vid in ids:
            v = con.execute("SELECT v.title, v.duration_seconds, v.view_count, c.title AS ct, c.handle "
                            "FROM videos v JOIN channels c USING (channel_id) WHERE v.video_id = ?", (vid,)).fetchone()
            rows = con.execute("SELECT author, text, like_count FROM comments WHERE video_id IN "
                               "(SELECT video_id FROM set_parts WHERE set_id = ?1 UNION SELECT ?1)", (vid,)).fetchall()
            worth, lines = finish_evidence(rows, {"title": v["ct"], "handle": v["handle"]})
            if not worth:
                db.save_finish_check(con, vid, "nosignal", None, len(rows))
                n_none += 1
                continue
            n_read += 1
            extra = f" {notes[vid]}" if vid in notes else ""
            blocks[kind] += [f"{vid} | {v['duration_seconds'] / 3600:.1f}h{extra} | {_short(v['view_count'])} | {_norm(v['title'])[:60]}",
                             *lines]
    con.commit()
    if not n_read:
        return None, 0, n_none
    out = ROOT / "data" / "to_score" / f"{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_finish.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join([
        "# เรื่องจบจริงไหม (ไม่ใช่ให้คะแนน) — อ่านเฉพาะบรรทัดคอมเมนต์ ชื่อคลิปไม่นับเป็นหลักฐาน",
        "done = ≥2 คนยืนยันว่าเรื่องจบ หรือช่องยืนยัน และไม่มีใครบอกว่ามีต่อ · "
        "open = จบแค่ซีซั่น/มีภาคต่อ/ตัดจบ/จบห้วน/คนรอตอนต่อ · unsure = หลักฐานไม่พอ (= ไม่จบ)",
        'ตอบ JSON {"id": ["done", "เหตุผลสั้นๆ ที่จะแสดงบนเว็บ"], "id2": ["open"], "id3": ["unsure"]} '
        "→ python ingest.py finish-verdicts <file>", "",
        f"## คลิปนอกคลัง 4 ชม.+ (done = เข้าคลัง) {sum(1 for l in blocks['new'] if not l.startswith(' '))}",
        *blocks["new"], "",
        f"## เรื่องในคลัง (done = ป้ายจบแล้ว) {sum(1 for l in blocks['lib'] if not l.startswith(' '))}",
        *blocks["lib"], ""]), encoding="utf-8")
    return out, n_read, n_none


def library_unchecked(con) -> list[str]:
    """Scored library units whose ending was never judged (no tag decision, no finish check)."""
    return [r[0] for r in con.execute(f"""SELECT v.video_id FROM videos v JOIN scores s USING (video_id)
        WHERE {db.ELIGIBLE_SQL} AND s.finished IS NULL AND v.comments_fetched_at IS NOT NULL
          AND v.video_id NOT IN (SELECT video_id FROM finish_checks)""")]


def import_finish_verdicts(con, m: dict) -> dict[str, int]:
    """{"id": ["done"|"open"|"unsure", note?]} -> finish_checks; scored units also get their tag."""
    n = {"done": 0, "open": 0, "unsure": 0}
    for vid, val in m.items():
        verdict, note = (val, None) if isinstance(val, str) else (val[0], val[1] if len(val) > 1 else None)
        if verdict not in n:
            raise ValueError(f"{vid}: ผลต้องเป็น done/open/unsure ไม่ใช่ {verdict}")
        cnt = con.execute("SELECT COUNT(*) FROM comments WHERE video_id = ?", (vid,)).fetchone()[0]
        db.save_finish_check(con, vid, verdict, note, cnt)
        if con.execute("SELECT 1 FROM scores WHERE video_id = ?", (vid,)).fetchone():
            db.set_finished(con, vid, {"done": True, "open": False, "unsure": None}[verdict], note)
        n[verdict] += 1
    con.commit()
    return n


CHANNEL_VERDICTS = ("manga", "other", "unsure")


def export_channel_review(con) -> tuple[Path | None, int]:
    """Sheet of new subscriptions that have long clips (sub_watch.status = 'review'): a few lines each so
    Claude can tell a story-narration channel from music / live / podcast / lessons without more API calls."""
    rows = con.execute("SELECT channel_id, title, sample FROM sub_watch WHERE status = 'review' "
                       "ORDER BY first_seen_at").fetchall()
    if not rows:
        return None, 0
    lines = []
    for r in rows:
        s = json.loads(r["sample"])
        lines.append(f"{r['channel_id']} | {r['title']} | คลิป 1 ชม.+ {s['n_long']}/{s['n_recent']} คลิปล่าสุด"
                     + (f" | {s['desc']}" if s.get("desc") else ""))
        lines += [f"  {sec / 3600:.1f}h | {_short(views)} | {_norm(title)}" for title, sec, views in s["clips"]]
    out = ROOT / "data" / "to_score" / f"{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_channels.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join([
        "# ช่องที่ติดตามใหม่: เป็นช่องเล่าเรื่องยาวแบบในคลังไหม (ไม่ใช่ให้คะแนน)",
        "manga = เล่าเรื่องมังงะ/มังฮวา/นิยาย/อนิเมะ หรือสรุปซีรีส์/หนังแบบคลิปยาว (เข้าคลัง ดึงย้อนหลัง 500 คลิป) · "
        "other = เพลง/กล่อมนอน/ไลฟ์ย้อนหลัง/พอดแคสต์/ความรู้/เกม ฯลฯ · unsure = ไม่แน่ใจ (= ไม่เข้าคลัง)",
        'ตอบ JSON {"UC…": ["manga", "เหตุผลสั้นๆ"], "UC…2": ["other", "เพลงกล่อมนอน"]} '
        "→ python ingest.py channel-verdicts <file>", "", *lines, ""]), encoding="utf-8")
    return out, len(rows)


def import_channel_verdicts(con, m: dict) -> dict[str, int]:
    """{"channel_id": ["manga"|"other"|"unsure", note?]}. manga -> copied into `channels` as a
    subscription channel (the next update run pulls its newest 500 clips); the rest stay out."""
    n = dict.fromkeys(CHANNEL_VERDICTS, 0)
    for cid, val in m.items():
        verdict, note = (val, None) if isinstance(val, str) else (val[0], val[1] if len(val) > 1 else None)
        if verdict not in n:
            raise ValueError(f"{cid}: ผลต้องเป็น manga/other/unsure ไม่ใช่ {verdict}")
        r = con.execute("SELECT viewer_id, sample FROM sub_watch WHERE channel_id = ? AND status = 'review' "
                        "ORDER BY first_seen_at DESC", (cid,)).fetchone()
        if r is None:
            raise ValueError(f"{cid}: ไม่อยู่ในรายการช่องที่รอตัดสิน")
        con.execute("UPDATE sub_watch SET status = ?, note = ?, checked_at = ? WHERE viewer_id = ? AND channel_id = ?",
                    (verdict, note, db.now_iso(), r["viewer_id"], cid))
        if verdict == "manga":
            db.upsert_channel(con, json.loads(r["sample"])["row"])
            con.execute("UPDATE channels SET origin = 'subscription', subscribed = 1 WHERE channel_id = ?", (cid,))
        n[verdict] += 1
    con.commit()
    return n


SYNC_URL = "https://yt-library-status.ytlib-20155.workers.dev/status"


def fetch_remote_status() -> dict:
    """Statuses the website saved to its Cloudflare Worker (public read)."""
    import urllib.request
    req = urllib.request.Request(SYNC_URL, headers={"User-Agent": "yt-library-sync/1.0"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))


def import_status(con, m: dict) -> tuple[int, int, int]:
    """{"video_id": status} or the website's {"items": {id: {"s": status|null, "t": ms}}} -> user_status.
    Returns (set, cleared, skipped)."""
    if "items" in m:
        m = {k: v.get("s") for k, v in m["items"].items()}
    known = {r["video_id"] for r in con.execute("SELECT video_id FROM videos")}
    ok = {k: v for k, v in m.items() if k in known and v in ("watched", "interested", "not_interested")}
    for vid, st in ok.items():
        db.set_status(con, vid, st)
    cleared = [k for k, v in m.items() if v is None and k in known]
    for vid in cleared:
        db.set_status(con, vid, None)
    return len(ok), len(cleared), len(m) - len(ok) - len(cleared)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("video"); s.add_argument("url")
    s = sub.add_parser("channel"); s.add_argument("url")
    s.add_argument("--max-videos", type=int, default=5000)
    s.add_argument("--recheck-comments", action="store_true")
    s.add_argument("--no-comments", action="store_true")
    sub.add_parser("comments")
    s = sub.add_parser("refresh"); s.add_argument("--status", default="interested,watched")
    s.add_argument("--all", action="store_true")
    s.add_argument("--library", action="store_true")
    s = sub.add_parser("import-status"); s.add_argument("file", type=Path)
    sub.add_parser("pull-status")
    sub.add_parser("stats")
    s = sub.add_parser("export-scoring")
    s.add_argument("--channel"); s.add_argument("--limit", type=int); s.add_argument("--ids")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("ranked"); s.add_argument("--score", type=float); s.add_argument("--channel")
    s = sub.add_parser("import-scores"); s.add_argument("file", type=Path)
    s = sub.add_parser("set-series"); s.add_argument("file", type=Path)
    s = sub.add_parser("set-ties"); s.add_argument("file", type=Path)
    s = sub.add_parser("set-sets"); s.add_argument("file", type=Path)
    s = sub.add_parser("remove-set"); s.add_argument("set_id")
    s = sub.add_parser("add-part"); s.add_argument("set_id"); s.add_argument("video_id"); s.add_argument("label", nargs="?")
    s = sub.add_parser("not-part"); s.add_argument("video_id"); s.add_argument("target")
    s = sub.add_parser("review-parts"); s.add_argument("file", type=Path)
    s = sub.add_parser("set-finished"); s.add_argument("file", type=Path)
    s = sub.add_parser("finish-verdicts"); s.add_argument("file", type=Path)
    s = sub.add_parser("channel-verdicts"); s.add_argument("file", type=Path)
    sub.add_parser("screen-baseline")
    s = sub.add_parser("set-duplicate"); s.add_argument("video_id"); s.add_argument("of")
    s.add_argument("--clear", action="store_true")
    s = sub.add_parser("set-language"); s.add_argument("channel"); s.add_argument("language")
    sub.add_parser("quota")
    args = p.parse_args()

    con = db.connect()
    if args.cmd == "export-scoring":
        print(export_scoring(con, args.channel, args.limit, args.ids.split(",") if args.ids else None, args.all))
        return 0
    if args.cmd == "ranked":
        print_ranked(con, args.score, args.channel)
        return 0
    if args.cmd == "import-scores":
        print(f"นำเข้าคะแนน {import_scores(con, args.file)} คลิป")
        return 0
    if args.cmd == "set-ties":
        ranks = json.loads(args.file.read_text(encoding="utf-8"))
        db.set_tie_ranks(con, ranks)
        con.commit()
        print(f"ตั้งอันดับในกลุ่มคะแนนเท่ากัน {len(ranks)} คลิป")
        return 0
    if args.cmd == "set-series":
        groups = json.loads(args.file.read_text(encoding="utf-8"))
        for g in groups:
            db.set_series(con, g["series"], g["videos"])
        con.commit()
        print(f"จัดกลุ่ม {len(groups)} เรื่อง")
        return 0
    if args.cmd == "set-sets":
        groups = json.loads(args.file.read_text(encoding="utf-8"))
        try:
            for g in groups:
                sid = db.save_set(con, g["title"], g["parts"], g.get("note"), g.get("set_id"))
                hours = sum(p["duration_seconds"] or 0 for p in db.set_parts(con, sid) if p["counted"]) / 3600
                print(f"  {sid} {g['title']}: {len(g['parts'])} คลิป รวม {hours:.1f} ชม.")
        except ValueError as e:
            con.rollback()
            print(e, file=sys.stderr)
            return 1
        con.commit()
        print(f"บันทึกชุดตอน {len(groups)} ชุด")
        return 0
    if args.cmd == "add-part":
        try:
            db.append_set_part(con, args.set_id, args.video_id, args.label)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        con.commit()
        print(f"เพิ่ม {args.video_id} เข้าชุด {args.set_id} แล้ว (รอบหน้า update.py ดึงคอมเมนต์ให้)")
        return 0
    if args.cmd == "not-part":
        db.mark_not_part(con, args.video_id, args.target)
        con.commit()
        print(f"จำไว้แล้ว: {args.video_id} ไม่ใช่ตอนของ {args.target} (จะไม่ถูกเสนออีก)")
        return 0
    if args.cmd == "review-parts":
        try:
            n = review_parts(con, json.loads(args.file.read_text(encoding="utf-8")))
        except ValueError as e:
            con.rollback()
            print(e, file=sys.stderr)
            return 1
        print(f"ตรวจตอนใหม่แล้ว {n} ชุด")
        return 0
    if args.cmd == "remove-set":
        db.remove_set(con, args.set_id)
        con.commit()
        print(f"ลบชุด {args.set_id} แล้ว (คลิปกลับไปเป็นคลิปเดี่ยว)")
        return 0
    if args.cmd == "set-finished":
        m = json.loads(args.file.read_text(encoding="utf-8"))
        for vid, it in m.items():
            db.set_finished(con, vid, it.get("finished"), it.get("note"))
        con.commit()
        print(f"ตั้งป้ายจบแล้ว/ยังไม่จบ {len(m)} เรื่อง")
        return 0
    if args.cmd == "finish-verdicts":
        n = import_finish_verdicts(con, json.loads(args.file.read_text(encoding="utf-8")))
        print(f"บันทึกผลตรวจเรื่องจบ {sum(n.values())} คลิป: " + " · ".join(f"{k} {v}" for k, v in n.items()))
        return 0
    if args.cmd == "channel-verdicts":
        n = import_channel_verdicts(con, json.loads(args.file.read_text(encoding="utf-8")))
        print(f"บันทึกผลตรวจช่อง {sum(n.values())} ช่อง: " + " · ".join(f"{k} {v}" for k, v in n.items())
              + (" — ช่อง manga จะดึงคลิปในรอบ `python update.py` ถัดไป" if n["manga"] else ""))
        return 0
    if args.cmd == "screen-baseline":
        # one-off: also screen the channels the viewing account already followed when it was first seen
        cur = con.execute("UPDATE sub_watch SET status = 'pending' WHERE status = 'baseline' AND channel_id != '-'")
        con.commit()
        print(f"ช่องเดิมของบัญชีดู {cur.rowcount} ช่อง จะถูกตรวจในรอบอัปเดตถัดไป (รอบละไม่เกิน 200 ช่อง ช่องละ 2 units)")
        return 0
    if args.cmd in ("import-status", "pull-status"):
        m = fetch_remote_status() if args.cmd == "pull-status" else json.loads(args.file.read_text(encoding="utf-8"))
        n_set, n_clear, n_skip = import_status(con, m)
        print(f"นำเข้าสถานะ {n_set} คลิป · ล้างสถานะ {n_clear} คลิป (ข้าม {n_skip})")
        return 0
    if args.cmd == "set-duplicate":
        for vid in (args.video_id, args.of):
            if not con.execute("SELECT 1 FROM videos WHERE video_id = ?", (vid,)).fetchone():
                print(f"ไม่พบคลิป {vid}", file=sys.stderr)
                return 1
        con.execute("UPDATE videos SET manual_duplicate_of = ? WHERE video_id = ?",
                    (None if args.clear else args.of, args.video_id))
        mark_duplicates(con)
        print(f"{args.video_id} {'ไม่ถือเป็นคลิปซ้ำแล้ว' if args.clear else 'เป็นคลิปซ้ำของ ' + args.of}")
        return 0
    if args.cmd == "set-language":
        if args.language != "auto" and args.language not in db.LANGUAGE_LABELS:
            print(f"ภาษาต้องเป็น {', '.join(db.LANGUAGE_LABELS)} หรือ auto", file=sys.stderr)
            return 1
        cur = con.execute("UPDATE channels SET language = ? WHERE channel_id = ? OR title = ?",
                          (None if args.language == "auto" else args.language, args.channel, args.channel))
        con.commit()
        if not cur.rowcount:
            print(f"ไม่พบช่อง {args.channel}", file=sys.stderr)
            return 1
        langs = db.channel_languages(con)
        for r in con.execute("SELECT channel_id, title FROM channels WHERE channel_id = ? OR title = ?",
                             (args.channel, args.channel)):
            print(f"{r['title']}: {db.LANGUAGE_LABELS.get(langs[r['channel_id']], langs[r['channel_id']])}")
        return 0
    if args.cmd == "stats":
        print_stats(con)
        return 0
    if args.cmd == "quota":
        print(f"วันนี้ (เวลา Pacific) ใช้ไป {db.quota_today(con)} / 10,000 units")
        return 0

    key = load_api_key()
    if not key:
        print("ไม่พบ YOUTUBE_API_KEY (ใส่ใน .streamlit/secrets.toml)", file=sys.stderr)
        return 2
    yt = yt_api.build_client(key)
    try:
        if args.cmd == "video":
            ingest_video(con, yt, args.url)
        elif args.cmd == "channel":
            ingest_channel(con, yt, args.url, args.max_videos, args.recheck_comments, not args.no_comments)
        elif args.cmd == "comments":
            ids = _missing_comment_ids(con)
            print(f"คลิปเข้าเกณฑ์ที่ยังไม่มีคอมเมนต์: {len(ids)}")
            _fetch_comments_into(con, yt, ids, print)
        elif args.cmd == "refresh":
            refresh_stats(con, yt, args.status.split(","), all_videos=args.all, library_only=args.library)
    except HttpError as e:
        print(yt_api.error_message_th(e), file=sys.stderr)
        return 1
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        flush_quota(con)
        print(f"ใช้โควตารอบนี้ {yt_api.units_used} units | วันนี้รวม {db.quota_today(con)} / 10,000")
    return 0


if __name__ == "__main__":
    sys.exit(main())
