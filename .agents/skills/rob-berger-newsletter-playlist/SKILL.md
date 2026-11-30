---
name: rob-berger-newsletter-playlist
description: >-
  Converts Rob Berger's Sunday Investor's Newsletter from Gmail into spoken
  MP3/M4A audio files and M3U playlists, syncs them to iCloud Drive for iPhone
  playback, and prunes playlists older than two weeks. Use when the user asks
  to convert Rob Berger's newsletter to audio, regenerate a week's playlist,
  change the TTS voice, sync playlists to iCloud Drive, or adjust weekly
  retention.
---

# Rob Berger Newsletter Audio Playlist

## Overview

Automates converting Rob Berger's Sunday newsletter (`rob@robberger.com`) into
listening-ready audio playlists:

1. Checks Gmail for an email from `rob@robberger.com` on the target Sunday date
   (`America/Chicago`); aborts without creating any files if missing.
2. Parses all links in the **`3 Things`** and **`ICYMI`** sections from the
   email HTML and resolves Kit tracking redirects.
3. Fetches each linked article and extracts the full article text word-for-word,
   pre-stripping `<figcaption>` image captions and excluding embedded images.
4. Uses Gemini (`google-genai`, reading `GEMINI_API_KEY` and `GEMINI_MODEL` from
   env or `~/.zprofile` / `~/.zshenv` / `~/.zshrc`, default `gemini-4-hydrogen`)
   to:
   - Skip articles that are **not** financial-related (general science, math,
     history, fiction lists, pop culture, or non-financial essays).
   - Strip non-article advertisements, sponsorships, newsletter subscribe CTAs,
     promotional resource blocks, UI chrome, and **image annotations/captions**
     (figure/chart captions, photo credits, alt-text) while keeping genuine
     article paragraphs verbatim.
5. Synthesizes each article as `<section-name>_<link-name>.mp3` using `edge-tts`
   (default voice: `en-US-EmmaMultilingualNeural`).
6. Builds two section M3U playlists (`3-Things.m3u`, `ICYMI.m3u`) and two
   one-tap playable Apple-native combined audio files (`3-Things.m4a`,
   `ICYMI.m4a`) with ~1.5s pauses between articles.
7. Syncs the dated `YYYY-MM-DD` folder to iCloud Drive (`Rob-Berger-Playlists`)
   for iPhone Files access.
8. Keeps only the 2 most recent `YYYY-MM-DD` folders (current week + last week)
   and removes all older dated folders from both the local project folder and
   iCloud Drive.

## Dependencies

- **`gmail` skill**: Required for Gmail OAuth sign-in and bootstrapping the
  `gmail` CLI onto `PATH` if `gmail` is not yet registered.
- **`uv`**: Executes [convert_newsletter.py](../../../convert_newsletter.py)
  using its inline PEP 723 dependencies (`beautifulsoup4`, `edge-tts`,
  `google-genai`, `httpx`, `lxml`, `trafilatura`).
- **Gemini API key (`GEMINI_API_KEY`)**: Read from environment variables or
  `~/.zprofile` (or `~/.zshenv` / `~/.zshrc`, along with optional `GEMINI_MODEL`,
  defaulting to `gemini-4-hydrogen`) for financial-relevance filtering and
  paragraph-level ad/image-caption stripping.
- **macOS `afconvert`**: Built-in macOS audio tool used to package each
  section's concatenated MP3 tracks into Apple-native `.m4a`.

## Quick Start

Run from the project root directory (`../../..` relative to this skill):

```bash
# Run for today's Sunday newsletter (America/Chicago)
uv run convert_newsletter.py

# Dry run: inspect parsed sections, filenames, and resolved URLs without TTS
uv run convert_newsletter.py --dry-run

# Test ad-stripping: fetch articles and inspect Gemini promo removal without TTS
uv run convert_newsletter.py --test-clean

# Run for a specific past Sunday
uv run convert_newsletter.py --date 2026-10-18

# Rebuild .m3u / .m4a and re-sync to iCloud Drive using existing MP3s
uv run convert_newsletter.py --skip-existing
```

## CLI Options

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--date` | Today (`America/Chicago`) | Target newsletter date (`YYYY-MM-DD`) |
| `--output-dir` | Project root (script directory) | Local base folder for `YYYY-MM-DD/` output |
| `--icloud-dir` | `~/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists` | iCloud Drive sync target (`""` to disable) |
| `--voice` | `en-US-EmmaMultilingualNeural` | `edge-tts` neural voice name |
| `--sender` | `rob@robberger.com` | Expected newsletter sender address |
| `--keep-weeks` | `2` | Number of newest `YYYY-MM-DD` folders to retain |
| `--no-llm-clean` | `false` | Disable Gemini financial filtering and ad/caption stripping |
| `--gemini-model` | `GEMINI_MODEL` or `gemini-4-hydrogen` | Override the Gemini model used for filtering/cleaning |
| `--test-clean` | `false` | Fetch, extract, and test Gemini filtering/cleaning without TTS |
| `--dry-run` | `false` | Parse email and print items/URLs without fetching or TTS |
| `--skip-existing` | `false` | Skip fetching/TTS when target `.mp3` already exists (`> 1024` bytes) |

## Output Layout & Naming Rules

Each successful Sunday run creates `./YYYY-MM-DD/` in the project root (or `<output-dir>/YYYY-MM-DD/`) and mirrors it to `~/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists/YYYY-MM-DD/`:

- **Individual article MP3s**: `<section-name>_<link-name>.mp3`
  - Example under `ICYMI` with link text `Elm Wealth` -> `ICYMI_Elm-Wealth.mp3`
  - Example under `3 Things` with link text `Can I Retire Yet?` -> `3-Things_Can-I-Retire-Yet.mp3`
- **Section playlists**: `3-Things.m3u` and `ICYMI.m3u`
- **One-tap iPhone audio**: `3-Things.m4a` and `ICYMI.m4a` (playable directly in iOS Files)
- **Weekly retention**: After at least one track succeeds, only the 2 newest `YYYY-MM-DD` folders are kept; older dated folders are deleted while non-dated folders (such as `Voice-Samples/`) are left untouched.

## Validation Steps

1. Run `--dry-run` and `--test-clean` from the project root to confirm Gmail access, HTML parsing, and Gemini ad-stripping:

   ```bash
   uv run convert_newsletter.py --dry-run
   uv run convert_newsletter.py --test-clean
   ```

2. Verify valid AAC `.m4a` output on macOS:

   ```bash
   afinfo ./YYYY-MM-DD/3-Things.m4a
   afinfo ./YYYY-MM-DD/ICYMI.m4a
   ```

3. Confirm iCloud Drive sync:

   ```bash
   ls -lh "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists/YYYY-MM-DD"
   ```

## Common Pitfalls

- **`gmail` not on `PATH`**: Bootstrap the CLI once per the `gmail` skill (`<SKILL_DIR>/scripts/gmail --version`), then use `gmail` directly. Never use `--max_results` or pipe `gmail` output to `grep`/`awk`.
- **`.m3u` and `.mp3` on iOS**: Tapping `.m3u` in Apple Files only passes that text file to third-party apps (without sibling `.mp3` permissions), and apps like Documents by Readdle may claim `.mp3`. Always generate `.m4a` (`3-Things.m4a`, `ICYMI.m4a`) for reliable one-tap playback on iPhone.
- **Retention safety**: `prune_old_weeks` only runs when at least one track succeeds, and only deletes directories strictly matching `YYYY-MM-DD`.
- **Scheduled automation**: This workflow powers the **Rob Berger Sunday Audio Playlist** (`rob-berger-sunday-playlist`) scheduled automation (Sundays at 10:00 AM `America/Chicago`).
