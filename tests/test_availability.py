from __future__ import annotations

from datetime import datetime, timedelta, timezone

import build_site
import db
import ingest
import yt_api


def test_unavailable_reason():
    assert yt_api.unavailable_reason({"status": {"privacyStatus": "public", "uploadStatus": "processed"}}) is None
    assert yt_api.unavailable_reason({"status": {"privacyStatus": "unlisted", "uploadStatus": "processed"}}) is None
    assert yt_api.unavailable_reason({"status": {"privacyStatus": "private", "uploadStatus": "processed"}}) == "private"
    assert yt_api.unavailable_reason({"status": {"privacyStatus": "public", "uploadStatus": "rejected"}}) == "upload_rejected"
    assert yt_api.unavailable_reason({"contentDetails": {"regionRestriction": {"blocked": ["TH", "US"]}}}) == "blocked_TH"
    assert yt_api.unavailable_reason({"contentDetails": {"regionRestriction": {"blocked": ["US"]}}}) is None
    assert yt_api.unavailable_reason({"contentDetails": {"regionRestriction": {"allowed": ["US", "JP"]}}}) == "blocked_TH"
    assert yt_api.unavailable_reason({"contentDetails": {"regionRestriction": {"allowed": ["TH", "US"]}}}) is None


def test_refresh_marks_missing_and_region_blocked_and_clears_when_live(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "t.db")
    db.upsert_channel(con, {
        "channel_id": "C", "title": "ch", "handle": None, "url": "u",
        "thumbnail_url": None, "uploads_playlist": "UU", "last_fetched_at": None,
    })
    recent_pub = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = {
        "channel_id": "C", "published_at": recent_pub, "duration_seconds": 40000,
        "view_count": 100_000, "like_count": 1000, "comment_count": 50,
    }
    db.upsert_videos(con, [
        {**base, "video_id": "LIVE", "title": "Live", "thumbnail_url": "https://img/live.jpg"},
        {**base, "video_id": "GONE", "title": "Gone", "thumbnail_url": "https://img/gone.jpg"},
        {**base, "video_id": "BLKD", "title": "Blocked", "thumbnail_url": "https://img/blkd.jpg"},
    ])
    con.commit()

    def fake_fetch_round1(yt, ids):
        return [
            {**base, "video_id": "LIVE", "title": "Live", "thumbnail_url": "https://img/live.jpg",
             "description": None, "unavailable_reason": None},
            {**base, "video_id": "BLKD", "title": "Blocked", "thumbnail_url": "https://img/blkd.jpg",
             "description": None, "unavailable_reason": "blocked_TH"},
        ]

    monkeypatch.setattr(yt_api, "fetch_videos", fake_fetch_round1)
    live, gone = ingest._refresh_video_ids(con, None, ["LIVE", "GONE", "BLKD"])
    assert [r["video_id"] for r in live] == ["LIVE"]
    assert set(gone) == {"GONE", "BLKD"}

    rows = {r["video_id"]: (r["gone_at"], r["gone_reason"]) for r in con.execute("SELECT video_id, gone_at, gone_reason FROM videos")}
    assert rows["LIVE"] == (None, None)
    assert rows["GONE"][0] is not None and rows["GONE"][1] == "not_found"
    assert rows["BLKD"][0] is not None and rows["BLKD"][1] == "blocked_TH"

    elig = {r["video_id"] for r in con.execute(f"SELECT v.video_id FROM videos v WHERE {db.ELIGIBLE_SQL}")}
    in_lib = {r["video_id"] for r in con.execute(f"SELECT v.video_id FROM videos v WHERE {db.IN_LIBRARY_SQL}")}
    rising = {r["video_id"] for r in db.rising_clips(con)}
    assert elig == {"LIVE"}
    assert in_lib == {"LIVE"}
    assert rising == {"LIVE"}

    # If BLKD becomes unblocked later, gone_at & gone_reason clear automatically
    def fake_fetch_round2(yt, ids):
        return [{**base, "video_id": "BLKD", "title": "Blocked", "thumbnail_url": "https://img/blkd.jpg",
                 "description": None, "unavailable_reason": None}]

    monkeypatch.setattr(yt_api, "fetch_videos", fake_fetch_round2)
    live2, gone2 = ingest._refresh_video_ids(con, None, ["BLKD"])
    assert [r["video_id"] for r in live2] == ["BLKD"]
    assert gone2 == []
    row_blkd = con.execute("SELECT gone_at, gone_reason FROM videos WHERE video_id = 'BLKD'").fetchone()
    assert (row_blkd["gone_at"], row_blkd["gone_reason"]) == (None, None)


def test_build_site_uses_live_part_thumb_when_set_lead_is_gone(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "t.db")
    db.upsert_channel(con, {
        "channel_id": "C", "title": "ch", "handle": None, "url": "u",
        "thumbnail_url": None, "uploads_playlist": "UU", "last_fetched_at": None,
    })
    db.upsert_videos(con, [
        {"video_id": "P1", "channel_id": "C", "title": "Story Pt 1", "published_at": "2026-01-01T00:00:00Z",
         "duration_seconds": 30000, "view_count": 70_000, "like_count": 500, "comment_count": 40,
         "thumbnail_url": "https://img/p1_dead.jpg", "unavailable_reason": "blocked_TH"},
        {"video_id": "P2", "channel_id": "C", "title": "Story Pt 2", "published_at": "2026-01-10T00:00:00Z",
         "duration_seconds": 25000, "view_count": 50_000, "like_count": 400, "comment_count": 30,
         "thumbnail_url": "https://img/p2_live.jpg", "unavailable_reason": None},
        {"video_id": "P3", "channel_id": "C", "title": "Story Pt 3", "published_at": "2026-01-20T00:00:00Z",
         "duration_seconds": 20000, "view_count": 45_000, "like_count": 300, "comment_count": 20,
         "thumbnail_url": "https://img/p3_live.jpg", "unavailable_reason": None},
    ])
    db.save_set(con, "Story", [{"id": "P1", "label": "1"}, {"id": "P2", "label": "2"}, {"id": "P3", "label": "3"}])
    db.upsert_score(con, "P1", 82, "**สนุก**", "ดี", 50)
    con.commit()
    con.close()

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(db.connect, "__defaults__", (tmp_path / "t.db",))
    videos, sets = build_site.load_data()
    by_id = {v["id"]: v for v in videos}
    assert sets["P1"]["parts"] == ["P2", "P3"]
    assert sets["P1"]["dur"] == 45000
    assert by_id["P1"]["thumb"] == "https://img/p2_live.jpg"
