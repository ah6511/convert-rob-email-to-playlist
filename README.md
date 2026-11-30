# Convert Rob Berger Newsletter to Audio Playlist

Fetches Rob Berger's Sunday Investor's Newsletter from Gmail, extracts the full text of each article linked under **3 Things** and **ICYMI**, skips non-financial articles and strips advertisements, promotional boilerplate, and image annotations/captions with Gemini, synthesizes them into spoken MP3/M4A audio files and M3U playlists, syncs them to iCloud Drive for iPhone playback, and prunes playlists older than two weeks.

## How It Works

1. **Fetch from Gmail**: Queries the Antigravity `gmail` plugin CLI (`gmail_go`) for an email from `rob@robberger.com` matching the target date (`America/Chicago`). Exits cleanly without creating files if no matching email is found.
2. **Parse Sections & Links**: Extracts ordered items from the **3 Things** and **ICYMI** sections of the HTML email and decodes base64-encoded destination URLs from Kit tracking links.
3. **Extract Full Article Text**: Fetches each article via `httpx` (with a `curl` fallback), strips HTML `<figcaption>` tags, and extracts the article body word-for-word using `trafilatura` (`include_images=False`, with a BeautifulSoup fallback and interstitial/block-page detection).
4. **Filter Non-Financial Articles & Strip Ads/Image Captions with Gemini**: Sends numbered paragraphs to Gemini (`google-genai`, defaulting to `gemini-4-hydrogen`) to:
   - **Check financial relevance**: Skips articles unrelated to personal finance, investing, taxes, retirement, healthcare costs, housing, or economics/markets.
   - **Clean remaining financial articles**: Drops only non-article paragraph indices (newsletter subscribe CTAs, sponsorships/affiliate disclosures, promotional resource/related-reading lists, UI chrome, and image annotations/captions/photo credits/chart labels) while preserving genuine article text verbatim. Includes a safety guardrail (`>= 50%` word drop or `< 100` chars) and falls back cleanly if the API is unavailable.
5. **Text-to-Speech**: Synthesizes each article to `<section-name>_<link-name>.mp3` using `edge-tts` (default voice: `en-US-EmmaMultilingualNeural`) with up to 3 concurrent workers and retry backoff.
6. **Build Playlists & Combined M4As**:
   - Writes `3-Things.m3u` and `ICYMI.m3u` preserving newsletter order.
   - Concatenates each section's MP3s with ~1.5s pauses between articles and packages them via macOS `afconvert` into Apple-native AAC files (`3-Things.m4a`, `ICYMI.m4a`) for reliable one-tap playback in iOS Files.
7. **Sync to iCloud Drive**: Copies the `YYYY-MM-DD/` output folder to `~/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists/YYYY-MM-DD/`.
8. **Prune Old Weeks**: Once at least one track succeeds, keeps only the newest `2` `YYYY-MM-DD` folders (configurable via `--keep-weeks`) in both the local output directory and iCloud Drive. Non-dated folders are left untouched.

## Prerequisites

### Required

- **macOS**: Uses built-in macOS command-line tools:
  - `afconvert` — required to package each section's concatenated MP3s into Apple-native AAC `.m4a` files
  - `curl` — HTTP fetch fallback when `httpx` fails or returns HTTP `>= 400`
  - `afinfo` — used for optional `.m4a` verification
- **[`uv`](https://docs.astral.sh/uv/)**: Runs `convert_newsletter.py` using its inline PEP 723 metadata (`Python >= 3.11`, `beautifulsoup4`, `edge-tts`, `google-genai`, `httpx`, `lxml`, `trafilatura`) with no manual virtualenv setup.
- **Antigravity `gmail` plugin CLI (`gmail_go`)**:
  - Uses the Go CLI bundled with the Antigravity `gmail` plugin (`gmail` skill), calling `gmail readonly search <query> --max 5 --json` and `gmail readonly get <msg_id> --json`.
  - Antigravity injects `gmail` onto the **agent's `PATH`** per session and handles Gmail read-only OAuth authentication automatically.
  - Because this CLI is managed by Antigravity (not installed on a normal shell `PATH`), invoke the workflow inside an Antigravity session or scheduled automation. Running standalone outside Antigravity requires replacing `run_gmail`/`find_matching_email` with a standalone Gmail API or IMAP client.
- **Internet access**: Required to fetch linked articles, synthesize speech via Microsoft Edge neural TTS (`edge-tts`), and call the Gemini API.
- **Target newsletter in Gmail**: An email from `rob@robberger.com` (overridable via `--sender`) received on the target date (`America/Chicago`) containing `3 Things` and/or `ICYMI` sections.

### Optional

- **Gemini API key (`GEMINI_API_KEY`)** *(recommended)*: Enables financial-relevance filtering and ad/promo/image-caption stripping via `google-genai`.
  - Optional `GEMINI_MODEL` overrides the default model (`gemini-4-hydrogen`), or pass `--gemini-model`.
  - Read from environment variables first, then `~/.zprofile`, `~/.zshenv`, and `~/.zshrc` in that order.
  - If unset (or if `--no-llm-clean` is passed), Gemini filtering and cleaning are skipped and all extracted articles are synthesized as-is.
- **iCloud Drive**: Syncs `YYYY-MM-DD/` to `~/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists` by default for iPhone Files playback. Automatically skipped with a warning if the iCloud Drive root is missing, or disabled with `--icloud-dir ""`.

## Usage

```bash
# Convert today's Sunday newsletter (America/Chicago)
uv run convert_newsletter.py

# Dry run: inspect parsed sections, filenames, and resolved URLs without fetching or TTS
uv run convert_newsletter.py --dry-run

# Test Gemini ad-stripping without generating audio files
uv run convert_newsletter.py --test-clean

# Convert a specific past Sunday (optionally skipping Gemini ad-stripping)
uv run convert_newsletter.py --date 2026-11-29 --no-llm-clean

# Rebuild .m3u / .m4a files and re-sync to iCloud Drive using existing MP3s
uv run convert_newsletter.py --skip-existing

# Customize voice and disable iCloud sync
uv run convert_newsletter.py --voice en-US-AndrewMultilingualNeural --icloud-dir ""
```

## CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--date` | Today (`America/Chicago`) | Target newsletter date in `YYYY-MM-DD` format |
| `--output-dir` | Project root (script directory) | Local base directory where `YYYY-MM-DD/` is created |
| `--icloud-dir` | `~/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists` | iCloud Drive sync target (pass `""` to disable) |
| `--voice` | `en-US-EmmaMultilingualNeural` | `edge-tts` neural voice name |
| `--sender` | `rob@robberger.com` | Expected newsletter sender email address |
| `--keep-weeks` | `2` | Number of most recent `YYYY-MM-DD` folders to retain (`<= 0` disables pruning) |
| `--no-llm-clean` | `false` | Disable Gemini financial filtering and ad/caption stripping |
| `--gemini-model` | `GEMINI_MODEL` or `gemini-4-hydrogen` | Override the Gemini model used for filtering/cleaning |
| `--test-clean` | `false` | Fetch, extract, and test Gemini filtering/cleaning without generating audio |
| `--dry-run` | `false` | Parse email and print items, URLs, and filenames without fetching or TTS |
| `--skip-existing` | `false` | Skip fetching and TTS when the target `.mp3` already exists (`> 1024` bytes) |

## Output Layout

Each successful run writes to `<output-dir>/YYYY-MM-DD/` (and mirrors to `<icloud-dir>/YYYY-MM-DD/`):

```text
YYYY-MM-DD/
├── 3-Things.m4a
├── 3-Things.m3u
├── 3-Things_<Link-Name>.mp3
├── ICYMI.m4a
├── ICYMI.m3u
└── ICYMI_<Link-Name>.mp3
```

Generated `YYYY-MM-DD/` directories and audio/playlist files (`*.mp3`, `*.m4a`, `*.m3u`) are excluded from version control in `.gitignore`.

> **Why `.m4a`?** On iOS, tapping an `.m3u` playlist in Apple Files only passes the playlist text file without granting sibling `.mp3` access, and third-party apps can claim `.mp3` files. The combined `3-Things.m4a` and `ICYMI.m4a` files play natively with a single tap in Apple Files.

## Verification

```bash
# Confirm Gmail access and email HTML parsing
uv run convert_newsletter.py --dry-run

# Test Gemini ad/promo stripping without modifying audio files
uv run convert_newsletter.py --test-clean

# Inspect generated AAC audio metadata on macOS
afinfo 2026-11-29/3-Things.m4a
afinfo 2026-11-29/ICYMI.m4a

# Verify iCloud Drive sync
ls -lh "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Rob-Berger-Playlists/2026-11-29"
```

## Project Structure

- `convert_newsletter.py` — Standalone PEP 723 script implementing Gmail fetch, article extraction, Gemini financial filtering and ad/caption stripping, TTS synthesis, playlist/M4A generation, iCloud sync, and weekly pruning.
- `.agents/skills/rob-berger-newsletter-playlist/SKILL.md` — Agent skill instructions for running and maintaining this workflow.
- `.gitignore` — Ignores generated dated output folders, audio/playlist artifacts, and local Python/macOS metadata.
