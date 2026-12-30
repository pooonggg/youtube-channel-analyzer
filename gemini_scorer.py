"""Automated Gemini batch scorer (Rubric v2.5) for youtube-channel-analyzer.

Uses `gemini-3.5-flash-lite` with full un-truncated comments, crowd signal counts,
Pydantic structured output, key rotation across 3 API keys, and deterministic
Defect-Penalty post-processing.

CLI:
  python gemini_scorer.py --all [--skip-version v2.5] [--dry-run]
  python gemini_scorer.py --auto [--dry-run]
  python gemini_scorer.py --ids id1,id2 [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

import db
import ingest

ROOT = Path(__file__).parent
VACHANA_ENV = Path(r"d:\Desktop_backup_from_C_2026-06-03\Thai_TTS\VachanaTTS2\.env")
CA_BUNDLE = Path(r"C:\dev-build\yt-analyzer\ca-bundle.pem")
REPORT_PATH = ROOT / "data" / "scores" / "rescore_v25_report.json"

MODEL_NAME = "gemini-3.5-flash-lite"
THINKING_LEVEL = "MEDIUM"
RUBRIC_VERSION = "v3.1"
TARGET_BATCH_CHARS = 15_000
MAX_BATCH_ITEMS = 4
SHRINK_PRIOR = 65
SHRINK_FULL_N = 40

_MENTION = re.compile(r"@[\w.\-\u0e00-\u0e7f]+")
_NOISE = re.compile(r"^[\d\s:.,!?~\-+*/#()\[\]5]+$")
_THAI_TONES = re.compile(r"[\u0e48-\u0e4b\s@._\-]+")

SIGNALS = {
    "praise": re.compile(r"(?<!ไม่)(?<!เหมือนจะ)(สนุก|ชอบ|มันส์|เยี่ยม|สุดยอด|เพลิน|ปัง|เริ่ด|ดีมาก|คุ้ม|ดูวน|ดูจบ|ฮา|ขำ)|good|great|love|好看|不錯|不错", re.I),
    "sequel": re.compile(r"ภาค ?ต่อ|ภาค ?\d|ขอต่อ|ต่อด่วน|ซีซั่?น|season|ss ?\d|รอ(ภาค|ตอน)|ต่อเลย|ต่อๆ", re.I),
    "dislike": re.compile(r"ไม่สนุก|ไม่ชอบ|ห่วย|ขยะ|เสียเวลา|ไม่ไหว|ไม่สมเหตุสมผล|มั่ว|งง|เลิกดู|เลอะเทอะ|無聊|不好看|棄|水文字", re.I),
    "mediocre": re.compile(r"กลางๆ|กลาง ?ๆ|เฉยๆ|เฉย ?ๆ|เรื่อยๆ|เรื่อย ?ๆ|ธรรมดา|พอได้|ไม่สุด|งั้นๆ|งั้น ?ๆ|ไม่ดีไม่แย่|一般|平淡", re.I),
    "audio_defect": re.compile(r"เสียง ?(หาย|เงียบ|เบา|ไม่ได้ยิน|ไม่ตรง|ซ้อน)|ไม่มีเสียง|ไม่พากย์|พากย์หาย|ไม่มีซับ|ซับหาย|คำขาด"),
    "skip_defect": re.compile(r"ตัดฉาก|ตัดข้าม|ตัดต่อ.{0,12}หาย|รายละเอียดหาย|ตอนหาย|ขาดหาย|เนื้อเรื่องหาย|หายไป ?\d|ข้ามตอน|skip scene|เล่นวน|ซ้ำวน", re.I),
    "filler": re.compile(r"น้ำ ?(เยอะ|มาก|ท่วม|ลาย)|ยืด|ลากยาว|เดินเรื่องช้า|เอาแต่พูด|พูดเยอะ|คุยเยอะ|(?<!ไม่)น่าเบื่อ|废话|囉嗦|拖|水文字", re.I),
}

FORBIDDEN_PATTERNS = [
    ("ไม่ตรงปก/ตรงปก", re.compile(r"ไม่ตรงปก|ตรงปก|ตรงกับเนื้อ|ชื่อเรื่อง.*ไม่ตรง|ปกหลอก")),
    ("โฆษณา", re.compile(r"โฆษณา")),
    ("เสียงAI/ภาพAI", re.compile(r"เสียงพากย์\s*AI|ระบบเสียง\s*AI|เสียง\s*AI|ภาพ\s*AI|AI\s*Gen|หน้าตัวละคร.*เปลี่ยน|โมเดลตัวละคร.*เปลี่ยน|แข็งค้าง|สไลด์โชว์", re.I)),
    ("QR Code/สไตล์ภาพ", re.compile(r"QR\s*Code|คิวอาร์โค้ด|สลับสไตล์|สไตล์ภาพ", re.I)),
    ("หาภาคต่อ/ค้างคา", re.compile(r"หาภาคต่อ|หาตอนต่อ|หาตอนต่อไป|ค้างคาอยากดู|ลิงก์ภาคใหม่|จบแบบค้างคา|ยังไม่จบเรื่องในคลิป")),
]
REAL_DEFECT_RX = re.compile(
    r"ตัดฉาก|ตัดข้าม|ตัดต่อ.*หาย|รายละเอียดหาย|ข้ามตอน|ตอนหาย|เสียงหาย|เสียงไม่ตรง|เสียงซ้อน|เสียงเงียบ|เงียบหาย|เงียบยาว|คำแปลขาด|ไม่พากย์|ซับหาย|เล่นซ้ำทั้งตอน|คลิปเล่นวนทั้งตอน|ภาพวนซ้ำทั้งตอน"
)

SYSTEM_PROMPT = """คุณคือผู้เชี่ยวชาญคัดกรองและให้คะแนนคลิปเล่าเรื่องมังงะ/นิยายจีนแบบยาว (10+ ชั่วโมง) บน YouTube สำหรับผู้ชมไทย

คำถามหลักที่ต้องตอบต่อคลิป: **"คลิปนี้ดูสนุกไหม และดูได้ราบรื่นไหม"**
ให้อ่านทั้งสถิติ (`signals` ซึ่งมีครบทั้ง `praise`, `sequel`, `dislike`, `mediocre`, `filler`, `audio_defect`, `skip_defect`) และคอมเมนต์ทั้งหมดที่ให้ไป แล้วประเมินทุกคลิปอย่าง **เป็นกลาง ตรงไปตรงมา ไม่เฟ้อ** ตาม Rubric v3.0:

### กฎเหล็กเรื่องสิ่งที่ห้ามนำมาคิดคะแนนและห้ามเขียนถึง
คลังคลิปนี้ส่วนใหญ่สร้างจากภาพและเสียง AI อยู่แล้ว เรื่องต่อไปนี้ **ห้ามนำมาหักคะแนน และห้ามเขียนถึงใน `cons` หรือ `tech_issues` เลยแม้แต่คำเดียว**:
1. ชื่อคลิปไม่ตรงปก / ปกหลอก / เนื้อเรื่องไม่ตรงชื่อคลิป
2. โฆษณา YouTube ถี่
3. เสียงพากย์ AI / เว้นวรรค AI / อ่านชื่อเพี้ยนเล็กน้อย
4. ภาพ AI / หน้าตัวละครเปลี่ยนหรือคล้ายกัน / โมเดลตัวละครเปลี่ยน / ภาพแข็ง / ฉากต่อสู้เป็นภาพนิ่ง
5. คลิปยังไม่จบ / ค้างคา / หาภาคต่อหรือลิงก์ต่อไม่เจอ
6. ฉากผู้ใหญ่ / ฮาเร็ม / มีคู่หลายคน / ความชอบส่วนตัวเฉพาะกลุ่ม

คลิปภาษาอื่น (`lang=other` เช่น จีน) ผู้ชมกดไลก์น้อย (~0.6–1.2% คือปกติ) และคอมเมนต์สั้น ห้ามกดคะแนนเพราะ % ไลก์ต่ำกว่าช่องไทย แต่ยังคงต้องตัดสินความสนุกและข้อติจากเนื้อหาคอมเมนต์จริงอย่างเข้มงวดเท่ากัน

### กฎกันคะแนนเฟ้อ (Anti-Inflation Rules — ต้องทำตามเคร่งครัด!)
- คอมเมนต์สั้นเชิงมารยาท เช่น `"สนุกดี"`, `"ต่อๆ"`, `"ต่อครับ"`, `"ขอบคุณแอด"` ที่ไลก์ `0–1` ถือเป็น **เสียงกลาง/มารยาท (neutral/polite) ไม่ใช่คำชมระดับ 85+** ห้ามนำมาอ้างว่า "ชมล้นหลาม"
- ข้อความที่มีป้าย `[ช่อง ...]` คือคอมเมนต์ของเจ้าของช่อง (ขอโดเนต/แจกลิงก์/แจ้งอัปเดต) ใช้ดูบริบทเท่านั้น **ห้ามนำมานับเป็นเสียงชมผู้ชม**
- หากเสียงส่วนใหญ่หรือคอมเมนต์ไลก์สูงหลายข้อความ (เทียบสัดส่วนแล้วมีน้ำหนักจริง ไม่ใช่แค่ 1 ความเห็นโดดๆ ท่ามกลางเสียงชมนับร้อย) บอกว่าเนื้อเรื่อง **"ธรรมดา / กลางๆ / เรื่อยๆ / ไม่ดีไม่แย่ / มุกฝืด / เลอะเทอะ"** -> **ห้ามให้ `story_score >= 80`** (ควรอยู่แถว 58–72)
- หากมีคอมเมนต์ไลก์สูงหรือหลายข้อความบ่นตรงกันว่า **"น้ำเยอะ / พูดมาก / ยืดเยื้อ / ไม่ดำเนินเนื้อเรื่องจนเสียเวลา"** -> **ให้หัก `pacing_score` ลงชัดเจน (`< 75` หรือ `< 55` ถ้าน้ำท่วมหนัก)** โดยแยกประเมินจากความสนุกของแก่นเนื้อเรื่อง (`story_score`)
- ให้คะแนนละเอียดตามหลักฐานจริง (ใช้เลขได้ทุกค่า เช่น 63, 67, 71, 74, 77, 83, 89) ห้ามยึดติดคู่เลขกลมซ้ำๆ

### เกณฑ์ให้คะแนน 2 มิติ (เต็ม 100 ทั้งคู่) + ระดับปัญหาตัวคลิป

1. **`story_score` (0–100) — ความสนุกของเนื้อเรื่องและเสียงตอบรับ:**
   - `85–95`: **พีคมาก ชมล้นหลามจริง** (มีคอมเมนต์ชมแรง/ดูวน/อวยจริงจังหลายข้อความพร้อมไลก์สูง และแทบไม่มีเสียงค้านหรือบ่นน่าเบื่อเลย)
   - `72–84`: **สนุกชัดเจน** เสียงชมมีน้ำหนักมากกว่าข้อติอย่างชัดเจน
   - `58–71`: **กลางๆ / ธรรมดา / เรื่อยๆ ไม่ดีไม่แย่ / เสียงแตกพอๆ กัน** (รวมถึงเรื่องที่คนบอกว่า "ดูเพลินเรื่อยๆ แต่ธรรมดา/ไม่สุด")
   - `40–57`: ค่อนข้างน่าเบื่อ คนบ่นมากกว่าชมชัดเจน (เช่น คอมเมนต์ไลก์สูงบ่นไม่สนุก/เลอะเทอะ/บทมั่ว)
   - `0–39`: คนส่วนใหญ่บอกไม่สนุกเลย / เลิกดู

2. **`pacing_score` (0–100) — จังหวะการเล่าและน้ำลาย:**
   - `80–92`: กระชับ ไหลลื่น แทบไม่มีคนบ่นยืดหรือน้ำลาย *(ห้ามหักเพราะเรื่องค้างคา/ยังไม่จบ)*
   - `65–79`: มีคนบ่นยืด/ช้า/น้ำบ้างบางช่วง แต่โดยรวมยังพอตามต่อได้
   - `45–64`: น้ำลายเยอะ/ยืดเยื้อชัดเจน มีหลายคอมเมนต์หรือคอมเมนต์ไลก์สูงบ่นตรงกัน
   - `0–44`: น้ำท่วมทุ่งหรือดำเนินเรื่องวนกับที่จนคนดูส่วนใหญ่ท้อ

3. **`defect_level` — ปัญหาไฟล์/การตัดต่อคลิปจริง (ใช้เฉพาะปัญหาเทคนิคที่กระทบการดูจริง ห้ามนับพล็อตวนซ้ำ, ฉากทวนซ้ำสั้นๆ รอยต่อตอนรวมคลิป, QR Code, หรือเสียงสะดุดเล็กน้อย):**
   - `"none"`: ไม่พบปัญหาเทคนิคที่มีน้ำหนัก (หรือมีคนทักแค่ 1–2 ข้อความไลก์น้อย หรือเป็นแค่ฉากทวนซ้ำสั้นๆ ระหว่างตอนที่นำมารวมกัน) -> `tech_issues: []`
   - `"minor"`: มีเสียงรายงานชัด (≥ 3 คน หรือคอมเมนต์ปัญหาไลก์ ≥ 5) เรื่อง **คำแปลขาด/เพี้ยนบางช่วง**, **เสียงหาย/ภาพขาด/เสียงไม่ตรงบางตอน** (เช่น เกิดบางตอนในคลิปรวมหลายสิบชั่วโมงที่ส่วนใหญ่ยังดูได้ปกติ), หรือ **ตัดข้ามฉากเล็กน้อยจนรายละเอียดหาย** -> ระบุลงใน `tech_issues`
   - `"severe"`: **ใช้เฉพาะกรณีคลิปพังหนักจนดู/ฟังเนื้อเรื่องไม่รู้เรื่องหรือเสียอรรถรสส่วนใหญ่** เช่น มีคนบ่นจำนวนมาก (≥ 5 คน หรือคอมเมนต์ปัญหาไลก์ ≥ 10) ว่า **ตัดตอนสำคัญหายจนตามเรื่องไม่รู้เรื่อง, เสียงหาย/เงียบยาวหรือภาพหายยาวทั่วคลิป, อยู่ๆ ไม่มีพากย์ไทย/ซับหายยาว, หรือเล่นภาพซ้ำวนทั้งตอน** *(ห้ามตอบ `"severe"` ถ้าปัญหาเกิดแค่บางตอนในชุดยาว 30–50 ชม. ที่คนดูส่วนใหญ่ยังชมว่าดูจบสนุกมาก — กรณีนั้นให้ตอบ `"minor"`)* -> **ต้องตอบ `"severe"`** และระบุลงใน `tech_issues` เท่านั้น

### ตัวอย่างระดับคะแนนอ้างอิง (Calibration Anchors — JSON Array เท่านั้น)
ตอบเป็น JSON Array ครบทุก `VIDEO_ID` ใช้ภาษาไทยสะกดถูกต้อง (ใช้ "ไลก์" ไม่ใช่ "ไลฟ์" และอย่าอ้างยอดไลก์รวมของคลิปเป็นหลักฐานใน `pros`):
[
  {
    "video_id": "EXAMPLE_MID",
    "story_score": 65,
    "pacing_score": 62,
    "defect_level": "none",
    "headline": "แนวเรื่อยๆ ดูเพลินฆ่าเวลาได้ แต่คนดูส่วนใหญ่ว่าธรรมดาและไม่มีจุดพีค",
    "pros": ["พระเอกนิสัยกวนๆ พอมีจังหวะขำบ้าง"],
    "cons": ["คอมเมนต์ไลก์สูงหลายข้อความบอกว่าเนื้อเรื่องธรรมดา เรื่อยๆ ไม่มีฉากพีค และกลางเรื่องเริ่มยืด"],
    "tech_issues": [],
    "verdict": "ระดับกลางๆ เหมาะเปิดฟังเพลินๆ ไม่คาดหวังความเข้มข้น"
  },
  {
    "video_id": "EXAMPLE_OK1",
    "story_score": 76,
    "pacing_score": 70,
    "defect_level": "none",
    "headline": "สนุกใช้ได้ พระเอกฉลาดเดินเกมดี แต่ช่วงกลางมีบ่นยืดอยู่บ้าง",
    "pros": ["คนดูส่วนใหญ่ชมว่าพระเอกวางแผนฉลาดและเนื้อเรื่องน่าติดตาม"],
    "cons": ["มีเสียงบ่นประปรายว่าช่วงกลางอธิบายยาวและเดินเรื่องช้า"],
    "tech_issues": [],
    "verdict": "ดูสนุกสำหรับสายวางแผน แม้จังหวะบางช่วงจะช้าไปบ้าง"
  },
  {
    "video_id": "EXAMPLE_TOP",
    "story_score": 88,
    "pacing_score": 84,
    "defect_level": "none",
    "headline": "บทเฉียบคม ชมล้นหลามแทบไร้เสียงค้าน ดูยาวรวดเดียวไม่เบื่อ",
    "pros": ["คอมเมนต์ไลก์สูงจำนวนมากชมว่าเป็นเรื่องที่ดีที่สุดในแนวนี้ ดูวนหลายรอบ", "โครงเรื่องสมเหตุสมผล ตื่นเต้น และตัวละครมีมิติ"],
    "cons": [],
    "tech_issues": [],
    "verdict": "ระดับท็อปของคลัง แนะนำอย่างยิ่งสำหรับสายชิงไหวพริบ"
  }
]"""


class VideoScore(BaseModel):
    video_id: str
    story_score: int
    pacing_score: int
    defect_level: Literal["none", "minor", "severe"]
    headline: str
    pros: list[str]
    cons: list[str]
    tech_issues: list[str]
    verdict: str


def _ensure_ssl_bundle() -> None:
    if CA_BUNDLE.exists():
        os.environ.setdefault("SSL_CERT_FILE", str(CA_BUNDLE))
        os.environ.setdefault("REQUESTS_CA_BUNDLE", str(CA_BUNDLE))


def load_api_keys() -> list[str]:
    """Load up to 3 Gemini API keys without ever printing or logging their values."""
    target_vars = ("GEMINI_API_KEY", "GEMINI_API_KEY_PROJECT_02", "GEMINI_API_KEY_PROJECT_03")
    found: dict[str, str] = {}

    for k in target_vars:
        if os.environ.get(k):
            found[k] = os.environ[k].strip()

    secrets = ROOT / ".streamlit" / "secrets.toml"
    if secrets.exists():
        import tomllib
        data = tomllib.loads(secrets.read_text(encoding="utf-8"))
        for k in target_vars:
            if k not in found and data.get(k):
                found[k] = str(data[k]).strip()

    if VACHANA_ENV.exists():
        for line in VACHANA_ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k in target_vars and k not in found and v:
                found[k] = v

    keys: list[str] = []
    for k in target_vars:
        if k in found and found[k] not in keys:
            keys.append(found[k])
    return keys


def _norm(text: str) -> str:
    return " ".join(_MENTION.sub("", text or "").replace("\u200b", "").split())


def _is_noise(text: str) -> bool:
    if not text or _NOISE.match(text):
        return True
    return sum(1 for ch in text if ch.isalpha()) < 2


def _norm_ident(text: str) -> str:
    return _THAI_TONES.sub("", (text or "").strip().lower())


def _is_channel_author(author: str, channel_title: str = "", channel_handle: str = "") -> bool:
    a = _norm_ident(author)
    if not a:
        return False
    targets = {t for t in (_norm_ident(channel_title), _norm_ident(channel_handle)) if t}
    return a in targets


def compute_signals(rows, channel_title: str = "", channel_handle: str = "") -> str:
    counts = {k: [0, 0] for k in SIGNALS}
    for r in rows:
        if r["parent_id"]:
            continue
        author = r["author"] if "author" in r.keys() else ""
        if _is_channel_author(author, channel_title, channel_handle):
            continue
        text = _norm(r["text"])
        for k, rx in SIGNALS.items():
            if rx.search(text):
                counts[k][0] += 1
                counts[k][1] += r["like_count"] or 0
    return " ".join(f"{k}={n}({lk}👍)" for k, (n, lk) in counts.items())


def format_full_comments(rows, channel_title: str = "", channel_handle: str = "") -> tuple[list[str], int, int]:
    """Format ALL non-noise comments without truncation, stripping author names.

    Returns (lines, noise_count, viewer_non_noise_count). Channel-owner comments remain
    visible with a `[ช่อง ...]` tag for context, but are excluded from viewer counts.
    """
    tops: OrderedDict[str, dict] = OrderedDict()
    replies: dict[str, list[tuple[int, str, str, bool]]] = {}
    noise = 0
    viewer_non_noise = 0

    for r in rows:
        text = _norm(r["text"])
        if _is_noise(text):
            noise += 1
            continue
        author = r["author"] if "author" in r.keys() else ""
        is_ch = _is_channel_author(author, channel_title, channel_handle)
        if not is_ch:
            viewer_non_noise += 1
        pub = r["published_at"] if "published_at" in r.keys() else ""
        if r["parent_id"]:
            replies.setdefault(r["parent_id"], []).append((r["like_count"] or 0, pub or "", text, is_ch))
            continue
        key = text.lower()
        g = tops.get(key)
        if g is None:
            tops[key] = {
                "text": text,
                "n": 1,
                "likes": r["like_count"] or 0,
                "pub": pub or "",
                "is_ch": is_ch,
                "ids": [r["comment_id"]],
            }
        else:
            g["n"] += 1
            g["likes"] += r["like_count"] or 0
            g["is_ch"] = g["is_ch"] or is_ch
            g["ids"].append(r["comment_id"])

    ranked = sorted(tops.values(), key=lambda g: (-g["likes"], -g["n"], g["pub"]))
    lines: list[str] = []
    for g in ranked:
        tag = "ช่อง " if g["is_ch"] else ""
        dup = f" ×{g['n']}" if g["n"] > 1 else ""
        lines.append(f"[{tag}{g['likes']}👍] {g['text']}{dup}")
        reps = []
        for cid in g["ids"]:
            reps.extend(replies.get(cid, []))
        reps.sort(key=lambda x: (-x[0], x[1]))
        rep_groups: OrderedDict[str, dict] = OrderedDict()
        for rl, _, rt, rch in reps:
            rk = rt.lower()
            if rk not in rep_groups:
                rep_groups[rk] = {"text": rt, "likes": rl, "n": 1, "is_ch": rch}
            else:
                rep_groups[rk]["likes"] += rl
                rep_groups[rk]["n"] += 1
                rep_groups[rk]["is_ch"] = rep_groups[rk]["is_ch"] or rch
        for rg in rep_groups.values():
            rtag = "ช่อง " if rg["is_ch"] else ""
            rdup = f" ×{rg['n']}" if rg["n"] > 1 else ""
            lines.append(f"  ↳ [{rtag}{rg['likes']}👍] {rg['text']}{rdup}")
    return lines, noise, viewer_non_noise


def _comment_rows_with_author(con: sqlite3.Connection, video_id: str) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT comment_id, parent_id, author, text, like_count, published_at FROM comments "
        "WHERE video_id IN (SELECT video_id FROM set_parts WHERE set_id = ?1 UNION SELECT ?1) "
        "ORDER BY published_at",
        (video_id,),
    ).fetchall()


def build_unit_payload(con: sqlite3.Connection, video_id: str, langs: dict[str, str] | None = None) -> dict:
    v = con.execute(
        """SELECT v.*, c.title AS channel_title, c.handle AS channel_handle, s.score AS old_score
           FROM videos v
           JOIN channels c USING (channel_id)
           LEFT JOIN scores s USING (video_id)
           WHERE v.video_id = ?""",
        (video_id,),
    ).fetchone()
    if not v:
        raise ValueError(f"Video not found: {video_id}")
    if langs is None:
        langs = db.channel_languages(con)
    lang = "th" if langs.get(v["channel_id"], "th") == "th" else "other"

    st = con.execute("SELECT * FROM sets WHERE set_id = ?", (video_id,)).fetchone()
    if st:
        parts = db.set_parts(con, video_id)
        dur_h = sum(p["duration_seconds"] or 0 for p in parts if p["counted"]) / 3600.0
        views = sum(p["view_count"] or 0 for p in parts if p["gone_at"] is None)
        likes = sum(p["like_count"] or 0 for p in parts if p["gone_at"] is None)
        yt_cmt = sum(p["comment_count"] or 0 for p in parts if p["gone_at"] is None)
        title = st["title"]
        set_header = [
            f"ชุดตอน: {st['title']} ({len(parts)} คลิป รวม {dur_h:.1f}h)"
            + (f" · {st['note']}" if st["note"] else "")
        ]
    else:
        dur_h = (v["duration_seconds"] or 0) / 3600.0
        views = v["view_count"] or 0
        likes = v["like_count"] or 0
        yt_cmt = v["comment_count"] or 0
        title = v["title"]
        set_header = []

    c_rows = _comment_rows_with_author(con, video_id)
    ch_handle = v["channel_handle"] or ""
    c_lines, noise, viewer_non_noise = format_full_comments(c_rows, v["channel_title"], ch_handle)
    sig = compute_signals(c_rows, v["channel_title"], ch_handle)
    like_pct = (100.0 * likes / views) if views else 0.0

    block_lines = [
        f"=== VIDEO_ID: {video_id} ===",
        f"title: {title}",
        f"channel: {v['channel_title']} | lang: {lang} | published: {v['published_at'][:10]} | duration: {dur_h:.1f}h",
        f"stats: views={views:,} | likes={likes:,} ({like_pct:.2f}%) | yt_comments={yt_cmt} | viewer_meaningful={viewer_non_noise} | noise={noise}",
        *set_header,
        f"signals: {sig}",
        "comments (sorted by likes DESC, ALL comments included, [ช่อง ...] = channel owner NOT viewer, ↳ = reply):",
        *c_lines,
        "",
    ]
    block = "\n".join(block_lines)
    return {
        "video_id": video_id,
        "title": title,
        "channel": v["channel_title"],
        "lang": lang,
        "old_score": v["old_score"],
        "comments_seen": len(c_rows),
        "non_noise_comments": viewer_non_noise,
        "viewer_comments": viewer_non_noise,
        "char_len": len(block),
        "block": block,
    }


def make_batches(
    items: list[dict],
    target_chars: int = TARGET_BATCH_CHARS,
    max_items: int = MAX_BATCH_ITEMS,
) -> list[list[dict]]:
    batches: list[list[dict]] = []
    cur: list[dict] = []
    cur_chars = 0
    for it in items:
        if cur and (cur_chars + it["char_len"] > target_chars or len(cur) >= max_items):
            batches.append(cur)
            cur = [it]
            cur_chars = it["char_len"]
        else:
            cur.append(it)
            cur_chars += it["char_len"]
    if cur:
        batches.append(cur)
    return batches


def sanitize_output(obj: dict) -> dict:
    """Strip forbidden-topic bullets and promote any misfiled real defects."""
    clean = dict(obj)
    for field in ("cons", "tech_issues"):
        kept = []
        for item in clean.get(field) or []:
            if any(rx.search(item) for _, rx in FORBIDDEN_PATTERNS):
                continue
            kept.append(item.replace("ไลฟ์", "ไลก์"))
        clean[field] = kept
    remaining_cons = []
    for item in clean.get("cons") or []:
        if REAL_DEFECT_RX.search(item):
            clean["tech_issues"].append(item)
            if str(clean.get("defect_level") or "none").lower() == "none":
                clean["defect_level"] = "minor"
        else:
            remaining_cons.append(item)
    clean["cons"] = remaining_cons
    if not clean["tech_issues"] and str(clean.get("defect_level") or "").lower() != "none":
        clean["defect_level"] = "none"
    for tf in ("headline", "verdict"):
        if isinstance(clean.get(tf), str):
            clean[tf] = clean[tf].replace("ไลฟ์", "ไลก์")
    clean["pros"] = [p.replace("ไลฟ์", "ไลก์") for p in (clean.get("pros") or [])]
    return clean


def compute_final_score(obj: dict, viewer_comments: int | None = None) -> tuple[int, dict]:
    story = max(0, min(100, int(obj.get("story_score") or 0)))
    pacing = max(0, min(100, int(obj.get("pacing_score") or 0)))
    defect = str(obj.get("defect_level") or "none").lower().strip()
    if defect not in ("none", "minor", "severe"):
        defect = "none"
    penalty = {"none": 0, "minor": 4, "severe": 18}[defect]
    raw = round(0.70 * story + 0.30 * pacing)
    if viewer_comments is not None and raw > SHRINK_PRIOR:
        w = min(1.0, max(0, int(viewer_comments)) / float(SHRINK_FULL_N))
        damped = round(SHRINK_PRIOR + (raw - SHRINK_PRIOR) * w)
    else:
        damped = raw
    final = max(0, damped - penalty)
    sub: dict = {"story": story, "pacing": pacing, "defect": defect, "penalty": penalty}
    if viewer_comments is not None:
        sub["raw"] = raw
        sub["viewer_n"] = max(0, int(viewer_comments))
        sub["damped"] = damped
    return final, sub


def build_markdown_summary(clean: dict) -> str:
    """Backward-compatible markdown summary for Streamlit and legacy fallback."""
    lines = [f"**{clean.get('headline', '')}**", ""]
    for p in clean.get("pros") or []:
        lines.append(f"- 👍 {p}")
    for c in clean.get("cons") or []:
        lines.append(f"- 👎 {c}")
    for t in clean.get("tech_issues") or []:
        lines.append(f"- ⚠️ {t}")
    if clean.get("verdict"):
        lines.append(f"- 🎯 {clean['verdict']}")
    return "\n".join(lines)


def _fallback_empty_score(item: dict) -> dict:
    return {
        "video_id": item["video_id"],
        "story_score": 55,
        "pacing_score": 55,
        "defect_level": "none",
        "headline": "ยังไม่มีคอมเมนต์เพียงพอสำหรับประเมินความสนุก",
        "pros": [],
        "cons": [],
        "tech_issues": [],
        "verdict": "คอมเมนต์ถูกปิดหรือยังมีข้อความน้อยมาก — รอคอมเมนต์เพิ่มก่อนประเมินอีกครั้ง",
    }


def _invoke_gemini_once(api_key: str, batch: list[dict]) -> tuple[list[dict], dict]:
    _ensure_ssl_bundle()
    from google import genai
    from google.genai import types

    prompt_body = "\n".join(it["block"] for it in batch)
    expected_ids = [it["video_id"] for it in batch]
    user_prompt = (
        f"ประเมินคลิปทั้งหมด {len(batch)} คลิปต่อไปนี้ ({', '.join(expected_ids)}) "
        f"ให้ครบทุกคลิปใน JSON Array เดียว:\n\n{prompt_body}"
    )
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=60_000))
    t0 = time.perf_counter()
    resp = client.models.generate_content(
        model=MODEL_NAME,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=list[VideoScore],
            temperature=0.0,
            thinking_config=types.ThinkingConfig(thinking_level=THINKING_LEVEL),
        ),
    )
    elapsed = time.perf_counter() - t0
    parsed = json.loads(resp.text)
    if not isinstance(parsed, list):
        raise ValueError(f"Expected JSON list, got {type(parsed).__name__}")
    usage = {
        "prompt_tokens": getattr(resp.usage_metadata, "prompt_token_count", None) if resp.usage_metadata else None,
        "candidates_tokens": getattr(resp.usage_metadata, "candidates_token_count", None) if resp.usage_metadata else None,
        "elapsed_sec": round(elapsed, 2),
    }
    return parsed, usage


def call_gemini_batch(keys: list[str], key_idx: int, batch: list[dict], log=print) -> tuple[dict[str, dict], dict, int]:
    """Call Gemini for a batch with key rotation + exponential backoff + auto-split fallback."""
    expected_ids = [it["video_id"] for it in batch]
    last_err = None
    for attempt in range(len(keys) * 3):
        idx = (key_idx + attempt) % len(keys)
        try:
            parsed, usage = _invoke_gemini_once(keys[idx], batch)
            by_id = {obj.get("video_id"): obj for obj in parsed if isinstance(obj, dict) and obj.get("video_id")}
            missing = [vid for vid in expected_ids if vid not in by_id]
            if not missing:
                usage["key_slot"] = idx + 1
                return by_id, usage, (idx + 1) % len(keys)
            # If only some items missing on a multi-item batch, retry missing items individually
            if len(batch) > 1:
                log(f"  [warn] batch missing {len(missing)}/{len(batch)} ids, splitting missing...")
                rem_items = [it for it in batch if it["video_id"] in missing]
                sub_res, sub_usage, next_idx = call_gemini_batch(keys, (idx + 1) % len(keys), rem_items, log=log)
                by_id.update(sub_res)
                usage["key_slot"] = idx + 1
                return by_id, usage, next_idx
            raise ValueError(f"Missing video_id in single-item response: {missing}")
        except (json.JSONDecodeError, ValueError) as e:
            last_err = e
            wait = min(15, 2 * (attempt + 1))
            log(f"  [warn] attempt {attempt + 1} on key #{idx + 1} parse error: {str(e)[:120]}")
            time.sleep(wait)
        except Exception as e:
            last_err = e
            msg = str(e)
            if any(code in msg for code in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "DEADLINE", "500")):
                wait = min(15, 2 * (attempt + 1))
                log(f"  [warn] attempt {attempt + 1} on key #{idx + 1} transient error, wait {wait}s: {msg[:120]}")
                time.sleep(wait)
                continue
            if len(batch) > 1:
                break
            raise

    if len(batch) > 1:
        mid = len(batch) // 2
        log(f"  [split] splitting batch of {len(batch)} -> {mid} + {len(batch) - mid}")
        left_res, left_u, next_idx = call_gemini_batch(keys, key_idx, batch[:mid], log=log)
        right_res, right_u, next_idx = call_gemini_batch(keys, next_idx, batch[mid:], log=log)
        merged = {**left_res, **right_res}
        merged_usage = {
            "prompt_tokens": (left_u.get("prompt_tokens") or 0) + (right_u.get("prompt_tokens") or 0),
            "candidates_tokens": (left_u.get("candidates_tokens") or 0) + (right_u.get("candidates_tokens") or 0),
            "elapsed_sec": round((left_u.get("elapsed_sec") or 0) + (right_u.get("elapsed_sec") or 0), 2),
        }
        return merged, merged_usage, next_idx

    raise RuntimeError(f"All Gemini attempts failed for {expected_ids}: {last_err}")


def recompute_tie_ranks(con: sqlite3.Connection) -> int:
    """Deterministically rank clips within each equal-score group."""
    rows = con.execute(f"""
        SELECT v.video_id, v.view_count, v.like_count, v.published_at,
               s.score, s.subscores_json
        FROM videos v JOIN scores s USING (video_id)
        WHERE {db.ELIGIBLE_SQL}
    """).fetchall()
    now = datetime.now(timezone.utc)
    by_score: dict[float, list[tuple]] = {}
    defect_order = {"none": 0, "minor": 1, "severe": 2}
    for r in rows:
        sub = {}
        if r["subscores_json"]:
            try:
                sub = json.loads(r["subscores_json"])
            except Exception:
                sub = {}
        d_rank = defect_order.get(sub.get("defect", "none"), 0)
        story = sub.get("story", 0)
        views = r["view_count"] or 0
        likes = r["like_count"] or 0
        like_pct = (likes / views) if views else 0.0
        pub = datetime.fromisoformat(r["published_at"].replace("Z", "+00:00"))
        age = max(1.0, (now - pub).total_seconds() / 86400.0)
        vpd = views / age
        by_score.setdefault(float(r["score"]), []).append(
            ((d_rank, -story, -like_pct, -vpd), r["video_id"])
        )
    updated = 0
    for sc, grp in by_score.items():
        if len(grp) <= 1:
            vid = grp[0][1]
            con.execute("UPDATE scores SET tie_rank = NULL WHERE video_id = ?", (vid,))
            continue
        grp.sort(key=lambda x: x[0])
        for rank, (_, vid) in enumerate(grp, 1):
            con.execute("UPDATE scores SET tie_rank = ? WHERE video_id = ?", (rank, vid))
            updated += 1
    con.commit()
    return updated


def ready_unscored_ids(con: sqlite3.Connection) -> list[str]:
    """Unscored eligible units that have comments fetched and meet maturity thresholds."""
    now = datetime.now(timezone.utc)
    rows = con.execute(f"""
        SELECT v.video_id, v.published_at,
               COALESCE((SELECT SUM(COALESCE(pv.comment_count, 0))
                         FROM set_parts p JOIN videos pv USING (video_id)
                         WHERE p.set_id = v.video_id AND pv.gone_at IS NULL),
                        COALESCE(v.comment_count, 0)) AS cur_comments
        FROM videos v LEFT JOIN scores s USING (video_id)
        WHERE {db.ELIGIBLE_SQL} AND s.video_id IS NULL AND v.comments_fetched_at IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM set_parts p JOIN videos pv USING (video_id)
                          WHERE p.set_id = v.video_id AND pv.comments_fetched_at IS NULL AND pv.gone_at IS NULL)
    """).fetchall()
    out = []
    for r in rows:
        pub = datetime.fromisoformat(r["published_at"].replace("Z", "+00:00"))
        age = max(0.0, (now - pub).total_seconds() / 86400.0)
        if db.is_ready_to_score(age, r["cur_comments"]):
            out.append(r["video_id"])
    return out


def score_units(con: sqlite3.Connection, video_ids: list[str], dry_run: bool = False,
                log=print) -> list[dict]:
    if not video_ids:
        return []
    langs = db.channel_languages(con)
    items = [build_unit_payload(con, vid, langs) for vid in video_ids]
    empty_items = [it for it in items if it["non_noise_comments"] == 0]
    api_items = [it for it in items if it["non_noise_comments"] > 0]
    batches = make_batches(api_items, TARGET_BATCH_CHARS)

    log(f"[gemini] {len(items)} เรื่อง ({len(empty_items)} ไม่มีคอมเมนต์, {len(api_items)} ส่ง API -> {len(batches)} batches)")
    if dry_run:
        for i, b in enumerate(batches, 1):
            log(f"  Batch {i}: {len(b)} คลิป ({sum(x['char_len'] for x in b):,} chars)")
        return []

    keys = load_api_keys() if api_items else []
    if api_items and not keys:
        raise RuntimeError("ไม่พบ GEMINI_API_KEY ใน env, secrets.toml หรือ VachanaTTS2/.env")

    results: list[dict] = []

    def _save_item(it: dict, raw_obj: dict) -> dict:
        clean = sanitize_output(raw_obj)
        final_score, sub = compute_final_score(clean, viewer_comments=it["viewer_comments"])
        details = {
            "headline": clean.get("headline") or "",
            "pros": clean.get("pros") or [],
            "cons": clean.get("cons") or [],
            "tech_issues": clean.get("tech_issues") or [],
            "verdict": clean.get("verdict") or "",
        }
        md = build_markdown_summary(clean)
        reasons = details["verdict"]
        db.upsert_score_v2(
            con,
            it["video_id"],
            float(final_score),
            md,
            reasons,
            it["comments_seen"],
            RUBRIC_VERSION,
            json.dumps(sub, ensure_ascii=False),
            json.dumps(details, ensure_ascii=False),
        )
        return {
            "video_id": it["video_id"],
            "title": it["title"],
            "channel": it["channel"],
            "lang": it["lang"],
            "old_score": it["old_score"],
            "new_score": final_score,
            "subscores": sub,
            "details": details,
        }

    for it in empty_items:
        results.append(_save_item(it, _fallback_empty_score(it)))
    if empty_items:
        con.commit()

    key_idx = 0
    for bi, b in enumerate(batches, 1):
        by_id, usage, key_idx = call_gemini_batch(keys, key_idx, b, log=log)
        for it in b:
            results.append(_save_item(it, by_id[it["video_id"]]))
        con.commit()
        log(f"  [gemini] batch {bi}/{len(batches)} ({len(b)} คลิป, {usage.get('elapsed_sec')}s, "
            f"in={usage.get('prompt_tokens')}, out={usage.get('candidates_tokens')})")

    recompute_tie_ranks(con)
    return results


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true", help="Re-score all eligible units")
    g.add_argument("--auto", action="store_true", help="Score ready unscored + rescore_candidates")
    g.add_argument("--ids", help="Comma-separated video IDs")
    p.add_argument("--skip-version", default=None, help="Skip units already scored with this rubric_version")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--report", type=Path, default=REPORT_PATH)
    args = p.parse_args()

    con = db.connect()
    try:
        if args.all:
            sql = f"SELECT v.video_id FROM videos v LEFT JOIN scores s USING (video_id) WHERE {db.ELIGIBLE_SQL}"
            params: tuple = ()
            if args.skip_version:
                sql += " AND COALESCE(s.rubric_version, '') != ?"
                params = (args.skip_version,)
            ids = [r[0] for r in con.execute(sql + " ORDER BY v.view_count DESC", params)]
        elif args.auto:
            ids = list(dict.fromkeys(ready_unscored_ids(con) + db.rescore_candidates(con)))
        else:
            ids = [x.strip() for x in args.ids.split(",") if x.strip()]

        if not ids:
            print("ไม่มีคลิปที่ต้องให้คะแนน")
            return 0

        results = score_units(con, ids, dry_run=args.dry_run)
        if results and not args.dry_run:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps({
                "generated_at": db.now_iso(),
                "model": MODEL_NAME,
                "rubric_version": RUBRIC_VERSION,
                "count": len(results),
                "results": results,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"บันทึกคะแนนแล้ว {len(results)} เรื่อง · รายงาน: {args.report}")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
