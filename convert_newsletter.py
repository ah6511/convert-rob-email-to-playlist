#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "beautifulsoup4",
#   "edge-tts",
#   "google-genai",
#   "httpx",
#   "lxml",
#   "trafilatura",
# ]
# ///
"""Fetch Rob Berger's Sunday newsletter from Gmail and convert 3 Things & ICYMI articles to MP3 + M3U."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import edge_tts
import httpx
import trafilatura
from bs4 import BeautifulSoup, Tag
from google import genai
from google.genai import types

CHICAGO_TZ = ZoneInfo("America/Chicago")
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent
DEFAULT_ICLOUD_DIR = (
    Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists"
)
DEFAULT_VOICE = "en-US-EmmaMultilingualNeural"
DEFAULT_SENDER = "rob@robberger.com"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
BLOCK_STUB_PATTERNS = (
    "just a moment...",
    "enable javascript and cookies to continue",
    "attention required! | cloudflare",
    "please verify you are a human",
    "access denied",
)


@dataclass
class NewsletterItem:
    section_display: str
    section_slug: str
    title: str
    link_name: str
    raw_url: str
    resolved_url: str
    filename: str


@dataclass
class ConversionResult:
    item: NewsletterItem
    success: bool
    word_count: int = 0
    size_bytes: int = 0
    error: str = ""
    skipped_reason: str = ""
    removed_ads: list[str] = field(default_factory=list)


def load_gemini_config(model_override: str | None = None) -> tuple[str | None, str]:
    """Load GEMINI_API_KEY and GEMINI_MODEL from env, falling back to zsh startup files."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
    env_model = os.environ.get("GEMINI_MODEL", "").strip() or None

    for rc_name in (".zprofile", ".zshenv", ".zshrc"):
        if api_key is not None and env_model is not None:
            break
        rc_path = Path.home() / rc_name
        if not rc_path.exists():
            continue
        try:
            for line in rc_path.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(
                    r"^\s*(?:export\s+)?(GEMINI_API_KEY|GEMINI_MODEL)\s*=\s*([^#\n]+)",
                    line,
                )
                if not m:
                    continue
                key, val = m.group(1), m.group(2).strip().strip("'\"")
                if key == "GEMINI_API_KEY" and api_key is None and val:
                    api_key = val
                elif key == "GEMINI_MODEL" and env_model is None and val:
                    env_model = val
        except Exception:
            pass

    return api_key, (model_override or env_model or DEFAULT_GEMINI_MODEL)


def clean_text(text: str) -> str:
    """Strip zero-width characters and collapse whitespace."""
    cleaned = text.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def slugify(name: str) -> str:
    """Sanitize a link name into a safe hyphenated filename segment."""
    s = name.replace("\u200b", "").replace("\ufeff", "")
    for ch in ("'", "’", '"', "“", "”"):
        s = s.replace(ch, "")
    s = re.sub(r"\s+", "-", s.strip())
    s = re.sub(r"[^A-Za-z0-9_-]", "", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s or "Article"


def resolve_url(raw_url: str) -> str:
    """Decode base64-encoded destination URL from Kit tracking links when present."""
    parsed = urlparse(raw_url)
    segments = [seg for seg in parsed.path.split("/") if seg]
    if segments:
        last_seg = segments[-1]
        try:
            padded = last_seg + "=" * (-len(last_seg) % 4)
            decoded = base64.urlsafe_b64decode(padded).decode("utf-8")
            if (decoded.startswith("http://") or decoded.startswith("https://")) and not re.search(
                r"[\s\x00-\x1f\x7f]", decoded
            ):
                return decoded
        except Exception:
            pass
    return raw_url


def run_gmail(args: list[str]) -> str:
    """Execute the gmail CLI and return stdout."""
    proc = subprocess.run(["gmail", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"gmail {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def find_matching_email(sender: str, target_date: date) -> tuple[dict, str, str] | None:
    """Search Gmail for sender's email on target_date in America/Chicago."""
    today_chi = datetime.now(CHICAGO_TZ).date()
    if (today_chi - target_date).days <= 2 and target_date <= today_chi:
        query = f"from:{sender} newer_than:2d"
    else:
        after_str = (target_date - timedelta(days=1)).strftime("%Y/%m/%d")
        before_str = (target_date + timedelta(days=2)).strftime("%Y/%m/%d")
        query = f"from:{sender} after:{after_str} before:{before_str}"

    raw_search = run_gmail(["readonly", "search", query, "--max", "5", "--json"]).strip()
    if not raw_search:
        return None
    messages = json.loads(raw_search)
    if not messages:
        return None

    for item in messages:
        msg_id = item.get("id")
        if not msg_id:
            continue
        raw_msg = run_gmail(["readonly", "get", msg_id, "--json"])
        msg = json.loads(raw_msg)
        headers = {
            h["name"].lower(): h["value"]
            for h in msg.get("payload", {}).get("headers", [])
            if "name" in h and "value" in h
        }
        from_hdr = headers.get("from", "")
        if sender.lower() not in from_hdr.lower():
            continue

        internal_ms = msg.get("internalDate")
        if internal_ms is not None:
            msg_dt = datetime.fromtimestamp(int(internal_ms) / 1000.0, tz=CHICAGO_TZ)
            if msg_dt.date() != target_date:
                continue

        subject = headers.get("subject", "(No Subject)")
        date_hdr = headers.get("date", "")
        return msg, subject, date_hdr

    return None


def extract_html_from_payload(payload: dict) -> str | None:
    """Recursively locate and decode the text/html MIME part from a Gmail payload."""
    if payload.get("mimeType") == "text/html":
        data = payload.get("body", {}).get("data")
        if data:
            return base64.urlsafe_b64decode(data + "==").decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        html = extract_html_from_payload(part)
        if html:
            return html
    return None


def parse_newsletter_items(html: str) -> list[NewsletterItem]:
    """Extract ordered items from the '3 Things' and 'ICYMI' sections."""
    soup = BeautifulSoup(html, "lxml")
    section_specs = [
        ("3 Things", "3-Things"),
        ("ICYMI", "ICYMI"),
    ]
    headings = soup.find_all(["h1", "h2", "h3", "h4"])
    heading_by_key: dict[str, Tag] = {}
    for h in headings:
        key = clean_text(h.get_text(" ", strip=True)).lower()
        for display, _ in section_specs:
            if key == display.lower() and display.lower() not in heading_by_key:
                heading_by_key[display.lower()] = h

    items: list[NewsletterItem] = []
    used_names: dict[str, int] = {}

    for section_display, section_slug in section_specs:
        heading = heading_by_key.get(section_display.lower())
        if not heading:
            continue

        for sibling in heading.find_next_siblings():
            if not isinstance(sibling, Tag):
                continue
            if sibling.name in ("h1", "h2", "h3", "h4"):
                break
            li_tags = [sibling] if sibling.name == "li" else sibling.find_all("li")
            for li in li_tags:
                anchors = [a for a in li.find_all("a", href=True) if a.get("href", "").strip()]
                if not anchors:
                    continue
                target_a = anchors[-1]
                link_name = clean_text(target_a.get_text(" ", strip=True))
                if not link_name:
                    continue
                raw_url = target_a["href"].strip()
                resolved = resolve_url(raw_url)

                full_li_text = clean_text(li.get_text(" ", strip=True))
                title = re.sub(
                    rf"\(\s*{re.escape(link_name)}\s*\)\s*$", "", full_li_text
                ).strip()

                base_name = f"{section_slug}_{slugify(link_name)}"
                count = used_names.get(base_name, 0) + 1
                used_names[base_name] = count
                final_base = base_name if count == 1 else f"{base_name}-{count}"
                filename = f"{final_base}.mp3"

                items.append(
                    NewsletterItem(
                        section_display=section_display,
                        section_slug=section_slug,
                        title=title,
                        link_name=link_name,
                        raw_url=raw_url,
                        resolved_url=resolved,
                        filename=filename,
                    )
                )

    return items


async def fetch_html(client: httpx.AsyncClient, url: str) -> str:
    """Fetch HTML via httpx, falling back to curl if httpx fails or gets >=400."""
    httpx_err = ""
    try:
        resp = await client.get(url, headers=REQUEST_HEADERS)
        if resp.status_code < 400 and resp.text:
            return resp.text
        httpx_err = f"HTTP {resp.status_code}"
    except Exception as exc:
        httpx_err = str(exc)

    proc = await asyncio.create_subprocess_exec(
        "curl",
        "-fsSL",
        "--compressed",
        "--max-time",
        "30",
        "-A",
        BROWSER_UA,
        "-H",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "-H",
        "Accept-Language: en-US,en;q=0.9",
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode == 0 and stdout:
        return stdout.decode("utf-8", "replace")
    curl_err = stderr.decode("utf-8", "replace").strip()
    raise RuntimeError(f"Fetch failed (httpx: {httpx_err}; curl: {curl_err or proc.returncode})")


def extract_article_text(html: str, title: str, link_name: str) -> str:
    """Extract main article body text word-for-word, stripping image captions."""
    soup_pre = BeautifulSoup(html, "lxml")
    for cap in soup_pre.find_all("figcaption"):
        cap.decompose()
    cleaned_html = str(soup_pre)

    extracted = trafilatura.extract(
        cleaned_html,
        include_comments=False,
        include_images=False,
        include_tables=True,
        no_fallback=False,
        favor_recall=True,
    )
    text = (extracted or "").strip()

    if len(text) < 150:
        soup = BeautifulSoup(cleaned_html, "lxml")
        for tag in soup(
            ["script", "style", "nav", "header", "footer", "aside", "noscript", "figcaption"]
        ):
            tag.decompose()
        container = soup.find("article") or soup.find("main") or soup.body or soup
        blocks = []
        for el in container.find_all(["p", "h1", "h2", "h3", "li"]):
            t = clean_text(el.get_text(" ", strip=True))
            if t:
                blocks.append(t)
        fallback_text = "\n\n".join(blocks).strip()
        if len(fallback_text) > len(text):
            text = fallback_text

    lowered_head = text[:500].lower()
    for pat in BLOCK_STUB_PATTERNS:
        if pat in lowered_head and len(text) < 1500:
            raise RuntimeError(f"Blocked or interstitial page detected ({pat})")

    if len(text) < 150:
        raise RuntimeError(f"Insufficient extracted text ({len(text)} chars)")

    return text


def prepend_intro(text: str, title: str, link_name: str) -> str:
    """Prepend spoken title and source attribution if not already at the start."""
    title_prefix = title.lower()[:30].strip()
    if title_prefix and title_prefix not in text[:200].lower():
        return f"{title}. From {link_name}.\n\n{text}"
    return text


async def clean_and_classify_with_gemini(
    text: str,
    title: str,
    link_name: str,
    client: genai.Client,
    model: str,
) -> tuple[bool, str, str, list[str]]:
    """Classify financial relevance and drop ad/promo/image-annotation paragraphs verbatim."""
    paras = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    if not paras:
        return True, "", text, []

    numbered = "\n".join(f"[{i}] {p}" for i, p in enumerate(paras))
    prompt = (
        "You are filtering and cleaning extracted web articles before text-to-speech playback.\n"
        f"Article: {title} ({link_name})\n\n"
        "Task A — Financial relevance (`is_financial`):\n"
        "- Set `is_financial: true` if the article is substantially about personal finance, investing, retirement planning, taxes, Social Security, Medicare/healthcare costs, insurance, housing/rent-vs-buy, estate planning, financial independence, budgeting, caregiving/family financial planning, banking/financial-account security, or economics/markets.\n"
        "- Set `is_financial: false` if it is about general science, math, pop culture, history, fiction/literature lists unrelated to finance, philosophy, or general life essays with no substantial personal finance, investing, or money focus.\n"
        "- When genuinely borderline and related to money or personal financial decisions, lean `true`; when clearly unrelated to finance, return `false`.\n\n"
        "Task B — Non-article paragraphs to drop (`drop_indices`):\n"
        "Only if `is_financial` is true (otherwise return `[]`), identify ONLY paragraph indices that are clearly non-article ads, promos, UI chrome, or image annotations:\n"
        "1. Newsletter signup / subscribe CTAs (e.g., 'Subscribe to...', 'Enter your email', Substack subscribe prompts)\n"
        "2. Sponsorships, ads, or partner discount codes (e.g., 'Sponsored by...', affiliate disclosures)\n"
        "3. Promotional 'Resources', 'Tools I use', 'Related posts / Further reading / More from...', or author book/course pitches\n"
        "4. Website UI chrome or boilerplate (e.g., 'Share this post', 'Leave a comment', 'Like / Restack', 'Listen to this post', copyright/footer notices)\n"
        "5. Image annotations, captions, photo credits, figure/chart captions, and alt-text (e.g., 'Figure 1: ...', 'Chart: ...', 'Source: ...', 'Photo by ...', 'Credit: ...', 'Getty Images', 'Shutterstock', 'Unsplash', 'Click to enlarge', standalone image descriptions/labels)\n\n"
        "CRITICAL: NEVER drop genuine article body paragraphs, examples, quotes, data, or conclusions. When in doubt, KEEP the paragraph.\n\n"
        'Return strict JSON only: {"is_financial": true, "topic_reason": "<short 5-12 word explanation>", "drop_indices": [int, ...], "reasons": {"<idx>": "<short reason>"}}\n\n'
        f"Paragraphs:\n{numbered}"
    )

    raw_json = ""
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            resp = await asyncio.to_thread(
                client.models.generate_content,
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0,
                ),
            )
            raw_json = (resp.text or "").strip()
            break
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                await asyncio.sleep(1.5)
    else:
        print(
            f"WARNING: Gemini filter failed for '{link_name}': {last_err}",
            file=sys.stderr,
        )
        return True, "fallback: API error", text, []

    try:
        payload = json.loads(raw_json)
        is_financial = bool(payload.get("is_financial", True))
        topic_reason = str(payload.get("topic_reason", "")).strip() or (
            "financial-related" if is_financial else "non-financial topic"
        )
        if not is_financial:
            return False, topic_reason, text, []

        raw_indices = payload.get("drop_indices", []) or []
        reasons = payload.get("reasons", {}) or {}
        drop_set = {
            int(i)
            for i in raw_indices
            if isinstance(i, int) or (isinstance(i, str) and i.isdigit())
        }
        drop_set = {i for i in drop_set if 0 <= i < len(paras)}
    except Exception as exc:
        print(
            f"WARNING: Invalid Gemini JSON for '{link_name}': {exc}",
            file=sys.stderr,
        )
        return True, "fallback: invalid JSON", text, []

    if not drop_set:
        return True, topic_reason, text, []

    kept = [p for i, p in enumerate(paras) if i not in drop_set]
    cleaned_text = "\n\n".join(kept).strip()
    orig_words = len(text.split())
    kept_words = len(cleaned_text.split())

    if (orig_words > 0 and (orig_words - kept_words) / orig_words >= 0.5) or (
        len(text) >= 200 and len(cleaned_text) < 100
    ):
        print(
            f"WARNING: Gemini cleaning guardrail triggered for '{link_name}' "
            f"(would drop {orig_words - kept_words}/{orig_words} words); keeping original.",
            file=sys.stderr,
        )
        return True, topic_reason, text, []

    removed_log = []
    for i in sorted(drop_set):
        reason = str(reasons.get(str(i), "promo/caption"))
        preview = paras[i][:80].replace("\n", " ")
        if len(paras[i]) > 80:
            preview += "..."
        removed_log.append(f"[{i}] ({reason}): {preview}")

    return True, topic_reason, cleaned_text, removed_log


async def process_item(
    sem: asyncio.Semaphore,
    client: httpx.AsyncClient,
    item: NewsletterItem,
    out_dir: Path,
    voice: str,
    skip_existing: bool = False,
    gemini_client: genai.Client | None = None,
    gemini_model: str = DEFAULT_GEMINI_MODEL,
    test_clean: bool = False,
) -> ConversionResult:
    """Fetch an article, check financial relevance, strip ads/captions via Gemini, and synthesize MP3."""
    mp3_path = out_dir / item.filename
    if not test_clean and skip_existing and mp3_path.exists() and mp3_path.stat().st_size > 1024:
        return ConversionResult(
            item=item,
            success=True,
            word_count=0,
            size_bytes=mp3_path.stat().st_size,
        )

    async with sem:
        try:
            html = await fetch_html(client, item.resolved_url)
            body_text = extract_article_text(html, item.title, item.link_name)
        except Exception as exc:
            return ConversionResult(item=item, success=False, error=str(exc))

        removed_ads: list[str] = []
        if gemini_client is not None:
            is_financial, topic_reason, body_text, removed_ads = (
                await clean_and_classify_with_gemini(
                    body_text, item.title, item.link_name, gemini_client, gemini_model
                )
            )
            if not is_financial:
                return ConversionResult(
                    item=item,
                    success=False,
                    skipped_reason=topic_reason,
                )

        speech_text = prepend_intro(body_text, item.title, item.link_name)

        if test_clean:
            return ConversionResult(
                item=item,
                success=True,
                word_count=len(speech_text.split()),
                size_bytes=0,
                removed_ads=removed_ads,
            )

        backoffs = (2, 5)
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                communicate = edge_tts.Communicate(speech_text, voice=voice)
                await communicate.save(str(mp3_path))
                if not mp3_path.exists() or mp3_path.stat().st_size <= 1024:
                    raise RuntimeError("Generated MP3 missing or <= 1024 bytes")
                return ConversionResult(
                    item=item,
                    success=True,
                    word_count=len(speech_text.split()),
                    size_bytes=mp3_path.stat().st_size,
                    removed_ads=removed_ads,
                )
            except Exception as exc:
                last_err = exc
                if attempt < len(backoffs):
                    await asyncio.sleep(backoffs[attempt])

        return ConversionResult(
            item=item,
            success=False,
            error=f"edge-tts failed after 3 attempts: {last_err}",
        )


def _strip_id3v2(data: bytes) -> bytes:
    """Strip a leading ID3v2 tag if present before concatenating MP3 frames."""
    if len(data) >= 10 and data[:3] == b"ID3":
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        offset = 10 + size
        if offset < len(data):
            return data[offset:]
    return data


def write_combined_m4as(out_dir: Path, results: list[ConversionResult]) -> list[Path]:
    """Merge each section's MP3s into an Apple-native M4A (3-Things.m4a, ICYMI.m4a)."""
    silence_frame = b"\xff\xf3\x64\xc4" + b"\x00" * 140
    pause_bytes = silence_frame * 62  # ~1.49s silence matching 24kHz 48kbps mono CBR

    combined_paths: list[Path] = []
    for section_slug in ("3-Things", "ICYMI"):
        section_results = [
            res for res in results if res.success and res.item.section_slug == section_slug
        ]
        if not section_results:
            continue
        tmp_mp3 = out_dir / f".{section_slug}.tmp.mp3"
        m4a_path = out_dir / f"{section_slug}.m4a"
        chunks: list[bytes] = []
        for idx, res in enumerate(section_results):
            if idx > 0:
                chunks.append(pause_bytes)
            chunks.append(_strip_id3v2((out_dir / res.item.filename).read_bytes()))
        try:
            tmp_mp3.write_bytes(b"".join(chunks))
            subprocess.run(
                [
                    "afconvert",
                    "-f",
                    "m4af",
                    "-d",
                    "aac",
                    "-b",
                    "64000",
                    str(tmp_mp3),
                    str(m4a_path),
                ],
                check=True,
            )
            combined_paths.append(m4a_path)
        finally:
            tmp_mp3.unlink(missing_ok=True)
    return combined_paths


def write_playlists(out_dir: Path, results: list[ConversionResult]) -> list[Path]:
    """Write separate M3U playlists for '3-Things' and 'ICYMI' preserving item order."""
    playlists: list[Path] = []
    for section_slug in ("3-Things", "ICYMI"):
        section_results = [
            res for res in results if res.success and res.item.section_slug == section_slug
        ]
        if not section_results:
            continue
        playlist_path = out_dir / f"{section_slug}.m3u"
        lines = ["#EXTM3U"]
        for res in section_results:
            it = res.item
            lines.append(f"#EXTINF:-1,{it.title} ({it.link_name})")
            lines.append(it.filename)
        playlist_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        playlists.append(playlist_path)
    return playlists


def prune_old_weeks(base_dir: Path, keep: int = 2) -> list[Path]:
    """Keep the newest `keep` YYYY-MM-DD folders in base_dir and remove all older ones."""
    if keep <= 0 or not base_dir.exists():
        return []
    dated_dirs: list[Path] = []
    for entry in base_dir.iterdir():
        if not entry.is_dir():
            continue
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.name):
            continue
        try:
            date.fromisoformat(entry.name)
        except ValueError:
            continue
        dated_dirs.append(entry)
    dated_dirs.sort(key=lambda p: p.name, reverse=True)
    removed: list[Path] = []
    for old_dir in dated_dirs[keep:]:
        shutil.rmtree(old_dir)
        removed.append(old_dir)
    return removed


async def run_async(args: argparse.Namespace) -> int:
    target_date = (
        date.fromisoformat(args.date) if args.date else datetime.now(CHICAGO_TZ).date()
    )
    matched = find_matching_email(args.sender, target_date)
    if not matched:
        # Differentiate no results vs none on date cleanly
        print(f"ABORT: No email from {args.sender} found for {target_date.isoformat()} (America/Chicago).")
        return 0

    msg, subject, date_hdr = matched
    html = extract_html_from_payload(msg.get("payload", {}))
    if not html:
        print(f"ABORT: Email '{subject}' ({date_hdr}) had no text/html body.")
        return 1

    items = parse_newsletter_items(html)
    if not items:
        print(f"ABORT: No items found in '3 Things' or 'ICYMI' for '{subject}' ({date_hdr}).")
        return 0

    if args.dry_run:
        print(f"Email: {subject} | Date: {date_hdr}")
        print(f"Parsed {len(items)} items:")
        for idx, it in enumerate(items, 1):
            print(f"{idx:2d}. [{it.section_display}] {it.filename} <- {it.resolved_url} ({it.title})")
        return 0

    out_dir = Path(args.output_dir) / target_date.isoformat()
    if not args.test_clean:
        out_dir.mkdir(parents=True, exist_ok=True)

    gemini_client: genai.Client | None = None
    gemini_model = DEFAULT_GEMINI_MODEL
    if not args.no_llm_clean:
        api_key, gemini_model = load_gemini_config(args.gemini_model)
        if api_key:
            gemini_client = genai.Client(api_key=api_key)
        else:
            print(
                "WARNING: GEMINI_API_KEY not found in env or ~/.zprofile; skipping Gemini ad cleaning.",
                file=sys.stderr,
            )

    sem = asyncio.Semaphore(3)
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        tasks = [
            process_item(
                sem,
                client,
                it,
                out_dir,
                args.voice,
                args.skip_existing,
                gemini_client=gemini_client,
                gemini_model=gemini_model,
                test_clean=args.test_clean,
            )
            for it in items
        ]
        results = list(await asyncio.gather(*tasks))

    if args.test_clean:
        print(f"Email: {subject} | Date: {date_hdr}")
        print(f"Gemini Filter & Cleaning Test (model={gemini_model}):")
        total_stripped = 0
        kept_articles = 0
        skipped_articles = 0
        for r in results:
            if not r.success and r.skipped_reason:
                skipped_articles += 1
                print(
                    f"  - {r.item.filename} [SKIPPED: non-financial — {r.skipped_reason}] | {r.item.title}"
                )
                continue
            if not r.success:
                print(f"  - {r.item.filename}: FETCH FAILED ({r.error})")
                continue
            kept_articles += 1
            count = len(r.removed_ads)
            total_stripped += count
            print(
                f"  - {r.item.filename} [FINANCIAL] ({r.word_count} kept words, {count} stripped):"
            )
            for entry in r.removed_ads:
                print(f"      * {entry}")
        print(
            f"\nSummary: {kept_articles} financial kept, {skipped_articles} non-financial skipped, "
            f"{total_stripped} ad/caption paragraphs stripped."
        )
        return 0

    playlist_paths = write_playlists(out_dir, results)
    combined_paths = write_combined_m4as(out_dir, results)

    icloud_target: Path | None = None
    icloud_warning: str | None = None
    if args.icloud_dir:
        icloud_base = Path(args.icloud_dir)
        if icloud_base.parent.exists():
            icloud_target = icloud_base / target_date.isoformat()
            shutil.copytree(out_dir, icloud_target, dirs_exist_ok=True)
        else:
            icloud_warning = f"WARNING: iCloud Drive root not found at {icloud_base.parent}; skipped iCloud sync."

    succeeded = [r for r in results if r.success]
    skipped_non_financial = [r for r in results if not r.success and r.skipped_reason]
    failed = [r for r in results if not r.success and not r.skipped_reason]

    removed_folders: list[Path] = []
    if succeeded:
        removed_folders.extend(prune_old_weeks(Path(args.output_dir), keep=args.keep_weeks))
        if icloud_target is not None:
            removed_folders.extend(prune_old_weeks(Path(args.icloud_dir), keep=args.keep_weeks))

    print(f"Email Subject: {subject}")
    print(f"Email Date: {date_hdr}")
    print(f"Output Folder: {out_dir}")
    if icloud_target is not None:
        print(f"iCloud Drive Folder: {icloud_target}")
    elif icloud_warning:
        print(icloud_warning)
    if removed_folders:
        print("Removed Old Folders:")
        for rf in removed_folders:
            print(f"  - {rf}")
    print("Playlists:")
    for pl in playlist_paths:
        print(f"  - {pl}")
    print("Combined Section M4As:")
    for cp in combined_paths:
        c_kb = cp.stat().st_size / 1024.0
        c_str = f"{c_kb / 1024.0:.2f} MB" if c_kb >= 1024 else f"{c_kb:.1f} KB"
        print(f"  - {cp} ({c_str})")
    print(f"\nGenerated MP3s ({len(succeeded)}/{len(results)}):")
    for r in succeeded:
        size_kb = r.size_bytes / 1024.0
        size_str = f"{size_kb / 1024.0:.2f} MB" if size_kb >= 1024 else f"{size_kb:.1f} KB"
        ad_note = f", {len(r.removed_ads)} ad/caption blocks stripped" if r.removed_ads else ""
        print(f"  - {r.item.filename} ({r.word_count} words, {size_str}{ad_note}) | {r.item.title}")

    if skipped_non_financial:
        print(f"\nSkipped Non-Financial Articles ({len(skipped_non_financial)}):")
        for r in skipped_non_financial:
            print(f"  - {r.item.filename} ({r.skipped_reason}) | {r.item.title}")

    if failed:
        print(f"\nFailed Links ({len(failed)}):")
        for r in failed:
            print(f"  - {r.item.filename} ({r.item.resolved_url}): {r.error}")

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert Rob Berger's Sunday newsletter '3 Things' and 'ICYMI' links into MP3 + M3U."
    )
    parser.add_argument(
        "--date",
        help="Target newsletter date YYYY-MM-DD in America/Chicago (default: today)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Base project directory where YYYY-MM-DD subfolder will be created",
    )
    parser.add_argument(
        "--icloud-dir",
        default=str(DEFAULT_ICLOUD_DIR),
        help="iCloud Drive directory to sync YYYY-MM-DD folder into (pass '' to disable)",
    )
    parser.add_argument(
        "--voice",
        default=DEFAULT_VOICE,
        help="edge-tts neural voice name",
    )
    parser.add_argument(
        "--sender",
        default=DEFAULT_SENDER,
        help="Expected newsletter sender email address",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse email and print items/URLs/filenames without fetching or generating audio",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip fetching/TTS if target MP3 already exists (> 1024 bytes)",
    )
    parser.add_argument(
        "--keep-weeks",
        type=int,
        default=2,
        help="Number of most recent YYYY-MM-DD folders to keep (default: 2, current + last week)",
    )
    parser.add_argument(
        "--no-llm-clean",
        action="store_true",
        help="Disable Gemini ad/promo paragraph stripping",
    )
    parser.add_argument(
        "--gemini-model",
        default=None,
        help="Override GEMINI_MODEL from env or ~/.zprofile (default: gemini-4-hydrogen)",
    )
    parser.add_argument(
        "--test-clean",
        action="store_true",
        help="Fetch, extract, and run Gemini ad-stripping without generating audio",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    return asyncio.run(run_async(args))


if __name__ == "__main__":
    sys.exit(main())
