#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "beautifulsoup4",
#   "edge-tts",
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
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import edge_tts
import httpx
import trafilatura
from bs4 import BeautifulSoup, Tag

CHICAGO_TZ = ZoneInfo("America/Chicago")
DEFAULT_OUTPUT_DIR = Path("/Users/ahuang/code/convert-rob-email-to-playlist")
DEFAULT_ICLOUD_DIR = (
    Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists"
)
DEFAULT_VOICE = "en-US-EmmaMultilingualNeural"
DEFAULT_SENDER = "rob@robberger.com"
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
    """Extract main article body text word-for-word using trafilatura with BS4 fallback."""
    extracted = trafilatura.extract(
        html,
        include_comments=False,
        include_tables=True,
        no_fallback=False,
        favor_recall=True,
    )
    text = (extracted or "").strip()

    if len(text) < 150:
        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "noscript"]):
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

    title_prefix = title.lower()[:30].strip()
    if title_prefix and title_prefix not in text[:200].lower():
        text = f"{title}. From {link_name}.\n\n{text}"

    return text


async def process_item(
    sem: asyncio.Semaphore,
    client: httpx.AsyncClient,
    item: NewsletterItem,
    out_dir: Path,
    voice: str,
    skip_existing: bool = False,
) -> ConversionResult:
    """Fetch an article, extract full text, and synthesize MP3 audio."""
    mp3_path = out_dir / item.filename
    if skip_existing and mp3_path.exists() and mp3_path.stat().st_size > 1024:
        return ConversionResult(
            item=item,
            success=True,
            word_count=0,
            size_bytes=mp3_path.stat().st_size,
        )

    async with sem:
        try:
            html = await fetch_html(client, item.resolved_url)
            speech_text = extract_article_text(html, item.title, item.link_name)
        except Exception as exc:
            return ConversionResult(item=item, success=False, error=str(exc))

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
    out_dir.mkdir(parents=True, exist_ok=True)

    sem = asyncio.Semaphore(3)
    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
        tasks = [
            process_item(sem, client, it, out_dir, args.voice, args.skip_existing)
            for it in items
        ]
        results = list(await asyncio.gather(*tasks))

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
    failed = [r for r in results if not r.success]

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
        print(f"  - {r.item.filename} ({r.word_count} words, {size_str}) | {r.item.title}")

    if failed:
        print(f"\nFailed/Skipped Links ({len(failed)}):")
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
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    return asyncio.run(run_async(args))


if __name__ == "__main__":
    sys.exit(main())
