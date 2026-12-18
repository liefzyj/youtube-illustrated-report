---
name: youtube-illustrated-report
license: MIT
compatibility: Requires python3, yt-dlp, ffmpeg, ffprobe, and a JS runtime (deno or node).
description: >-
  Analyze YouTube videos and produce structured illustrated Markdown reports by
  fetching timestamped transcripts and chapters with zero video download,
  selecting key visual timestamps, capturing sharp keyframes via yt-dlp +
  ffmpeg without downloading the full video, visually inspecting every frame,
  and embedding local image links with clickable YouTube timestamp URLs. Output
  language follows the user's explicit request or defaults to the current
  conversation language using natural, idiomatic phrasing rather than literal
  translation. Trigger ONLY when the user provides a YouTube URL or asks to
  summarize, analyze, or turn a YouTube video into an illustrated report or
  notes. Do NOT trigger for general documents, articles, web pages, or
  non-YouTube media.
---

# YouTube Illustrated Report

Turn YouTube videos into illustrated Markdown reports without downloading the full video: fetch transcripts and chapters first, select high-value visual timestamps, capture HD keyframes in parallel, inspect every frame, and write a clean report.

## Scripts

Located in this skill's `scripts/` directory:

- `scripts/fetch_transcript.py` — fetches metadata, chapters, and a cleaned compact timestamped transcript (`--skip-download`).
- `scripts/capture_frames.py` — captures HD keyframes in parallel via `yt-dlp` + `ffmpeg` (direct seek with `--download-sections` fallback).
- `scripts/render_html.py` — compiles the Markdown report and local images into a single-file editorial HTML document with Base64-embedded images.

## Language & Style

1. **Output language**: Use the language requested by the user; otherwise match the current conversation language.
2. **Idiomatic writing**: When the video language differs from the report language, synthesize and express ideas naturally in the target language's domain register rather than translating word-for-word. Preserve full accuracy and detail, keep standard technical terms in their accepted form without cluttered parentheticals, and echo key on-screen labels or identifiers so readers can match text to screenshots.

## Workflow

### 1. Fetch Metadata, Chapters & Transcript

```bash
python3 "<skill_dir>/scripts/fetch_transcript.py" "<YOUTUBE_URL>" --out-dir "<scratch_dir>"
```

- Prefers manual subtitles in the video's original language, falls back to original-language ASR (skipping machine-translated tracks by default), strips VTT/SRT rolling duplicates, and writes `metadata.json` and compact `[MM:SS]` `transcript.txt` (with inline chapter markers). Pass `--langs` to request a specific language priority.
- Read `metadata.json` and `transcript.txt` with your file viewer (in line ranges for long videos).
- Runs login-free by default (automatically retries `web_embedded` if a proxy IP triggers YouTube bot-checks). Optional flags: `--cookies-from-browser chrome|safari|firefox|edge`, `--cookies <file>`, `--proxy <url>`.

### 2. Plan Structure & Select 6–12 Visual Timestamps

Outline the report by theme or chapter, then select **6–12** high-visual-value timestamps (3–6 for videos under 3 minutes; up to 12–15 for talks over 1 hour):

- **Include**: key slides and summaries, architecture or flow diagrams, charts/benchmarks/tables, code/terminal/UI states, and product close-ups. For progressively animated slides, target **2–5s before the slide ends** so all items are visible.
- **Skip**: talking heads (unless pointing to visuals), transitions/fades, intro logos, and subscribe outros.

### 3. Capture HD Keyframes

```bash
python3 "<skill_dir>/scripts/capture_frames.py" "<YOUTUBE_URL>" \
  --timestamps-json '[{"time":"01:12","name":"arch","label":"System Architecture"},{"time":"04:38","name":"bench","label":"Benchmark"}]' \
  --out-dir "<report_dir>/assets" \
  --max-height 1080 \
  --no-manifest
```

- Also accepts repeatable `--at "MM:SS|Label"` or `--timestamps "01:12,04:38"`.
- Uses 4 parallel `ffmpeg` workers by default (`--workers 4`) on 720p–1080p streams, falls back to `yt-dlp --download-sections` (±2s slice) if direct seek fails, verifies every frame with `ffprobe`, and prints the frame manifest JSON to stdout.
- To re-capture a single frame, pass `--timestamps-json '[{"time":"01:15","filename":"frame_01_01m12s_arch.jpg"}]'`.

### 4. Inspect Frames, Refine & Write Report

**Never embed an image without visually inspecting it first.**

1. **Visual review**: Inspect all captured frames in `assets/` using your multimodal file/image viewing tool (batching 5–6 images per turn when supported). Extract on-screen text, metrics, labels, and code to enrich the report and correct ASR proper-noun errors.
2. **Prune & refine**: Drop or re-capture blurry frames, transitions, occluded visuals, incomplete animated slides, or pure talking heads (adjust ±2s, or shift near slide end for progressive reveals). Re-inspect replaced frames and delete unused files from `assets/`.
3. **Output folder & naming**: Create a folder named after the **video's original title** (replacing only filesystem-illegal characters like `/` or `:` with `-`) in the user-specified location or current working directory. Place `<Original Video Title>.md`, `<Original Video Title>.html`, and `assets/` inside it, referencing images in Markdown with relative `./assets/...` paths.
4. **Report structure**:
   - Title and metadata block (original title, channel, duration, upload date, video URL)
   - Executive Summary / TL;DR (3–5 concise takeaways; include `TL;DR` or `Summary` in the heading so HTML renders it as a summary block)
   - Logically organized sections synthesizing narration with verified on-screen details
   - Embedded images with caption and clickable YouTube timestamp link:
     ```markdown
     ![System Architecture](./assets/frame_01_01m12s_arch.jpg)
     *Figure 1: System Architecture ([▶ 01:12](https://youtu.be/<VIDEO_ID>?t=72))*
     ```
   - Key Timeline Table with `[▶ MM:SS](https://youtu.be/<VIDEO_ID>?t=<sec>)` links
   - Actionable Takeaways / Next Steps
5. **Render single-file HTML & final check**:
   ```bash
   python3 "<skill_dir>/scripts/render_html.py" "<report_dir>/<Original Video Title>.md"
   ```
   This writes `<Original Video Title>.html` alongside the Markdown file with all images embedded, sticky TOC, lightbox zoom, and print styles. Verify all embedded links exist and were visually inspected, confirm natural phrasing throughout, and remove `<scratch_dir>`.

## Troubleshooting

| Issue | Resolution |
|---|---|
| `Sign in to confirm you're not a bot` / `LOGIN_REQUIRED` | Proxy IP flagged by YouTube. Scripts auto-retry `web_embedded`; if still blocked, pass `--cookies-from-browser chrome` (or `safari`/`firefox`/`edge`), `--cookies cookies.txt`, or switch `--proxy`. |
| HLS/DASH seek fails or yields blank frames | Auto-falls back to `--download-sections`, or force `--method sections`. |
| Subtitle language differs from report language | Keep the native-language transcript and adapt idiomatically instead of using YouTube auto-translate tracks. |
| No subtitles available | Inform the user and offer audio transcription (e.g., Whisper or another transcription tool). |
