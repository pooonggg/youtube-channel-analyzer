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
    # Channel-owner comment is kept visible for context, but excluded from viewer count
    assert noise == 1 and non_noise == 2


def test_channel_exclusion_handles_tone_marks_and_signals():
    rows = [
        {"comment_id": "1", "parent_id": None, "author": "@นู๋เม่ารีวิว", "text": "สนุกมาก ฝากโดเนตด้วยครับ", "like_count": 100, "published_at": "2026-01-01"},
        {"comment_id": "2", "parent_id": None, "author": "@viewer1", "text": "เรื่อยๆไม่ดีไม่แย่ ธรรมดา", "like_count": 13, "published_at": "2026-01-02"},
        {"comment_id": "3", "parent_id": None, "author": "@viewer2", "text": "เลอะเทอะ มุกฝืด ไม่สนุกเลย", "like_count": 6, "published_at": "2026-01-03"},
        {"comment_id": "4", "parent_id": None, "author": "@viewer3", "text": "支線太多 我懷疑作者在水文字", "like_count": 2, "published_at": "2026-01-04"},
    ]
    lines, noise, viewer_n = gemini_scorer.format_full_comments(rows, channel_title="นู๋เม๋ารีวิว", channel_handle="@นเมารวว")
    assert noise == 0 and viewer_n == 3
    assert any("[ช่อง 100👍]" in l for l in lines)
    sig = gemini_scorer.compute_signals(rows, channel_title="นู๋เม๋ารีวิว", channel_handle="@นเมารวว")
    assert "praise=0(0👍)" in sig
    assert "mediocre=1(13👍)" in sig
    assert "dislike=2(8👍)" in sig


def test_bayesian_shrinkage_and_expanded_defect_rx():
    base = {"story_score": 84, "pacing_score": 78, "defect_level": "none"}  # raw = 82
    s15, sub15 = gemini_scorer.compute_final_score(base, viewer_comments=15)
    s33, sub33 = gemini_scorer.compute_final_score({"story_score": 88, "pacing_score": 85, "defect_level": "none"}, viewer_comments=33)
    s40, sub40 = gemini_scorer.compute_final_score(base, viewer_comments=40)
    assert s15 == 71 and sub15["raw"] == 82 and sub15["viewer_n"] == 15
    assert s33 == 83 and sub33["raw"] == 87
    assert s40 == 82 and sub40["damped"] == 82

    # Low raw score (<= prior 65) must NEVER be pulled upward by shrinkage
    low = {"story_score": 56, "pacing_score": 52, "defect_level": "none"}  # raw = 55
    s_low, _ = gemini_scorer.compute_final_score(low, viewer_comments=10)
    assert s_low == 55

    # Expanded REAL_DEFECT_RX promotes editing-cut / out-of-sync audio from cons -> tech_issues
    # while leaving plot repetition ("เนื้อเรื่องวนซ้ำ") in cons (not tech defect)
    raw = {
        "video_id": "J", "story_score": 80, "pacing_score": 74, "defect_level": "none",
        "headline": "ok", "pros": ["ดี"],
        "cons": ["มีการตัดต่อบางฉากที่ทำให้รายละเอียดหายไป", "ช่วงท้ายเสียงไม่ตรง", "เนื้อเรื่องวนซ้ำเดิม"],
        "tech_issues": [], "verdict": "พอใช้",
    }
    clean = gemini_scorer.sanitize_output(raw)
    assert clean["cons"] == ["เนื้อเรื่องวนซ้ำเดิม"]
    assert len(clean["tech_issues"]) == 2
    assert clean["defect_level"] == "minor"
    sc, sub = gemini_scorer.compute_final_score(clean, viewer_comments=100)
    assert sc == 74 and sub["penalty"] == 4

    # QR Code overlays and AI style-switching must be stripped, not penalized
    qr_raw = {
        "video_id": "Q", "story_score": 86, "pacing_score": 80, "defect_level": "minor",
        "headline": "ดีมาก", "pros": ["สนุก"], "cons": [],
        "tech_issues": ["มี QR Code ขึ้นบังหน้าจอ", "งานภาพมีการสลับสไตล์ไปมา"],
        "verdict": "ดี",
    }
    qr_clean = gemini_scorer.sanitize_output(qr_raw)
    assert qr_clean["tech_issues"] == [] and qr_clean["defect_level"] == "none"


def test_fetch_comments_keeps_existing_on_processing_failure_and_clears_on_disabled(tmp_path, monkeypatch):
    import ingest, yt_api
    from googleapiclient.errors import HttpError
    from httplib2 import Response

    con = db.connect(tmp_path / "t.db")
    _channel(con)
    db.upsert_videos(con, [_video("V1"), _video("V2")])
    for vid in ("V1", "V2"):
        db.replace_comments(con, vid, [{
            "comment_id": f"{vid}-c1", "video_id": vid, "parent_id": None,
            "author": "@u", "text": "ดีมาก", "like_count": 3,
            "published_at": "2026-01-01T00:00:00Z", "reply_count": 0,
        }])
    con.commit()

    def fake_fetch(yt, vid):
        reason = "processingFailure" if vid == "V1" else "commentsDisabled"
        body = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode("utf-8")
        raise HttpError(Response({"status": 403 if vid == "V2" else 500}), body)

    monkeypatch.setattr(yt_api, "fetch_all_comments", fake_fetch)
    ingest._fetch_comments_into(con, None, ["V1", "V2"], log=lambda m: None)
    assert con.execute("SELECT COUNT(*) FROM comments WHERE video_id='V1'").fetchone()[0] == 1
    assert con.execute("SELECT comments_status FROM videos WHERE video_id='V1'").fetchone()[0] == "processingFailure"
    assert con.execute("SELECT COUNT(*) FROM comments WHERE video_id='V2'").fetchone()[0] == 0
    assert con.execute("SELECT comments_status FROM videos WHERE video_id='V2'").fetchone()[0] == "commentsDisabled"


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
    assert score2 == 69 and sub2["penalty"] == 18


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
