"""Tests for Gemini v2.5 batch scorer, maturity/rescore gates, and site payload."""
import json
from datetime import datetime, timedelta, timezone

import build_site
import db
import gemini_scorer


def _channel(con, cid="C", title="Ch"):
    db.upsert_channel(con, {"channel_id": cid, "title": title, "handle": None, "url": "u",
                            "thumbnail_url": None, "uploads_playlist": "UU" + cid, "last_fetched_at": None})


def _video(vid, cid="C", title="เรื่อง ทดสอบ", dur=40000, views=100_000, likes=2000, comments=60, days_ago=10):
    pub = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    return {"video_id": vid, "channel_id": cid, "title": title, "published_at": pub,
            "duration_seconds": dur, "view_count": views, "like_count": likes,
            "comment_count": comments, "thumbnail_url": None}


def test_format_full_comments_preserves_cjk_and_strips_authors():
    rows = [
        {"comment_id": "1", "parent_id": None, "author": "@UserSecret", "text": "很好看！", "like_count": 5, "published_at": "2026-01-01"},
        {"comment_id": "2", "parent_id": None, "author": "@Another", "text": "สนุกมาก", "like_count": 3, "published_at": "2026-01-02"},
        {"comment_id": "3", "parent_id": None, "author": "@Noise", "text": "555 😂😂", "like_count": 10, "published_at": "2026-01-03"},
        {"comment_id": "4", "parent_id": "2", "author": "@Ch", "text": "ขอบคุณครับ", "like_count": 2, "published_at": "2026-01-04"},
    ]
    lines, noise, non_noise = gemini_scorer.format_full_comments(rows, channel_title="Ch")
    joined = "\n".join(lines)
    assert "@UserSecret" not in joined and "@Another" not in joined
    assert "很好看！" in joined
    assert "  ↳ [ช่อง 2👍] ขอบคุณครับ" in lines
    assert noise == 1 and non_noise == 3


def test_make_batches_respects_budget():
    items = [{"video_id": f"V{i}", "char_len": 12000} for i in range(5)]
    batches = gemini_scorer.make_batches(items, target_chars=30000)
    assert [len(b) for b in batches] == [2, 2, 1]


def test_sanitize_output_and_defect_penalty():
    raw = {
        "video_id": "X",
        "story_score": 80,
        "pacing_score": 70,
        "defect_level": "minor",
        "headline": "สนุกดี (10 ไลฟ์)",
        "pros": ["คนชมเยอะ"],
        "cons": ["โฆษณาถี่มาก", "ชื่อเรื่องไม่ตรงปก", "ช่วงกลางน้ำเยอะ"],
        "tech_issues": ["เสียงพากย์ AI แปลก"],
        "verdict": "แนะนำ",
    }
    clean = gemini_scorer.sanitize_output(raw)
    assert clean["cons"] == ["ช่วงกลางน้ำเยอะ"]
    assert clean["tech_issues"] == []
    assert clean["defect_level"] == "none"
    assert "ไลก์" in clean["headline"]
    score, sub = gemini_scorer.compute_final_score(clean)
    assert score == 77 and sub == {"story": 80, "pacing": 70, "defect": "none", "penalty": 0}

    # Severe skip defect misfiled in cons -> promoted + capped <= 45
    raw2 = {
        "video_id": "Y", "story_score": 90, "pacing_score": 80, "defect_level": "severe",
        "headline": "ตัดข้ามตอน", "pros": ["สนุก"], "cons": ["ตัดฉากสำคัญทิ้งจนงง"], "tech_issues": [], "verdict": "ระวัง"
    }
    clean2 = gemini_scorer.sanitize_output(raw2)
    assert "ตัดฉากสำคัญทิ้งจนงง" in clean2["tech_issues"] and clean2["cons"] == []
    score2, sub2 = gemini_scorer.compute_final_score(clean2)
    assert score2 == 45 and sub2["penalty"] == 25


def test_maturity_rescore_and_upsert_preserves_metadata(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "t.db")
    _channel(con)
    db.upsert_videos(con, [
        _video("YOUNG_LOW", views=60_000, comments=12, days_ago=3),
        _video("YOUNG_VIRAL", views=200_000, likes=6000, comments=55, days_ago=3),
        _video("MATURE", views=100_000, comments=35, days_ago=10),
        _video("GREW", comments=100, days_ago=20),
    ])
    assert db.is_ready_to_score(3, 12) is False
    assert db.is_ready_to_score(3, 55) is True
    assert db.is_ready_to_score(10, 35) is True
    assert db.is_ready_to_score(25, 16) is True

    db.upsert_score(con, "GREW", 60, "old", "old", comments_seen=40, tie_rank=2, series="S", series_order=1)
    db.set_finished(con, "GREW", True, "จบแล้ว")
    con.commit()
    assert db.rescore_candidates(con) == ["GREW"]

    sub = {"story": 82, "pacing": 74, "defect": "none", "penalty": 0}
    det = {"headline": "ดี", "pros": ["สนุก"], "cons": [], "tech_issues": [], "verdict": "ดูเลย"}
    db.upsert_score_v2(con, "GREW", 80, "**ดี**\n\n- 👍 สนุก", "ดูเลย", 100, "v2.5",
                       json.dumps(sub), json.dumps(det))
    con.commit()

    row = con.execute("SELECT * FROM scores WHERE video_id='GREW'").fetchone()
    assert row["score"] == 80 and row["tie_rank"] == 2 and row["series"] == "S" and row["finished"] == 1
    assert db.rescore_candidates(con) == []

    monkeypatch.setattr(db.connect, "__defaults__", (tmp_path / "t.db",))
    videos, _ = build_site.load_data()
    grew_v = next(v for v in videos if v["id"] == "GREW")
    assert grew_v["sub"] == sub and grew_v["det"] == det and grew_v["rubric"] == "v2.5"
    assert [r["video_id"] for r in db.rising_clips(con)] == ["YOUNG_VIRAL", "YOUNG_LOW", "MATURE"]
