#!/usr/bin/env python3
"""
info-vault 自動畫面快照補圖腳本
- 支援來源：X (FxTwitter API)、YouTube、Threads/Facebook (facebookexternalhit)、一般公開網站 (og:image / twitter:image)
- 無預覽圖的一般公開網站：自動啟動 Playwright (Chromium) 拍攝首頁截圖
- 圖片規格：寬度上限 800px、JPG 品質 75-80、單張嚴格 <= 150 KB、存於 assets/<筆記檔名>.jpg
- 安全防護：絕不動「## 個人筆記」區塊、已有圖片即跳過、不塞破圖或無關 logo
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageStat

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets"
STATE_FILE = REPO_ROOT / "99-System" / "snapshot-state.json"
LOG_FILE = REPO_ROOT / "99-System" / "snapshot-log.md"

NOTE_DIRS = (
    "00-Inbox",
    "01-設計與創作",
    "02-AI與工具教學",
    "03-行銷與商業",
    "04-同人週邊製作與攤位資源",
    "05-知識與生活",
    "06-靈感待研究",
    "07-繪圖資源庫",
)

MAX_WIDTH = 800
MAX_BYTES = 150 * 1024
MIN_IMG_WIDTH = 220
MIN_IMG_HEIGHT = 120
REQUEST_TIMEOUT = 15

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
FB_BOT_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"

# 排除明顯無關的平台預設 logo 或佔位圖
BAD_IMAGE_PATTERNS = (
    "rsrc.php",
    "static.cdninstagram.com/rsrc",
    "static.xx.fbcdn.net/rsrc",
    "threads-logo",
    "instagram-logo",
    "default_profile",
    "favicon",
    "/icons/icon-",
    "apple-touch-icon",
    "logo-og",
    "abs.twimg.com/rweb",
)

# 不適合用無頭瀏覽器直接拍網頁截圖的社群/登入牆網域
NO_SCREENSHOT_DOMAINS = (
    "threads.net",
    "threads.com",
    "instagram.com",
    "facebook.com",
    "fb.com",
    "m.facebook.com",
    "x.com",
    "twitter.com",
    "t.co",
    "drive.google.com",
    "docs.google.com",
    "line.me",
    "pixiv.net",
    "plurk.com",
)

# 攔截反爬蟲/驗證頁/錯誤頁關鍵字
BLOCKED_PAGE_KEYWORDS = (
    "verify you are human",
    "just a moment...",
    "attention required! | cloudflare",
    "access denied",
    "enable javascript and cookies to continue",
    "403 forbidden",
    "404 not found",
    "page not found",
    "log in to continue",
    "sign in to continue",
)


def now_taipei_str() -> str:
    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M")


def is_note_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if not norm.endswith(".md"):
        return False
    return any(norm.startswith(d + "/") for d in NOTE_DIRS)


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"failed": {}, "last_run": None}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def has_existing_image(content: str) -> bool:
    # 檢查 Obsidian 嵌入或標準 Markdown 圖片語法
    if re.search(r"!\[\[[^\]]+\.(?:jpg|jpeg|png|webp|gif)(?:\|[^\]]*)?\]\]", content, re.I):
        return True
    if re.search(r"!\[[^\]]*\]\((?:assets/|https?://)[^)]+\)", content, re.I):
        return True
    return False


def strip_personal_notes_for_url_scan(content: str) -> str:
    # 掃描網址時排除「## 個人筆記」區塊，避免抓到使用者隨手貼的無關連結
    return re.sub(
        r"(?ms)^##\s*個人筆記\s*$.*?(?=^##\s+|\Z)",
        "",
        content,
    )


def clean_url(raw: str) -> str:
    return raw.strip().rstrip(").,;\"'】）]>")


def extract_candidate_urls(content: str) -> list[str]:
    urls: list[str] = []

    # 1. 先從 YAML frontmatter 讀 url / source
    fm_match = re.match(r"^---\r?\n(.*?)\r?\n---", content, re.S)
    if fm_match:
        fm_text = fm_match.group(1)
        for key in ("url", "source", "website", "link"):
            m = re.search(rf"^{key}\s*:\s*['\"]?(https?://[^\s'\"]+)['\"]?", fm_text, re.M | re.I)
            if m:
                u = clean_url(m.group(1))
                if u not in urls:
                    urls.append(u)

    # 2. 再掃描內文（排除「## 個人筆記」）的所有網址
    scan_text = strip_personal_notes_for_url_scan(content)
    for m in re.finditer(r"https?://[^\s<>()\"'】）\]]+", scan_text):
        u = clean_url(m.group(0))
        low = u.lower()
        if "drive.google.com" in low or "github.com/syulei-lyric/info-vault" in low:
            continue
        if u not in urls:
            urls.append(u)

    return urls


def get_domain(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def is_bad_image_url(img_url: str) -> bool:
    low = img_url.lower()
    if low.startswith("data:"):
        return True
    if low.endswith(".svg") or ".svg?" in low:
        return True
    return any(pat in low for pat in BAD_IMAGE_PATTERNS)


def download_and_validate_image(img_url: str, referer: str | None = None) -> Image.Image | None:
    if not img_url or is_bad_image_url(img_url):
        return None
    headers = {"User-Agent": CHROME_UA, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
    if referer:
        headers["Referer"] = referer
    try:
        resp = requests.get(img_url, headers=headers, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if resp.status_code != 200:
            return None
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and "image" not in ctype and "octet-stream" not in ctype:
            return None
        if len(resp.content) < 2048:
            return None
        img = Image.open(io.BytesIO(resp.content))
        img.load()
        if img.width < MIN_IMG_WIDTH or img.height < MIN_IMG_HEIGHT:
            return None
        # 過濾過度細長的條狀 banner/logo
        ratio = img.width / max(img.height, 1)
        if ratio > 6.0 or ratio < 0.18:
            return None
        return img
    except Exception:
        return None


def fetch_youtube_thumbnail(url: str) -> Image.Image | None:
    m = re.search(r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/|embed/))([A-Za-z0-9_-]{11})", url)
    if not m:
        return None
    vid = m.group(1)
    for variant in ("maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg"):
        img = download_and_validate_image(f"https://i.ytimg.com/vi/{vid}/{variant}")
        if img:
            return img
    return None


def fetch_x_image(url: str) -> Image.Image | None:
    api_url = re.sub(r"^https?://(?:mobile\.|www\.)?(?:x\.com|twitter\.com)/", "https://api.fxtwitter.com/", url, flags=re.I)
    try:
        resp = requests.get(api_url, headers={"User-Agent": CHROME_UA}, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        data = resp.json()
        tweet = data.get("tweet") or {}
        candidates: list[str] = []

        for source_tweet in (tweet, tweet.get("quote") or {}):
            media = source_tweet.get("media") or {}
            for photo in media.get("photos") or []:
                if photo.get("url"):
                    candidates.append(photo["url"])
            for video in media.get("videos") or []:
                if video.get("thumbnail_url"):
                    candidates.append(video["thumbnail_url"])
            mosaic = media.get("mosaic") or {}
            if mosaic.get("formats", {}).get("jpeg"):
                candidates.append(mosaic["formats"]["jpeg"])

        for img_url in candidates:
            img = download_and_validate_image(img_url, referer="https://x.com/")
            if img:
                return img
    except Exception:
        return None
    return None


def fetch_og_image(url: str, is_meta_platform: bool = False) -> Image.Image | None:
    ua = FB_BOT_UA if is_meta_platform else CHROME_UA
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": ua,
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8,ja;q=0.7",
            },
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            return None
        html = resp.text[:300_000]
        soup = BeautifulSoup(html, "html.parser")

        meta_urls: list[str] = []
        selectors = [
            ("meta", {"property": "og:image"}),
            ("meta", {"property": "og:image:secure_url"}),
            ("meta", {"name": "twitter:image"}),
            ("meta", {"name": "twitter:image:src"}),
            ("meta", {"property": "twitter:image"}),
        ]
        for tag_name, attrs in selectors:
            for tag in soup.find_all(tag_name, attrs=attrs):
                val = (tag.get("content") or "").strip()
                if val:
                    meta_urls.append(urljoin(resp.url, val))

        link_img = soup.find("link", attrs={"rel": "image_src"})
        if link_img and link_img.get("href"):
            meta_urls.append(urljoin(resp.url, link_img["href"].strip()))

        for img_url in meta_urls:
            img = download_and_validate_image(img_url, referer=resp.url)
            if img:
                return img
    except Exception:
        return None
    return None


def is_blank_or_flat_image(img: Image.Image) -> bool:
    # 檢查截圖是否幾乎全白或全黑（載入失敗）
    gray = img.convert("L")
    stat = ImageStat.Stat(gray)
    return stat.stddev[0] < 8.0


def capture_webpage_screenshot(url: str) -> tuple[Image.Image | None, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None, "Playwright 未安裝"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent=CHROME_UA,
                locale="zh-TW",
            )
            page = context.new_page()
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=20000)
                if resp and resp.status >= 400:
                    return None, f"網頁回傳 HTTP {resp.status}"
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                page.wait_for_timeout(2000)

                title = (page.title() or "").lower()
                body_snippet = (page.inner_text("body") or "")[:1500].lower()
                combined = title + "\n" + body_snippet
                for kw in BLOCKED_PAGE_KEYWORDS:
                    if kw in combined:
                        return None, f"網頁受阻擋或驗證頁（{kw}）"

                raw_png = page.screenshot(type="png", full_page=False)
                img = Image.open(io.BytesIO(raw_png))
                img.load()
                if is_blank_or_flat_image(img):
                    return None, "網頁截圖為空白畫面"
                return img, "ok"
            finally:
                browser.close()
    except Exception as exc:
        return None, f"網頁截圖失敗（{type(exc).__name__}）"


def compress_to_spec_jpg(img: Image.Image) -> bytes:
    # 轉 RGB（透明底以白底合成）
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[-1])
        work = bg
    else:
        work = img.convert("RGB")

    # 寬度上限 800px
    if work.width > MAX_WIDTH:
        new_h = max(1, round(work.height * (MAX_WIDTH / work.width)))
        work = work.resize((MAX_WIDTH, new_h), Image.Resampling.LANCZOS)

    # 先以規格品質 80 → 75 嘗試，超標再微調至 <= 150 KB
    for width_limit in (MAX_WIDTH, 720, 640):
        candidate = work
        if candidate.width > width_limit:
            new_h = max(1, round(candidate.height * (width_limit / candidate.width)))
            candidate = candidate.resize((width_limit, new_h), Image.Resampling.LANCZOS)
        for q in (80, 75, 70, 65, 58):
            buf = io.BytesIO()
            candidate.save(buf, format="JPEG", quality=q, optimize=True, progressive=True)
            data = buf.getvalue()
            if len(data) <= MAX_BYTES:
                return data

    # 保底回傳最小版
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=55, optimize=True)
    return buf.getvalue()


def acquire_snapshot_for_urls(urls: list[str], allow_screenshot: bool = True) -> tuple[Image.Image | None, str, str]:
    """回傳 (PIL.Image | None, 來源方式說明, 失敗原因)"""
    if not urls:
        return None, "", "筆記內無有效原始連結"

    reasons: list[str] = []
    screenshot_candidates: list[str] = []

    # 第一輪：依序嘗試各網址的直接預覽圖（速度最快、畫質最好）
    for u in urls:
        dom = get_domain(u)
        if dom in ("youtube.com", "m.youtube.com", "youtu.be"):
            img = fetch_youtube_thumbnail(u)
            if img:
                return img, f"YouTube 縮圖 ({u})", ""
            reasons.append("YouTube 縮圖抓取失敗")
        elif dom in ("x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com"):
            img = fetch_x_image(u)
            if img:
                return img, f"FxTwitter 貼文圖 ({u})", ""
            reasons.append("X 貼文無附圖或無法讀取")
        elif dom in ("threads.net", "threads.com", "facebook.com", "fb.com", "m.facebook.com"):
            img = fetch_og_image(u, is_meta_platform=True)
            if img:
                return img, f"Threads/FB 預覽圖 ({u})", ""
            reasons.append("Threads/FB 限流或無預覽圖")
        else:
            img = fetch_og_image(u, is_meta_platform=False)
            if img:
                return img, f"網頁 og:image ({u})", ""
            if not any(dom == d or dom.endswith("." + d) for d in NO_SCREENSHOT_DOMAINS):
                screenshot_candidates.append(u)
            else:
                reasons.append(f"{dom} 需登入或無預覽圖")

    # 第二輪：針對沒有 og:image 的一般公開網站，啟動無頭瀏覽器截圖
    if allow_screenshot and screenshot_candidates:
        for u in screenshot_candidates:
            img, msg = capture_webpage_screenshot(u)
            if img:
                return img, f"網頁自動截圖 ({u})", ""
            reasons.append(f"{get_domain(u)}：{msg}")
    elif screenshot_candidates:
        reasons.append("網站無 og:image（未啟用瀏覽器截圖）")

    reason_text = "；".join(dict.fromkeys(reasons)) or "無法取得有效預覽圖"
    return None, "", reason_text


def insert_embed_safely(content: str, embed_line: str) -> str | None:
    """
    安全插入嵌入語法：
    - 保留原有換行符（CRLF 或 LF）
    - 絕不修改「## 個人筆記」區塊
    - 優先插在「## AI 重點摘要」之前；否則插在「## 核心觀點」或「## 個人筆記」之前；再否則插在 frontmatter 後第一段之後
    """
    newline = "\r\n" if "\r\n" in content else "\n"
    normalized = content.replace("\r\n", "\n")

    # 1. 優先找「## AI 重點摘要」等主要標題（且確保在「## 個人筆記」之前）
    personal_match = re.search(r"(?m)^##\s*個人筆記\b", normalized)
    search_limit = personal_match.start() if personal_match else len(normalized)
    prefix_zone = normalized[:search_limit]

    for heading_pat in (r"(?m)^##\s*AI\s*重點摘要\b", r"(?m)^##\s*核心觀點\b"):
        m = re.search(heading_pat, prefix_zone)
        if m:
            before = normalized[: m.start()].rstrip("\n")
            after = normalized[m.start() :]
            updated = f"{before}\n\n{embed_line}\n\n{after}"
            return updated.replace("\n", newline)

    # 2. 若有「## 個人筆記」，插在它正上方
    if personal_match:
        before = normalized[: personal_match.start()].rstrip("\n")
        after = normalized[personal_match.start() :]
        updated = f"{before}\n\n{embed_line}\n\n{after}"
        return updated.replace("\n", newline)

    # 3. 否則插在 frontmatter 結束後
    fm_match = re.match(r"^---\n.*?\n---\n*", normalized, re.S)
    if fm_match:
        before = normalized[: fm_match.end()].rstrip("\n")
        after = normalized[fm_match.end() :].lstrip("\n")
        updated = f"{before}\n\n{embed_line}\n\n{after}"
        return updated.replace("\n", newline)

    # 4. 最後保底：插在最開頭
    updated = f"{embed_line}\n\n{normalized.lstrip()}"
    return updated.replace("\n", newline)


def get_changed_notes_from_git(base_ref: str | None = None) -> list[str]:
    base = base_ref if (base_ref and not re.fullmatch(r"0+", base_ref)) else "HEAD~1"
    try:
        out = subprocess.check_output(
            ["git", "-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=AM", base, "HEAD"],
            cwd=REPO_ROOT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return [line.strip() for line in out.splitlines() if is_note_file(line.strip())]
    except Exception:
        return []


def get_all_notes() -> list[str]:
    notes: list[str] = []
    for d in NOTE_DIRS:
        base = REPO_ROOT / d
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.md")):
            rel = p.relative_to(REPO_ROOT).as_posix()
            notes.append(rel)
    return notes


def write_log_markdown(
    run_mode: str,
    added: list[tuple[str, str, int]],
    skipped: list[tuple[str, str]],
    failed: list[tuple[str, str]],
    state: dict[str, Any],
) -> None:
    ts = now_taipei_str()
    lines = [
        "# 自動畫面快照對帳紀錄",
        "",
        f"> 最後執行時間：{ts}（模式：`{run_mode}`）",
        f"> 本次統計：補上 **{len(added)}** 則｜跳過 **{len(skipped)}** 則｜補不了 **{len(failed)}** 則",
        "",
    ]

    if added:
        lines.append("## 本次補上快照")
        lines.append("")
        lines.append("| 筆記路徑 | 縮圖大小 | 圖片來源 |")
        lines.append("| :--- | :---: | :--- |")
        for note, src, size_kb in added:
            lines.append(f"| `{note}` | {size_kb} KB | {src} |")
        lines.append("")

    if failed:
        lines.append("## 本次無法補圖（已留白）")
        lines.append("")
        lines.append("| 筆記路徑 | 原因 |")
        lines.append("| :--- | :--- |")
        for note, reason in failed:
            lines.append(f"| `{note}` | {reason} |")
        lines.append("")

    all_failed: dict[str, dict[str, str]] = state.get("failed") or {}
    if all_failed:
        lines.append(f"## 累計暫無快照清單（共 {len(all_failed)} 則）")
        lines.append("")
        lines.append("| 筆記路徑 | 記錄時間 | 原因 |")
        lines.append("| :--- | :---: | :--- |")
        for note in sorted(all_failed.keys()):
            info = all_failed[note]
            lines.append(f"| `{note}` | {info.get('at', '')} | {info.get('reason', '')} |")
        lines.append("")

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="info-vault 自動畫面快照補圖")
    parser.add_argument(
        "--mode",
        choices=("changed", "missing_new", "retry_all"),
        default="changed",
        help="changed=只掃最新 commit 異動筆記；missing_new=全庫補尚未記錄失敗的新缺圖筆記；retry_all=全庫重試所有缺圖筆記",
    )
    parser.add_argument("--no-screenshot", action="store_true", help="停用無頭瀏覽器網頁截圖")
    parser.add_argument("--base", default="", help="changed 模式下比較的起始 commit SHA")
    parser.add_argument("--files", nargs="*", help="指定要處理的筆記相對路徑（覆蓋 --mode）")
    args = parser.parse_args()

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    failed_map: dict[str, dict[str, str]] = state.setdefault("failed", {})

    if args.files:
        targets = [f.replace("\\", "/") for f in args.files if is_note_file(f)]
        run_mode = "explicit"
    elif args.mode == "changed":
        targets = get_changed_notes_from_git(args.base)
        run_mode = "changed"
    else:
        targets = get_all_notes()
        run_mode = args.mode

    added: list[tuple[str, str, int]] = []
    skipped: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    state_changed = False

    for rel_path in targets:
        note_path = REPO_ROOT / rel_path
        if not note_path.exists():
            continue

        content = note_path.read_text(encoding="utf-8")

        # 1. 已有圖片 → 跳過
        if has_existing_image(content):
            skipped.append((rel_path, "已有圖片"))
            if rel_path in failed_map:
                del failed_map[rel_path]
                state_changed = True
            continue

        # 2. 若在 missing_new 模式且已記錄過失敗 → 跳過避免重複白跑
        if run_mode == "missing_new" and rel_path in failed_map:
            skipped.append((rel_path, "先前已記錄無法補圖"))
            continue

        # 3. 檢查 assets/ 是否剛好已有同名縮圖（避免重複抓圖）
        stem = note_path.stem
        existing_asset = None
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            cand = ASSETS_DIR / f"{stem}{ext}"
            if cand.exists() and cand.stat().st_size > 0:
                existing_asset = cand
                break

        if existing_asset is not None:
            embed_line = f"![[assets/{existing_asset.name}]]"
            updated = insert_embed_safely(content, embed_line)
            if updated and updated != content:
                note_path.write_text(updated, encoding="utf-8")
                size_kb = max(1, round(existing_asset.stat().st_size / 1024))
                added.append((rel_path, "連結既有 assets 縮圖", size_kb))
                if rel_path in failed_map:
                    del failed_map[rel_path]
                    state_changed = True
            else:
                skipped.append((rel_path, "無法安全定位插入點"))
            continue

        # 4. 抓圖並壓縮
        urls = extract_candidate_urls(content)
        img, src_desc, err_reason = acquire_snapshot_for_urls(
            urls, allow_screenshot=not args.no_screenshot
        )
        if img is None:
            failed.append((rel_path, err_reason))
            failed_map[rel_path] = {"at": now_taipei_str(), "reason": err_reason}
            state_changed = True
            continue

        jpg_bytes = compress_to_spec_jpg(img)
        asset_name = f"{stem}.jpg"
        asset_path = ASSETS_DIR / asset_name
        embed_line = f"![[assets/{asset_name}]]"

        updated = insert_embed_safely(content, embed_line)
        if not updated:
            failed.append((rel_path, "無法安全定位插入點"))
            continue

        asset_path.write_bytes(jpg_bytes)
        note_path.write_text(updated, encoding="utf-8")
        size_kb = max(1, round(len(jpg_bytes) / 1024))
        added.append((rel_path, src_desc, size_kb))
        if rel_path in failed_map:
            del failed_map[rel_path]
            state_changed = True

    if added or failed or state_changed:
        state["last_run"] = now_taipei_str()
        save_state(state)
        write_log_markdown(run_mode, added, skipped, failed, state)

    print(f"[auto-snapshot] 完成：補上 {len(added)} 則｜跳過 {len(skipped)} 則｜補不了 {len(failed)} 則")
    for note, src, size_kb in added:
        print(f"  + {note} ({size_kb} KB) <- {src}")
    for note, reason in failed:
        print(f"  - {note} -> {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
