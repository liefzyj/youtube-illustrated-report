# youtube-illustrated-report

Agent Skill and zero-dependency Python CLI toolchain for turning YouTube videos into illustrated Markdown reports: **fetch transcripts and chapters with zero video download -> select key visual timestamps -> capture HD keyframes in parallel without downloading the full video -> visually inspect every frame -> write a clean, idiomatic report**.

Output language follows the user's explicit request or defaults to the current conversation language, using natural idiomatic phrasing rather than literal translation. Reports are saved inside a folder named after the video's original title containing `<Original Video Title>.md`, a portable single-file `<Original Video Title>.html` (with all images embedded), and `assets/`.

---

## 1. Repository Layout

- `SKILL.md` — Agent Skill definition (`name: youtube-illustrated-report`)
- `scripts/_common.py` — Shared helpers (binary lookup, timestamp parsing/formatting, `yt-dlp` base options, `ffprobe` validation)
- `scripts/fetch_transcript.py` — Fetches metadata, chapters, and cleaned compact timestamped transcripts (`--skip-download`)
- `scripts/capture_frames.py` — Parallel HD keyframe capture via `yt-dlp` + `ffmpeg` (direct seek with `--download-sections` fallback)
- `scripts/render_html.py` — Compiles the Markdown report and `./assets/` into a single-file editorial HTML document (Base64 images, sticky TOC, lightbox zoom, adaptive light/dark theme, print styles)
- `sync-skills.sh` — Installs/syncs `SKILL.md`, `LICENSE`, and `scripts/` to agent skill directories and validates frontmatters
- `LICENSE` — MIT License

---

## 2. Dependencies

| Dependency | Install Examples | Role |
|---|---|---|
| `yt-dlp` | macOS: `brew install yt-dlp` / Linux: `pipx install yt-dlp` / Windows: `winget install yt-dlp.yt-dlp` | Metadata/subtitle extraction, stream resolution, section fallback |
| `ffmpeg` / `ffprobe` | macOS: `brew install ffmpeg` / Linux: `sudo apt install ffmpeg` / Windows: `winget install Gyan.FFmpeg` | Frame-accurate seeking and output image verification |
| `deno` or `node` | Installed with `yt-dlp` on Homebrew, or install `deno` / `node` | JS challenge runtime for YouTube extraction |
| `python3` (3.9+) | System Python (stdlib only, zero pip packages required) | Runs `fetch_transcript.py` and `capture_frames.py` |

---

## 3. Installing the Skill

Install into any agent's skills directory (for example `~/.agents/skills`, `~/.claude/skills`, or `~/.gemini/config/skills`):

```bash
# Install to a specific skills root
./sync-skills.sh --target ~/.agents/skills

# Or install to multiple roots at once
./sync-skills.sh --target ~/.gemini/config/skills --target ~/.agents/skills

# With no flags, auto-detects existing standard global skill directories
./sync-skills.sh
```

---

## 4. CLI Usage

### 4.1 Fetch Transcript & Metadata (Zero Video Traffic)

```bash
python3 ./scripts/fetch_transcript.py \
  "https://www.youtube.com/watch?v=<VIDEO_ID>" \
  --out-dir ./work
```

Key behavior:
- Runs `yt-dlp --skip-download` (no audio/video downloaded).
- Subtitle selection order: **original-language manual subtitles -> original-language ASR -> any manual subtitle -> any original-language ASR** (machine-translated captions are skipped by default; pass `--langs "en,ja"` to override priority or `--allow-auto-translate` to permit translated tracks).
- Reuses signed subtitle URLs from metadata JSON, strips VTT/SRT rolling duplicates and markup, and merges lines into compact `[MM:SS]` blocks aligned to chapter boundaries (`--raw-lines` disables merging).
- Writes `metadata.json` and `transcript.txt`, printing a summary JSON to stdout.

### 4.2 Capture HD Keyframes (No Full Download)

```bash
# Inline JSON (prints manifest JSON to stdout; --no-manifest keeps assets/ clean)
python3 ./scripts/capture_frames.py \
  "https://www.youtube.com/watch?v=<VIDEO_ID>" \
  --timestamps-json '[{"time":"01:12","name":"arch","label":"System Architecture"},{"time":"04:38","name":"bench","label":"Benchmark"}]' \
  --out-dir ./assets \
  --max-height 1080 \
  --no-manifest

# Repeatable CLI flags
python3 ./scripts/capture_frames.py \
  "https://www.youtube.com/watch?v=<VIDEO_ID>" \
  --at "00:35|Overview" \
  --at "02:15|Architecture" \
  --out-dir ./assets
```

Key behavior:
- Resolves the video stream once, preferring 720p–1080p HD streams, then captures frames in parallel (`--workers 4` default, range `1-8`) using `ffmpeg -ss <ts> -i <url> -frames:v 1`.
- Retries transient HTTP 403/network errors and falls back to `yt-dlp --download-sections "*<t-2>-<t+2>"` if direct seek fails (`--method sections` forces slice mode).
- Validates every captured image with `ffprobe` and outputs full frame metadata JSON to stdout (and `frames_manifest.json` unless `--no-manifest` is passed).

### 4.3 Render Single-File Editorial HTML

```bash
python3 ./scripts/render_html.py "./<Original Video Title>/<Original Video Title>.md"
```

Key behavior:
- Writes `<Original Video Title>.html` next to the Markdown file (override with `-o`).
- Deterministically maps standard Markdown blocks (title, metadata blockquote, `TL;DR`/`Summary` section, headings, callouts, figure + italic caption, timestamp links, tables, lists, code blocks) into a clean publication-style single HTML file with Base64-embedded images, sticky TOC, click-to-zoom `<dialog>` lightbox, system light/dark mode, and print/PDF styling.

### 4.4 Network & Auth Fallback Options

Both scripts run login-free by default (automatically using system routes or proxy environment variables, with built-in `youtube:player_client=web_embedded` fallback when datacenter proxy IPs trigger YouTube bot-checks):

- `--proxy <URL>`: Explicit proxy URL (e.g., `http://127.0.0.1:8080`).
- `--cookies-from-browser <browser>`: Browser cookie fallback (`chrome`, `safari`, `firefox`, `edge`).
- `--cookies <path>`: Netscape `cookies.txt` file path.
- `--js-runtimes <spec>`: Override JS runtime detection (default: `deno`, fallback `node`).
- `--extractor-args <spec>`: Custom `yt-dlp` extractor args.

---

## 5. License

MIT — see [LICENSE](./LICENSE).
