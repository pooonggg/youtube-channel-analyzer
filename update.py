"""One-command library update — every step is rule-based; Claude only scores at the end.

  python update.py                     full run (see steps below), then Claude scores the pack
  python update.py --publish-only [-m "ข้อความ commit"]
                                       after importing scores: pull statuses, build site, test, commit, push
  python update.py --no-publish        full run without touching git (for testing)

Steps of a full run:
  0 preflight   API key, viewing-account id, lock file (no two runs at once), git state
  1 statuses    copy the website's watched/interested/not-interested clicks into the DB
  2 channels    the viewing account's public subscriptions + channels added by hand. A subscription that is
                not a library channel goes to sub_watch: on the first run for a viewer all of them are
                remembered as 'baseline' (ignored); later ones are 'pending' until screened
  3 new clips   per channel, oldest-checked first; the quota left is checked before each channel
                (every FULL_SCAN_DAYS a channel's whole uploads list is walked, not only the newest page)
  4 views       refresh views of every clip (the view bar rises with a clip's age)
  4b screen     pending subscriptions: newest 50 clips (2 units) -> no clip of SCREEN_MIN_SECONDS = 'no_long',
                else data/to_score/<time>_channels.md for Claude (manga / other / unsure)
  5 duplicates  new episodes of a set already in the library are appended (any length / views) or listed;
                exact re-uploads are hidden; look-alike titles are listed for Claude to decide,
                and so are same-channel clips that look like parts of one story (ชุดตอน candidates)
  6 publish     build docs/index.html (new clips show as "รอคะแนน"), run tests, commit, push
  7 comments    only for eligible clips that have none yet; quota checked before each clip
  8 finish      finished stories of 4 h+ outside the library: a 1-unit comment sample per clip, code keeps
                only lines about an ending -> data/to_score/<time>_finish.md for Claude (done/open/unsure)
  8 pack        data/to_score/<time>_pack.md = scale examples + new clips' comments
  9 report      data/runs/latest.md (+ <time>.md/.log) — exit code 1 when something needs a look

A run that stops early (quota, network) is safe to re-run: channels are visited oldest-checked
first and a channel is only marked checked after its clips are saved, so nothing is skipped.
"""
from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from googleapiclient.errors import HttpError

import db
import ingest
import yt_api

ROOT = Path(__file__).parent
RUNS = ROOT / "data" / "runs"
LOCK = RUNS / "update.lock"
QUOTA_RESERVE = 500            # never plan to spend the last 500 units of the day
NEW_CHANNEL_MAX_VIDEOS = 500   # first visit of a channel: newest 500 clips (~20 units)
LOCK_STALE_SECONDS = 6 * 3600
FULL_SCAN_DAYS = 30            # walk a channel's whole uploads list once a month (~1 unit per 50 clips)
FINISH_SAMPLE_PER_RUN = 1000   # finish check: at most this many 1-unit comment samples per run
SCREEN_MIN_SECONDS = 3600      # a new subscription is shown to Claude only if one of its newest 50 clips is 1 h+
SCREEN_PER_RUN = 200           # at most this many new subscriptions looked at per run (2 units each)
SCREEN_RECHECK_DAYS = 30       # 'no_long' channels are looked at again after this many days


class QuotaLow(Exception):
    pass


class Run:
    def __init__(self) -> None:
        self.started = datetime.now(timezone.utc)
        self.stamp = self.started.astimezone().strftime("%Y%m%d_%H%M%S")
        self.log_lines: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []
        self.sections: list[tuple[str, list[str]]] = []
        self.pack: Path | None = None
        self.finish_pack: Path | None = None
        self.channel_pack: Path | None = None

    def log(self, msg: str) -> None:
        print(msg, flush=True)
        self.log_lines.append(msg)

    def warn(self, msg: str) -> None:
        self.log("⚠️ " + msg)
        self.warnings.append(msg)

    def error(self, msg: str) -> None:
        self.log("❌ " + msg)
        self.errors.append(msg)

    def section(self, title: str, lines: list[str]) -> None:
        self.sections.append((title, lines))

    def write(self, con) -> Path:
        RUNS.mkdir(parents=True, exist_ok=True)
        status = "error" if self.errors else ("warning" if self.warnings else "ok")
        head = {"ok": "✅ เรียบร้อย ไม่มีปัญหา", "warning": "⚠️ เสร็จแต่มีคำเตือน",
                "error": "❌ มีข้อผิดพลาด ต้องตรวจสอบ"}[status]
        md = [f"# รายงานอัปเดตคลังคลิป {self.started.astimezone():%Y-%m-%d %H:%M}", "",
              f"**สถานะ:** {head}", "",
              f"**โควตา YouTube วันนี้ (เวลา Pacific):** ใช้ไป {db.quota_today(con):,} / {db.DAILY_QUOTA:,} units "
              f"(รอบนี้ {yt_api.units_used} units)", ""]
        if self.errors:
            md += ["## ข้อผิดพลาด", *[f"- {e}" for e in self.errors], ""]
        if self.warnings:
            md += ["## คำเตือน", *[f"- {w}" for w in self.warnings], ""]
        for title, lines in self.sections:
            md += [f"## {title}", *(lines or ["- ไม่มี"]), ""]
        if self.channel_pack:
            md += ["## ช่องที่ติดตามใหม่ รอตัดสินว่าเป็นช่องมังงะไหม",
                   f"- อ่าน `{self.channel_pack.relative_to(ROOT).as_posix()}` ตอบ manga/other/unsure → "
                   "`python ingest.py channel-verdicts <file>` (ช่อง manga จะดึงคลิปในรอบอัปเดตถัดไป)", ""]
        if self.finish_pack:
            md += ["## ตรวจเรื่องจบ (ทำก่อนให้คะแนน)",
                   f"- อ่าน `{self.finish_pack.relative_to(ROOT).as_posix()}` (บรรทัดสั้นๆ) ตอบ done/open/unsure → "
                   "`python ingest.py finish-verdicts <file>` → `python ingest.py export-scoring` ให้คะแนนเรื่องที่จบ", ""]
        if self.pack:
            md += ["## ขั้นถัดไปสำหรับ Claude", f"- อ่าน `{self.pack.relative_to(ROOT).as_posix()}` แล้วให้คะแนนตามเกณฑ์ใน AGENTS.md",
                   "- `python ingest.py import-scores data/scores/<ไฟล์>.json` → จัดคะแนนเท่ากัน/ซีรีส์ → "
                   "`python update.py --publish-only`", ""]
        text = "\n".join(md)
        out = RUNS / f"{self.stamp}.md"
        out.write_text(text, encoding="utf-8")
        (RUNS / "latest.md").write_text(text, encoding="utf-8")
        (RUNS / f"{self.stamp}.log").write_text("\n".join(self.log_lines), encoding="utf-8")
        (RUNS / "latest.json").write_text(json.dumps({
            "status": status, "started": self.started.isoformat(timespec="seconds"),
            "errors": self.errors, "warnings": self.warnings, "units": yt_api.units_used,
            "pack": self.pack.relative_to(ROOT).as_posix() if self.pack else None,
            "finish_pack": self.finish_pack.relative_to(ROOT).as_posix() if self.finish_pack else None,
            "channel_pack": self.channel_pack.relative_to(ROOT).as_posix() if self.channel_pack else None,
            "report": out.relative_to(ROOT).as_posix()}, ensure_ascii=False, indent=1), encoding="utf-8")
        return out


# ---------------------------------------------------------------- helpers

def load_secret(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    secrets = ROOT / ".streamlit" / "secrets.toml"
    if secrets.exists():
        import tomllib
        return str(tomllib.loads(secrets.read_text(encoding="utf-8")).get(name, ""))
    return ""


def ensure_budget(con, need: int, what: str) -> None:
    """Stop before starting `what` when the day's quota (minus the reserve) cannot cover it."""
    ingest.flush_quota(con)
    left = db.quota_left(con) - QUOTA_RESERVE
    if left < need:
        raise QuotaLow(f"โควตาเหลือ ~{max(left, 0)} units (กันสำรอง {QUOTA_RESERVE}) ไม่พอสำหรับ{what} "
                       f"(ประมาณ {need} units) — หยุดไว้ก่อน รอบหน้าจะทำต่อจากตรงนี้")


def quota_note(con) -> str:
    ingest.flush_quota(con)
    return f"ใช้โควตารอบนี้ {yt_api.units_used} · เหลือวันนี้ ~{db.quota_left(con):,}"


def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} ล้มเหลว: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def eligible_ids(con) -> set[str]:
    return {r["video_id"] for r in con.execute(f"SELECT v.video_id FROM videos v WHERE {db.ELIGIBLE_SQL}")}


def acquire_lock(run: Run) -> bool:
    RUNS.mkdir(parents=True, exist_ok=True)
    if LOCK.exists():
        try:
            info = json.loads(LOCK.read_text(encoding="utf-8"))
        except Exception:
            info = {}
        alive = False
        try:
            import psutil
            alive = psutil.pid_exists(int(info.get("pid", -1)))
        except Exception:
            alive = time.time() - LOCK.stat().st_mtime < LOCK_STALE_SECONDS
        if alive:
            run.error(f"มีการอัปเดตอีกรอบกำลังทำงานอยู่ (pid {info.get('pid')} เริ่ม {info.get('started')}) — "
                      f"รอให้จบก่อน ถ้าแน่ใจว่าไม่มีแล้วให้ลบ {LOCK.relative_to(ROOT).as_posix()}")
            return False
        run.warn("พบไฟล์ล็อกค้างจากรอบก่อนที่จบไม่ปกติ — ลบทิ้งแล้วทำต่อ")
    LOCK.write_text(json.dumps({"pid": os.getpid(), "started": run.started.isoformat(timespec="seconds")}),
                    encoding="utf-8")
    return True


# ---------------------------------------------------------------- steps

def step_pull_status(con, run: Run) -> bool:
    try:
        n_set, n_clear, _ = ingest.import_status(con, ingest.fetch_remote_status())
        run.log(f"[1] สถานะจากเว็บ: ตั้ง {n_set} คลิป · ล้าง {n_clear} คลิป")
        return True
    except Exception as e:  # network / worker down — the site baseline would be stale, so do not publish
        run.warn(f"ดึงสถานะจากเว็บไม่ได้ ({e}) — รอบนี้จะไม่ publish เว็บ เพื่อไม่ให้สถานะเก่าทับของใหม่")
        return False


def step_channels(con, yt, run: Run) -> tuple[str, set[str]] | None:
    """Returns (viewer id, its current subscriptions) when the list could be read, else None."""
    viewer = load_secret("VIEWER_CHANNEL_ID")
    lines: list[str] = []
    result = None
    if not viewer:
        run.warn("ไม่พบ VIEWER_CHANNEL_ID ใน .streamlit/secrets.toml — ใช้เฉพาะช่องที่มีอยู่แล้ว")
    else:
        try:
            ensure_budget(con, 30, "ดึงรายชื่อช่องที่ติดตาม")
            subs = yt_api.fetch_subscriptions(yt, viewer)
        except HttpError as e:
            reason = yt_api.error_reason(e)
            if reason == "quotaExceeded":
                raise
            run.warn(f"ดึงรายชื่อช่องที่ติดตามไม่ได้: {yt_api.ERROR_TH.get(reason, reason)} — ใช้รายชื่อชุดล่าสุดที่เคยดึงไว้")
            subs = None
        if subs is not None:
            sub_ids = {s["channel_id"] for s in subs}
            titles = {s["channel_id"]: s["title"] for s in subs}
            known = {r["channel_id"]: r for r in con.execute("SELECT channel_id, title, origin, subscribed FROM channels")}
            con.execute(f"UPDATE channels SET subscribed = CASE WHEN channel_id IN ({','.join('?' * len(sub_ids)) or 'NULL'}) "
                        "THEN 1 ELSE 0 END", list(sub_ids))
            for cid, r in known.items():
                if r["subscribed"] == 1 and cid not in sub_ids:
                    note = "เลิกดึงคลิปใหม่ คะแนนเดิมยังอยู่" if r["origin"] == "subscription" else "ยังดึงต่อเพราะเป็นช่องที่เพิ่มเอง"
                    lines.append(f"- ➖ เลิกติดตาม: {r['title']} ({note})")
            lines += watch_new_subscriptions(con, viewer, sub_ids - set(known), titles)
            con.commit()
            run.log(f"[2] ช่องที่บัญชีดูติดตาม {len(sub_ids)} ช่อง · {quota_note(con)}")
            result = (viewer, sub_ids)
    n = con.execute(f"SELECT COUNT(*) FROM channels c WHERE {db.TRACKED_CHANNELS_SQL}").fetchone()[0]
    lines.append(f"- ช่องที่ดึงคลิปใหม่รอบนี้: {n} ช่อง (ช่องในคลัง)")
    run.section("ช่อง", lines)
    return result


def watch_new_subscriptions(con, viewer: str, outside: set[str], titles: dict[str, str]) -> list[str]:
    """Subscriptions that are not library channels. First run for this viewer: remember them all as
    'baseline' (never screened — user 2026-11-27: count only channels followed from now on).
    Later: new ones become 'pending' for step_screen."""
    seen = {r[0] for r in con.execute("SELECT channel_id FROM sub_watch WHERE viewer_id = ?", (viewer,))}
    first = not seen
    fresh = sorted(outside - seen)
    rows = [(viewer, c, titles.get(c), "baseline" if first else "pending", db.now_iso()) for c in fresh]
    if first and not rows:
        rows = [(viewer, "-", "(จุดเริ่มนับ)", "baseline", db.now_iso())]   # so the next run is not "first" again
    con.executemany("INSERT INTO sub_watch (viewer_id, channel_id, title, status, first_seen_at) VALUES (?, ?, ?, ?, ?)",
                    rows)
    if first:
        return [f"- 📌 บัญชีดูนี้ตรวจครั้งแรก: จำช่องที่ติดตามอยู่แล้ว {len(fresh)} ช่องไว้ ไม่นำเข้าคลัง "
                "(ต่อไปนับเฉพาะช่องที่ติดตามหลังจากนี้)"]
    return [f"- ➕ ติดตามใหม่ รอตรวจว่าเป็นช่องมังงะไหม: {titles.get(c) or c}" for c in fresh]


def step_screen(con, yt, run: Run, viewer: str, sub_ids: set[str]) -> None:
    """Cheap rule gate for new subscriptions, then a short sheet for Claude (see db.sub_watch)."""
    rows = [r for r in con.execute(f"""
        SELECT channel_id, title FROM sub_watch WHERE viewer_id = ?
          AND (status = 'pending' OR (status = 'no_long'
               AND julianday('now') - julianday(checked_at) > {SCREEN_RECHECK_DAYS}))
        ORDER BY first_seen_at""", (viewer,)) if r["channel_id"] in sub_ids][:SCREEN_PER_RUN]
    n_long = n_none = 0
    if rows:
        ensure_budget(con, math.ceil(len(rows) / 50), "ดูข้อมูลช่องที่ติดตามใหม่")
        chans = {ch["id"]: ch for ch in yt_api.fetch_channels(yt, [r["channel_id"] for r in rows])}
        for r in rows:
            cid, ch = r["channel_id"], chans.get(r["channel_id"])
            if ch is None:
                con.execute("UPDATE sub_watch SET status = 'other', note = 'ไม่พบช่อง (ปิดหรือถูกลบ)', checked_at = ? "
                            "WHERE viewer_id = ? AND channel_id = ?", (db.now_iso(), viewer, cid))
                continue
            ensure_budget(con, 2, f"ดูคลิปล่าสุดของช่อง {ch['snippet']['title']}")
            try:
                playlist = ch["contentDetails"]["relatedPlaylists"]["uploads"]
                vids = yt_api.fetch_videos(yt, yt_api.fetch_new_video_ids(yt, playlist, set(), 50))
            except HttpError as e:
                reason = yt_api.error_reason(e)
                if reason == "quotaExceeded":
                    raise
                run.warn(f"ตรวจช่อง {ch['snippet']['title']}: {yt_api.ERROR_TH.get(reason, reason)} — รอบหน้าลองใหม่")
                continue
            long_ = sorted((v for v in vids if (v["duration_seconds"] or 0) >= SCREEN_MIN_SECONDS),
                           key=lambda v: -(v["view_count"] or 0))
            if not long_:
                con.execute("UPDATE sub_watch SET status = 'no_long', checked_at = ?, title = ? "
                            "WHERE viewer_id = ? AND channel_id = ?", (db.now_iso(), ch["snippet"]["title"], viewer, cid))
                n_none += 1
                continue
            sample = {"row": {**ingest._channel_row(ch), "last_fetched_at": None},
                      "desc": " ".join((ch["snippet"].get("description") or "").split())[:150],
                      "n_recent": len(vids), "n_long": len(long_),
                      "clips": [[v["title"][:90], v["duration_seconds"], v["view_count"]] for v in long_[:8]]}
            con.execute("UPDATE sub_watch SET status = 'review', checked_at = ?, title = ?, sample = ? "
                        "WHERE viewer_id = ? AND channel_id = ?",
                        (db.now_iso(), ch["snippet"]["title"], json.dumps(sample, ensure_ascii=False), viewer, cid))
            n_long += 1
        con.commit()
        run.log(f"[4b] ตรวจช่องที่ติดตามใหม่ {len(rows)} ช่อง · มีคลิปยาว {n_long} · ไม่มีคลิปยาว {n_none} · {quota_note(con)}")
    run.channel_pack, n_review = ingest.export_channel_review(con)
    if rows or n_review:
        run.section("ช่องที่ติดตามใหม่", [f"- ตรวจรอบนี้ {len(rows)} ช่อง: ไม่มีคลิปยาว 1 ชม.+ {n_none} ช่อง (ไม่นำเข้า ตรวจใหม่ทุก "
                                         f"{SCREEN_RECHECK_DAYS} วัน) · รอ Claude ตัดสิน {n_review} ช่อง"])


def step_new_clips(con, yt, run: Run, new_channel_max: int) -> None:
    chans = con.execute(f"""SELECT c.channel_id, c.title, c.uploads_playlist, c.last_fetched_at,
                                   (SELECT COUNT(*) FROM videos v WHERE v.channel_id = c.channel_id) AS n,
                                   c.full_scan_at IS NULL OR julianday('now') - julianday(c.full_scan_at) > {FULL_SCAN_DAYS} AS due
                            FROM channels c WHERE {db.TRACKED_CHANNELS_SQL}
                            ORDER BY c.last_fetched_at IS NOT NULL, c.last_fetched_at""").fetchall()
    lines = []
    for i, ch in enumerate(chans, 1):
        first = ch["n"] == 0
        full = bool(ch["due"]) and not first
        cap = new_channel_max if first else 5000
        need = 2 * math.ceil(cap / 50) + 1 if first else (math.ceil(ch["n"] / 50) + 4 if full else 4)
        ensure_budget(con, need, f"ช่อง {ch['title']}")
        try:
            known = {r["video_id"] for r in con.execute("SELECT video_id FROM videos WHERE channel_id = ?",
                                                         (ch["channel_id"],))}
            playlist = ch["uploads_playlist"] or "UU" + ch["channel_id"][2:]
            new_ids = yt_api.fetch_new_video_ids(yt, playlist, known, cap, full=full)
            videos = yt_api.fetch_videos(yt, new_ids)
            db.upsert_videos(con, videos)
            con.execute("UPDATE channels SET last_fetched_at = ? WHERE channel_id = ?", (db.now_iso(), ch["channel_id"]))
            if full or first:
                con.execute("UPDATE channels SET full_scan_at = ? WHERE channel_id = ?", (db.now_iso(), ch["channel_id"]))
            con.commit()
        except HttpError as e:
            reason = yt_api.error_reason(e)
            if reason == "quotaExceeded":
                raise
            run.warn(f"ช่อง {ch['title']}: {yt_api.ERROR_TH.get(reason, reason)} — ข้ามช่องนี้ รอบหน้าลองใหม่")
            continue
        long_ = sum(1 for v in videos if (v["duration_seconds"] or 0) > db.MIN_DURATION_SECONDS)
        msg = f"{ch['title']}: คลิปใหม่ {len(videos)} (ยาวเกิน 10 ชม. {long_})" + (" · สแกนทั้งช่อง" if full else "")
        if first and len(new_ids) >= cap:
            msg += f" — ช่องใหม่ ดึงย้อนหลังแค่ {cap} คลิปล่าสุด"
        if len(videos) < len(new_ids):
            msg += f" · ข้าม {len(new_ids) - len(videos)} คลิป private/ถูกลบ"
        run.log(f"[3] {i}/{len(chans)} {msg} · {quota_note(con)}")
        if videos:
            lines.append("- " + msg)
    run.section("คลิปใหม่จากแต่ละช่อง", lines)


def step_refresh(con, yt, run: Run) -> None:
    n = con.execute(f"""SELECT COUNT(*) FROM videos WHERE duplicate_of IS NULL
                          AND (gone_at IS NULL OR stats_updated_at IS NULL
                               OR julianday('now') - julianday(stats_updated_at) >= {ingest.SMART_REFRESH_GONE_DAYS})
                          AND (duration_seconds >= {db.MIN_DURATION_SECONDS}
                               OR video_id IN (SELECT video_id FROM set_parts)
                               OR video_id IN (SELECT video_id FROM user_status)
                               OR video_id IN (SELECT video_id FROM finish_checks WHERE verdict = 'done'))""").fetchone()[0]
    ensure_budget(con, math.ceil(n / 50) + 1, "อัปเดตยอดวิว")
    ingest.refresh_stats(con, yt, [], log=lambda m: run.log("[4] " + m), all_videos=True, smart=True)


_GENERIC = re.compile(r"พากย์ไทย|พากย์|ซับไทย|มังงะ|มังฮวา|มังฮัว|การ์ตูน|อนิเมะ|อนิเม|นิยาย|ตอนที่|ตอน|ภาค|ซีซั่?น|"
                      r"season|ss|ep|จบ|รวม|ชั่วโมง|ชม|คลิปยาว|ดูยาว|ฟังยาว|ยาวๆ|ล่าสุด|ใหม่|สปอย|สรุป|เล่าเรื่อง|"
                      r"full|movie|\d+", re.I)


def norm_title(title: str) -> str:
    return "".join(ch for ch in _GENERIC.sub(" ", title.lower()) if ch.isalnum())


def look_alikes(con, max_per_clip: int = 3) -> list[str]:
    """Rule-based candidates only — nothing is hidden here. Pairs each unscored eligible clip with
    eligible clips whose cleaned titles are similar: near-equal duration = likely re-upload,
    otherwise maybe the same story (series)."""
    rows = con.execute(f"""SELECT v.video_id, v.title, v.duration_seconds, c.title AS ch, s.score, s.series
                           FROM videos v JOIN channels c USING (channel_id) LEFT JOIN scores s USING (video_id)
                           WHERE {db.ELIGIBLE_SQL}""").fetchall()
    normed = [(r, norm_title(r["title"])) for r in rows]
    out, seen = [], set()
    for r, a in normed:
        if r["score"] is not None or len(a) < 6:
            continue
        cands = []
        for w, b in normed:
            if w["video_id"] == r["video_id"] or len(b) < 6 or frozenset((r["video_id"], w["video_id"])) in seen:
                continue
            sm = difflib.SequenceMatcher(None, a, b)
            if sm.real_quick_ratio() < 0.6 or sm.quick_ratio() < 0.6:
                continue
            ratio = sm.ratio()
            if ratio >= 0.6:
                cands.append((ratio, w))
        for ratio, w in sorted(cands, key=lambda x: -x[0])[:max_per_clip]:
            seen.add(frozenset((r["video_id"], w["video_id"])))
            d1, d2 = r["duration_seconds"] or 0, w["duration_seconds"] or 0
            same_len = abs(d1 - d2) <= 0.02 * max(d1, d2)
            kind = "อาจเป็นคลิปเดิมลงซ้ำ" if ratio >= 0.8 and same_len else "อาจเป็นเรื่องเดียวกัน"
            other = f"คะแนน {w['score']:.0f}" + (f", ซีรีส์ {w['series']}" if w["series"] else "") if w["score"] is not None else "ยังไม่มีคะแนน"
            out.append(f"- {kind} ({ratio:.0%}): `{r['video_id']}` {r['title'][:50]} ({r['ch']}, {d1 / 3600:.1f}h) "
                       f"↔ `{w['video_id']}` {w['title'][:50]} ({w['ch']}, {d2 / 3600:.1f}h, {other})")
    return out


# Episode / season numbers in a title -> (kind, first, last). "ดูรวดเดียว 3 ซีซัน" / "รวม 5 ซีซั่น" = seasons 1..N.
_RANGE = re.compile(r"(?P<k>ตอนที่|ตอน|ep\.?|ss|ซีซั่?น|season|ภาค|part|พาร์ท)\s*(?P<a>\d+)(?:\s*(?:[-–~～]|ถึง)\s*(?P<b>\d+))?", re.I)
_ALL_SEASONS = re.compile(r"(?:รวดเดียว|รวม)\s*(?P<n>\d+)\s*(?:ซีซั่?น|ss|season|ภาค)", re.I)
_SEASON_WORDS = ("ss", "ซีซัน", "ซีซั่น", "season", "ภาค")
_MARKS = re.compile(r"(?:ตอนที่|ตอน|ep\.?|ss|ซีซั่?น|season|ภาค|part|พาร์ท)\s*\d+(?:\s*(?:[-–~～]|ถึง)\s*\d+)?|"
                    r"(?:รวดเดียว|รวม)\s*\d+\s*(?:ซีซั่?น|ss|season|ภาค)|\(?\d+\s*/\s*\d+\)?|\|.*$|by .*$", re.I)


def episode_range(title: str) -> tuple[str, int, int] | None:
    m = _ALL_SEASONS.search(title)
    if m:
        return ("season", 1, int(m["n"]))
    m = _RANGE.search(title)
    if not m:
        return None
    kind = "season" if m["k"].lower().rstrip(".") in _SEASON_WORDS else "episode"
    a = int(m["a"]); b = int(m["b"] or a)
    return (kind, min(a, b), max(a, b))


def story_base(title: str) -> str:
    """Title with episode/season markers and channel taglines removed, for comparing parts of one story."""
    return norm_title(_MARKS.sub(" ", title))


def candidate_groups(con, min_ratio: float = 0.8) -> list[list]:
    """Same-channel ungrouped clips (>=30 min) whose cleaned titles match (>= min_ratio) or link to
    each other within SET_MAX_GAP_DAYS. Returns groups of >=2 clips in upload order."""
    rows = con.execute(f"""SELECT v.video_id, v.channel_id, v.title, v.published_at, v.duration_seconds, v.view_count,
                                  v.description, v.stats_updated_at, c.title AS ch, ({db.SINGLE_ELIGIBLE_SQL}) AS el
                           FROM videos v JOIN channels c USING (channel_id)
                           WHERE {db.TRACKED_CHANNELS_SQL} AND v.duplicate_of IS NULL AND v.gone_at IS NULL
                             AND v.duration_seconds >= 1800
                             AND v.video_id NOT IN (SELECT video_id FROM set_parts)
                           ORDER BY v.channel_id, v.published_at""").fetchall()
    by_ch: dict[str, list] = {}
    for r in rows:
        by_ch.setdefault(r["channel_id"], []).append(r)
    out = []
    for lst in by_ch.values():
        bases = [story_base(r["title"]) for r in lst]
        parent = list(range(len(lst)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                if (_ts(lst[j]["published_at"]) - _ts(lst[i]["published_at"])).days > db.SET_MAX_GAP_DAYS:
                    break
                linked = lst[j]["video_id"] in (lst[i]["description"] or "") or lst[i]["video_id"] in (lst[j]["description"] or "")
                if not linked and (len(bases[i]) < 8 or len(bases[j]) < 8):
                    continue
                if linked or difflib.SequenceMatcher(None, bases[i], bases[j]).ratio() >= min_ratio:
                    parent[find(j)] = find(i)
        groups: dict[int, list] = {}
        for i in range(len(lst)):
            groups.setdefault(find(i), []).append(lst[i])
        out.extend(g for g in groups.values() if len(g) >= 2)
    return out


def refresh_candidate_groups(con, yt, run: Run) -> None:
    """Short clips (<10 h) are skipped by smart refresh while standalone; when a later part pushes a
    multi-part story over 10 h and its stored views still look too low, refresh only those parts now."""
    now = datetime.now(timezone.utc)
    age = lambda r: (now - _ts(r["published_at"])).total_seconds() / 86400
    stale_ids: list[str] = []
    seen: set[str] = set()
    for g in candidate_groups(con):
        if sum(r["duration_seconds"] for r in g) <= db.MIN_DURATION_SECONDS:
            continue
        if any((r["view_count"] or 0) > db.required_views(age(r)) for r in g):
            continue
        for r in g:
            if r["video_id"] in seen:
                continue
            updated = r["stats_updated_at"]
            if updated is None or (now - _ts(updated)).total_seconds() >= 12 * 3600:
                seen.add(r["video_id"])
                stale_ids.append(r["video_id"])
    if not stale_ids:
        return
    ensure_budget(con, math.ceil(len(stale_ids) / 50), "อัปเดตยอดวิวชุดตอนที่อาจเข้าเกณฑ์")
    rows, gone = ingest._refresh_video_ids(con, yt, stale_ids)
    run.log(f"[4c] อัปเดตยอดวิวคลิปสั้นที่อาจรวมชุด >10 ชม. {len(rows)} คลิป"
            + (f" (หาย {len(gone)})" if gone else "") + f" · {quota_note(con)}")


def set_candidates(con, min_ratio: float = 0.8) -> list[str]:
    """Rule-based only — nothing is grouped here. Same channel, cleaned titles nearly the same
    (>= min_ratio, the user's rule 2026-11-12: unsure = separate stories), each clip within
    db.SET_MAX_GAP_DAYS of the previous one, and together long enough + watched enough to qualify
    (or >=4 h and confirmed finished)."""
    done_ids = {r[0] for r in con.execute("SELECT video_id FROM finish_checks WHERE verdict = 'done'")}
    now = datetime.now(timezone.utc)
    age = lambda r: (now - _ts(r["published_at"])).total_seconds() / 86400
    out = []
    for g in candidate_groups(con, min_ratio):
        dur = sum(r["duration_seconds"] for r in g)
        views_ok = any((r["view_count"] or 0) > db.required_views(age(r)) for r in g)
        fin_ok = dur >= db.MIN_FINISHED_SECONDS and any(r["video_id"] in done_ids for r in g)
        if not ((dur > db.MIN_DURATION_SECONDS and views_ok) or fin_ok):
            continue
        fin_tag = " · จบแล้ว 4–10 ชม." if fin_ok and dur <= db.MIN_DURATION_SECONDS else ""
        out.append(f"- ช่อง {g[0]['ch']} · {len(g)} คลิป รวม {dur / 3600:.1f} ชม. (ก่อนตัดส่วนที่ทับ{fin_tag})")
        for r in g:
            rng = episode_range(r["title"])
            tag = f" [{rng[0]} {rng[1]}–{rng[2]}]" if rng else ""
            out.append(f"  - `{r['video_id']}` {r['published_at'][:10]} {r['duration_seconds'] / 3600:.1f}h "
                       f"{ingest._short(r['view_count'])} วิว{' (เข้าเกณฑ์เดี่ยวอยู่แล้ว)' if r['el'] else ''}{tag} | {r['title'][:80]}")
    return out


# New episodes of a story that is already in the library (user 2026-11-23): the new clip joins whatever
# its own length or views. Sure = same channel + title the same once episode marks are cut (>= 90%) +
# its episode number continues after the set's last one + uploaded after the newest part -> appended by code.
# Anything less sure (70-90%, no episode number, a compilation, a series of single clips) is only listed.
EXT_AUTO_RATIO = 0.9
EXT_MAYBE_RATIO = 0.7


def _ts(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _range_label(rng) -> str | None:
    if not rng:
        return None
    kind, a, b = rng
    return f"{'SS' if kind == 'season' else 'ตอน'} {a}" + (f"–{b}" if b != a else "")


def _live_parts(con, set_id: str) -> list:
    return [p for p in db.set_parts(con, set_id) if p["gone_at"] is None and p["duplicate_of"] is None]


def extend_sets(con) -> tuple[list[str], list[str]]:
    """(added, maybe) report lines. Appends sure new episodes to their set (db.append_set_part)."""
    rejected = {(r[0], r[1]) for r in con.execute("SELECT video_id, target FROM not_parts")}
    added, maybe = [], []
    for st in con.execute("SELECT set_id, channel_id, title FROM sets").fetchall():
        parts = _live_parts(con, st["set_id"])
        if not parts:
            continue
        first = min(p["published_at"] for p in parts)
        cands = con.execute("""SELECT video_id, title, published_at, duration_seconds, view_count, description
                               FROM videos WHERE channel_id = ? AND duplicate_of IS NULL AND gone_at IS NULL
                                 AND duration_seconds >= 1800 AND published_at > ?
                                 AND video_id NOT IN (SELECT video_id FROM set_parts)
                               ORDER BY published_at""", (st["channel_id"], first)).fetchall()
        for v in cands:
            if (v["video_id"], st["set_id"]) in rejected:
                continue
            last = max(_ts(p["published_at"]) for p in parts)
            if (_ts(v["published_at"]) - last).days > db.SET_MAX_GAP_DAYS:
                continue
            base = story_base(v["title"])
            linked = any(p["video_id"] in (v["description"] or "") for p in parts)
            ratio = max((difflib.SequenceMatcher(None, base, story_base(p["title"])).ratio() for p in parts), default=0)
            if not linked and (len(base) < 8 or ratio < EXT_MAYBE_RATIO):
                continue
            rng = episode_range(v["title"])
            ends = [r[2] for r in (episode_range(p["title"]) for p in parts) if r and rng and r[0] == rng[0]]
            continues = bool(rng and ends and rng[1] > max(ends) and _ts(v["published_at"]) >= last)
            info = (f"`{v['video_id']}` {v['published_at'][:10]} {v['duration_seconds'] / 3600:.1f}h "
                    f"{ingest._short(v['view_count'])} วิว | {v['title'][:70]}")
            if ratio >= EXT_AUTO_RATIO and continues:
                db.append_set_part(con, st["set_id"], v["video_id"], _range_label(rng))
                parts = _live_parts(con, st["set_id"])
                added.append(f"- ชุด «{st['title']}» (`{st['set_id']}`) + {info}")
            else:
                why = ("คำอธิบายคลิปลิงก์ถึงตอนเก่า" if linked else f"ชื่อคล้าย {ratio:.0%}") + (
                    "" if continues else " · เลขตอนไม่ได้ต่อจากตอนล่าสุด/ไม่มีเลขตอน")
                maybe.append(f"- ชุด «{st['title']}» (`{st['set_id']}`) ? {info} ({why})")
    con.commit()
    return added, maybe


def series_followups(con) -> list[str]:
    """Clips outside the library from the same channel as a clip of a series, uploaded after it, with a
    similar title — maybe the next part. Listed only; if it is, make a set with that clip (set-sets)."""
    rejected = {(r[0], r[1]) for r in con.execute("SELECT video_id, target FROM not_parts")}
    lib = {r[0] for r in con.execute(f"SELECT v.video_id FROM videos v WHERE {db.IN_LIBRARY_SQL}")}
    out = []
    members = con.execute("""SELECT s.series, v.video_id, v.channel_id, v.title, v.published_at FROM scores s
                             JOIN videos v USING (video_id) WHERE s.series IS NOT NULL
                               AND v.video_id NOT IN (SELECT video_id FROM set_parts)""").fetchall()
    for m in members:
        base = story_base(m["title"])
        if len(base) < 8:
            continue
        for v in con.execute("""SELECT video_id, title, published_at, duration_seconds, view_count FROM videos
                                WHERE channel_id = ? AND duplicate_of IS NULL AND gone_at IS NULL AND duration_seconds >= 1800
                                  AND published_at > ? AND video_id NOT IN (SELECT video_id FROM set_parts)""",
                             (m["channel_id"], m["published_at"])):
            if v["video_id"] in lib or (v["video_id"], m["series"]) in rejected:
                continue
            if (_ts(v["published_at"]) - _ts(m["published_at"])).days > db.SET_MAX_GAP_DAYS:
                continue
            ratio = difflib.SequenceMatcher(None, base, story_base(v["title"])).ratio()
            if ratio >= EXT_MAYBE_RATIO:
                out.append(f"- ซีรีส์ «{m['series']}» ต่อจาก `{m['video_id']}` ? `{v['video_id']}` {v['published_at'][:10]} "
                           f"{v['duration_seconds'] / 3600:.1f}h {ingest._short(v['view_count'])} วิว ชื่อคล้าย {ratio:.0%} | {v['title'][:70]}")
    return out


def step_duplicates(con, run: Run) -> list[str]:
    hidden = ingest.mark_duplicates(con)
    ext_added, ext_maybe = extend_sets(con)
    ext_maybe += series_followups(con)
    run.log(f"[5] ตอนใหม่ของเรื่องในคลัง: เพิ่มเข้าชุดเอง {len(ext_added)} คลิป · ให้ Claude ตัดสิน {len(ext_maybe)} คลิป")
    run.section("ตอนใหม่ที่เพิ่มเข้าชุดเดิมให้เอง (ไม่ต้องผ่านเกณฑ์ยาว/วิว)", ext_added)
    run.section("อาจเป็นตอนใหม่ของเรื่องในคลัง — ใช่ → `ingest.py add-part <set_id> <id>` "
                "(ซีรีส์: `set-sets` รวมกับคลิปเดิม) · ไม่ใช่ → `ingest.py not-part <id> <set_id|ชื่อซีรีส์>`", ext_maybe)
    alikes = look_alikes(con)
    cands = set_candidates(con)
    n_sets = sum(1 for l in cands if l.startswith("- "))
    run.log(f"[5] คลิปซ้ำแบบชื่อตรงกันทุกตัวอักษร (ซ่อนอัตโนมัติ) {hidden} คลิป · ชื่อคล้ายที่ต้องให้ Claude ตัดสิน {len(alikes)} คู่"
            f" · ชุดตอนที่น่าจะรวมได้ {n_sets} กลุ่ม")
    run.section("ชื่อคล้ายกัน (ระบบไม่ซ่อนเอง ให้ Claude ตัดสิน)", alikes)
    run.section("ชุดตอนที่น่าจะรวมได้ (ช่องเดียวกัน ชื่อแทบเหมือนกัน — Claude ยืนยันแล้ว `ingest.py set-sets`)", cands)
    alikes = alikes + ([""] + ["## อาจเป็นตอนใหม่ของเรื่องในคลัง (ใช่ → `ingest.py add-part <set_id> <id>` · "
                               "ไม่ใช่ → `ingest.py not-part <id> <set_id|ซีรีส์>` · ไม่แน่ใจ = ไม่ใช่)", *ext_maybe] if ext_maybe else [])
    return alikes + ([""] + ["## ชุดตอนที่น่าจะรวมได้ (ยืนยันแล้ว `ingest.py set-sets` ก่อนให้คะแนน · "
                             "ไม่แน่ใจ = ถือเป็นคนละเรื่อง)", *cands] if cands else [])


def step_publish(run: Run, message: str) -> None:
    import build_site
    try:
        build_site.main()
    except SystemExit as e:
        run.error(f"สร้างเว็บไม่ผ่าน: {e}")
        return
    t = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"], cwd=ROOT, capture_output=True,
                       text=True, encoding="utf-8")
    if t.returncode != 0:
        run.error("ชุดทดสอบไม่ผ่าน — ไม่ push เว็บ\n" + t.stdout[-1500:])
        return
    try:
        if git("rev-parse", "--abbrev-ref", "HEAD").strip() != "main":
            run.error("git ไม่ได้อยู่ที่ branch main — ไม่ push เว็บ")
            return
        paths = ["docs/index.html", "docs/.nojekyll"]
        if not git("status", "--porcelain", "--", *paths).strip():
            run.log("[6] เว็บไม่มีอะไรเปลี่ยน ไม่ต้อง push")
            return
        git("add", "--", *paths)
        git("commit", "-m", message, "--", *paths)
        git("push", "origin", "main")
        run.log(f"[6] push เว็บแล้ว: {message} (GitHub Pages อัปเดตใน ~1 นาที)")
    except RuntimeError as e:
        run.error(str(e))


def step_comments(con, yt, run: Run) -> None:
    rows = con.execute(f"""SELECT v.video_id, v.title, v.comment_count FROM videos v
                           WHERE {db.NEEDS_COMMENTS_SQL}
                           ORDER BY v.view_count DESC""").fetchall()
    run.log(f"[7] คลิปเข้าเกณฑ์ที่ยังไม่มีคอมเมนต์ {len(rows)} คลิป")
    for i, r in enumerate(rows, 1):
        ensure_budget(con, 2 * math.ceil((r["comment_count"] or 0) / 100) + 2, f"คอมเมนต์ของ {r['title'][:40]}")
        ingest._fetch_comments_into(con, yt, [r["video_id"]],
                                    lambda m: run.log(f"[7] {i}/{len(rows)} " + m.strip().split(": ", 1)[-1]))
    # Re-fetch comments for previously scored clips whose comment count grew past the re-review bar
    rescore_ids = db.rescore_candidates(con)
    if rescore_ids:
        part_ids = [r[0] for r in con.execute(
            f"""SELECT v.video_id FROM videos v WHERE v.gone_at IS NULL AND (
                  v.video_id IN ({','.join('?' * len(rescore_ids))})
                  OR v.video_id IN (SELECT video_id FROM set_parts WHERE set_id IN ({','.join('?' * len(rescore_ids))}))
                )""", rescore_ids + rescore_ids)]
        if part_ids:
            run.log(f"[7b] ดึงคอมเมนต์ใหม่สำหรับคลิปที่เติบโตเกินเกณฑ์รีวิวซ้ำ {len(rescore_ids)} เรื่อง ({len(part_ids)} คลิป)")
            for i, vid in enumerate(part_ids, 1):
                row = con.execute("SELECT title, comment_count FROM videos WHERE video_id = ?", (vid,)).fetchone()
                ensure_budget(con, 2 * math.ceil(((row["comment_count"] if row else 0) or 0) / 100) + 2,
                              f"รีเฟรชคอมเมนต์ {vid}")
                ingest._fetch_comments_into(con, yt, [vid],
                                            lambda m: run.log(f"[7b] {i}/{len(part_ids)} " + m.strip().split(": ", 1)[-1]))
    skipped = con.execute(f"""SELECT v.video_id, v.title, v.comments_status FROM videos v
                              LEFT JOIN scores s USING (video_id)
                              WHERE {db.ELIGIBLE_SQL} AND s.video_id IS NULL
                                AND v.comments_status IS NOT NULL AND v.comments_status != 'ok'""").fetchall()
    for r in skipped:
        run.warn(f"คลิป `{r['video_id']}` {r['title'][:50]} ดึงคอมเมนต์ไม่ได้ "
                 f"({yt_api.ERROR_TH.get(r['comments_status'], r['comments_status'])}) — ให้คะแนนจากสถิติอย่างเดียว")


def group_finish_candidates(con) -> tuple[list[str], dict[str, str]]:
    """Last part of a Thai 4-10 h multi-part group (whose individual parts can each be <4 h) that
    is old enough to have ending comments and hasn't been finish-checked yet."""
    langs = db.channel_languages(con)
    checks = {r["video_id"]: r for r in con.execute("SELECT video_id, verdict, checked_at FROM finish_checks")}
    now = datetime.now(timezone.utc)
    ids: list[str] = []
    notes: dict[str, str] = {}
    for g in candidate_groups(con):
        dur = sum(r["duration_seconds"] for r in g)
        if not (db.MIN_FINISHED_SECONDS <= dur <= db.MIN_DURATION_SECONDS):
            continue
        if langs.get(g[0]["channel_id"], "th") != "th":
            continue
        last = g[-1]
        if (now - _ts(last["published_at"])).days < db.FINISH_MIN_AGE_DAYS:
            continue
        fc = checks.get(last["video_id"])
        if fc and not (fc["verdict"] in ("nosignal", "unsure")
                       and (now - _ts(fc["checked_at"])).days >= db.FINISH_RECHECK_DAYS):
            continue
        notes[last["video_id"]] = f"[ชุด {len(g)} คลิป {dur / 3600:.1f}h: {', '.join(r['video_id'] for r in g)}]"
        if last["duration_seconds"] < db.MIN_FINISHED_SECONDS:
            ids.append(last["video_id"])
    return ids, notes


def step_finish(con, yt, run: Run) -> None:
    """Finished stories of 4 h+ (user 2026-11-12): a 1-unit comment sample per clip, code keeps only the
    lines about an ending, Claude judges those lines (finish pack). Each clip is judged once."""
    single = [r["video_id"] for r in db.finish_candidates(con)]
    grp_ids, group_notes = group_finish_candidates(con)
    cands = list(dict.fromkeys(single + grp_ids))
    need = [vid for vid in cands if con.execute(
        "SELECT 1 FROM videos v LEFT JOIN finish_checks f USING (video_id) WHERE v.video_id = ? "
        "AND (v.comments_fetched_at IS NULL OR f.video_id IS NOT NULL)", (vid,)).fetchone()]
    run.log(f"[8] ตรวจเรื่องจบ: คลิป 4 ชม.+ นอกคลังที่ยังไม่เคยตรวจ {len(cands)} คลิป (ต้องดึงคอมเมนต์ {len(need)})")
    got: list[str] = []
    if need:
        batch = need[:FINISH_SAMPLE_PER_RUN]
        try:
            stale = [r[0] for r in con.execute(
                f"SELECT video_id FROM videos WHERE video_id IN ({','.join('?' * len(batch))}) "
                "AND (stats_updated_at IS NULL OR julianday('now') - julianday(stats_updated_at) >= 1)", batch)]
            if stale:
                ensure_budget(con, math.ceil(len(stale) / 50), "อัปเดตยอดวิวคลิปตรวจเรื่องจบ")
                ingest._refresh_video_ids(con, yt, stale)
            ensure_budget(con, len(batch), "ตัวอย่างคอมเมนต์ตรวจเรื่องจบ")
            for i in range(0, len(batch), 50):
                chunk = batch[i:i + 50]
                ensure_budget(con, len(chunk), "ตัวอย่างคอมเมนต์ตรวจเรื่องจบ")
                ingest._fetch_comments_into(con, yt, chunk, lambda m: None, sample=True)
                got += chunk
        except (QuotaLow, HttpError) as e:
            run.warn(str(e) if isinstance(e, QuotaLow) else yt_api.error_message_th(e))
    ready = [vid for vid in cands if vid not in need or vid in got]
    lib = ingest.library_unchecked(con)
    run.finish_pack, n_read, n_none = ingest.finish_triage(con, ready, lib, group_notes=group_notes)
    run.section("ตรวจเรื่องจบ (4 ชม.+ ที่จบจริงเข้าคลังได้)", [
        f"- ดึงตัวอย่างคอมเมนต์ {len(got)} คลิป (คลิปละ 1 unit) · ไม่มีใครพูดถึงตอนจบ {n_none} คลิป (ตัดทิ้ง ไม่ต้องอ่าน)",
        f"- รอ Claude ตัดสิน {n_read} คลิป" + (f" → `{run.finish_pack.relative_to(ROOT).as_posix()}`" if run.finish_pack else ""),
        f"- เหลือรอดึงรอบหน้า {len(need) - len(got)} คลิป" if len(need) > len(got) else "- ไม่มีคลิปค้าง"])


def step_pack(con, run: Run, alikes: list[str]) -> None:
    review, n_sets = ingest.export_new_parts(con)
    if review:
        run.log(f"[8] ไฟล์ตรวจตอนใหม่ของชุดที่มีคะแนนแล้ว: {review.relative_to(ROOT).as_posix()} ({n_sets} ชุด)")
        run.section(f"ตอนใหม่รอตรวจ {n_sets} ชุด (อ่านเฉพาะคอมเมนต์ตอนใหม่ → `ingest.py review-parts <file>`)",
                    [f"- {review.relative_to(ROOT).as_posix()}"])
    ids = [r["video_id"] for r in con.execute(f"""
        SELECT v.video_id FROM videos v LEFT JOIN scores s USING (video_id)
        WHERE {db.ELIGIBLE_SQL} AND s.video_id IS NULL AND v.comments_fetched_at IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM set_parts p JOIN videos pv USING (video_id)
                          WHERE p.set_id = v.video_id AND pv.comments_fetched_at IS NULL AND pv.gone_at IS NULL)""")]
    waiting = con.execute(f"""SELECT COUNT(*) FROM videos v LEFT JOIN scores s USING (video_id)
                              WHERE {db.ELIGIBLE_SQL} AND s.video_id IS NULL""").fetchone()[0]
    if waiting > len(ids):
        run.warn(f"มี {waiting - len(ids)} คลิปที่รอคะแนนแต่ยังไม่มีคอมเมนต์ (โควตาไม่พอ) — รอบหน้าจะดึงต่อ")
    if not ids:
        run.log("[8] ไม่มีคลิปใหม่ที่ต้องให้คะแนน")
        run.section("คลิปรอคะแนน", [])
        return
    extra = (["## ชื่อคล้ายกัน (ตัดสินก่อนให้คะแนน: ลงซ้ำ → `ingest.py set-duplicate <id> <of>` · "
              "เรื่องเดียวกัน → ใส่ series ตอน import-scores)", *alikes, ""] if alikes else [])
    run.pack = ingest.export_scoring(con, ids=ids, with_calibration=True, extra=extra, tag="pack")
    lines = [f"- `{r['video_id']}` {r['title'][:70]} ({r['ch']}, views {ingest._short(r['view_count'])})"
             for r in con.execute(f"""SELECT v.video_id, v.title, v.view_count, c.title AS ch FROM videos v
                                      JOIN channels c USING (channel_id)
                                      WHERE v.video_id IN ({','.join('?' * len(ids))})
                                      ORDER BY v.view_count DESC""", ids)]
    run.section(f"คลิปรอคะแนน {len(ids)} คลิป (อยู่บนเว็บแล้วพร้อมป้าย ⏳ รอคะแนน)", lines)
    run.log(f"[8] ไฟล์ให้คะแนน: {run.pack.relative_to(ROOT).as_posix()} ({run.pack.stat().st_size // 1024} KB, {len(ids)} คลิป)")


def step_ai_score(con, run: Run) -> int:
    import gemini_scorer
    ready_new = gemini_scorer.ready_unscored_ids(con)
    rescore_ids = db.rescore_candidates(con)
    targets = list(dict.fromkeys(ready_new + rescore_ids))
    if not targets:
        run.log("[9] ไม่มีคลิปที่พร้อมให้คะแนน/รีวิวซ้ำด้วย Gemini")
        return 0
    try:
        results = gemini_scorer.score_units(con, targets, log=run.log)
    except Exception as e:
        run.warn(f"ให้คะแนนอัตโนมัติไม่สำเร็จ ({e}) — คลิปยังรอใน pack")
        return 0
    lines = []
    for r in results:
        old = f"{r['old_score']:.0f} → " if r["old_score"] is not None else ""
        sub = r["subscores"]
        lines.append(f"- `{r['video_id']}` **{old}{r['new_score']}** "
                     f"(เรื่อง {sub['story']} / จังหวะ {sub['pacing']} / {sub['defect']}) | {r['title'][:60]}")
    run.section(f"ให้คะแนนอัตโนมัติ (Gemini {gemini_scorer.RUBRIC_VERSION}) {len(results)} เรื่อง", lines)
    return len(results)


# ---------------------------------------------------------------- main

def full_run(con, run: Run, publish: bool, new_channel_max: int, use_ai: bool = True) -> None:
    key = ingest.load_api_key()
    if not key:
        run.error("ไม่พบ YOUTUBE_API_KEY ใน .streamlit/secrets.toml")
        return
    dirty = [l for l in git("status", "--porcelain", check=False).splitlines() if not l[3:].startswith("docs/")]
    if dirty:
        run.warn(f"มีไฟล์โค้ดที่ยังไม่ commit {len(dirty)} ไฟล์ — รอบนี้ commit เฉพาะหน้าเว็บ (docs/)")
    yt = yt_api.build_client(key)
    status_ok = step_pull_status(con, run)
    before = eligible_ids(con)
    alikes: list[str] = []
    quota_stop = False
    try:
        subs = step_channels(con, yt, run)
        step_new_clips(con, yt, run, new_channel_max)
        step_refresh(con, yt, run)
        refresh_candidate_groups(con, yt, run)
        if subs:
            step_screen(con, yt, run, *subs)
    except (QuotaLow, HttpError) as e:
        quota_stop = True
        msg = str(e) if isinstance(e, QuotaLow) else yt_api.error_message_th(e)
        (run.warn if isinstance(e, QuotaLow) or yt_api.error_reason(e) == "quotaExceeded" else run.error)(msg)
    alikes = step_duplicates(con, run)
    after = eligible_ids(con)
    new_elig = sorted(after - before)
    run.section("เกณฑ์คัดคลิป", [f"- เข้าเกณฑ์ทั้งหมด {len(after)} คลิป · เข้าใหม่รอบนี้ {len(new_elig)} · "
                                 f"หลุดเกณฑ์ {len(before - after)} (ยอดวิวไม่ทันเกณฑ์ตามอายุคลิป)"])
    unscored = con.execute(f"""SELECT COUNT(*) FROM videos v LEFT JOIN scores s USING (video_id)
                               WHERE {db.ELIGIBLE_SQL} AND s.video_id IS NULL""").fetchone()[0]
    if publish and status_ok:
        step_publish(run, f"Update library: {len(new_elig)} new eligible clips, {unscored} waiting for scores")
    if not quota_stop:
        try:
            step_comments(con, yt, run)
        except (QuotaLow, HttpError) as e:
            run.warn(str(e) if isinstance(e, QuotaLow) else yt_api.error_message_th(e))
        step_finish(con, yt, run)
    if use_ai:
        scored_n = step_ai_score(con, run)
        if scored_n > 0 and publish and status_ok:
            step_publish(run, f"Auto-score {scored_n} clips (Gemini v2.5)")
    step_pack(con, run, alikes)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--publish-only", action="store_true")
    p.add_argument("--no-publish", action="store_true")
    p.add_argument("--no-ai", action="store_true", help="Skip automatic Gemini scoring")
    p.add_argument("-m", "--message", default="Update scores")
    p.add_argument("--new-channel-max", type=int, default=NEW_CHANNEL_MAX_VIDEOS)
    args = p.parse_args()

    run = Run()
    con = db.connect()
    if not acquire_lock(run):
        run.write(con)
        return 1
    try:
        if args.publish_only:
            if step_pull_status(con, run):
                step_publish(run, args.message)
            else:
                run.error("ไม่ publish เพราะดึงสถานะจากเว็บไม่ได้")
            waiting = con.execute(f"""SELECT COUNT(*) FROM videos v LEFT JOIN scores s USING (video_id)
                                      WHERE {db.ELIGIBLE_SQL} AND s.video_id IS NULL""").fetchone()[0]
            run.section("คลิปรอคะแนน", [f"- เหลือ {waiting} คลิป"] if waiting else [])
        else:
            full_run(con, run, not args.no_publish, args.new_channel_max, use_ai=not args.no_ai)
    except Exception as e:  # anything unexpected still ends in a report Claude can read
        import traceback
        run.error(f"ข้อผิดพลาดที่ไม่คาดคิด: {e!r}\n```\n{traceback.format_exc()[-2000:]}\n```")
    finally:
        ingest.flush_quota(con)
        report = run.write(con)
        LOCK.unlink(missing_ok=True)
    print(f"\nรายงาน: {report.relative_to(ROOT).as_posix()} · {'มีข้อผิดพลาด' if run.errors else 'สำเร็จ'}")
    return 1 if run.errors else 0


if __name__ == "__main__":
    sys.exit(main())
