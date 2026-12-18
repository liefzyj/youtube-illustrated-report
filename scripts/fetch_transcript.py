#!/usr/bin/env python3
"""Fetch YouTube video metadata, chapters, and cleaned timestamped transcript (zero video download)."""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    add_common_yt_dlp_args,
    build_yt_dlp_base_cmd,
    format_timestamp,
    is_bot_check_error,
    parse_timestamp,
    run_cmd,
    youtube_timestamp_url,
)

LANG_ALIASES: Dict[str, Tuple[str, ...]] = {
    "zh-hans": ("zh-hans", "zh-cn", "zh-sg", "zh-hans-orig"),
    "zh-hant": ("zh-hant", "zh-tw", "zh-hk", "zh-mo", "zh-hant-orig"),
    "zh": ("zh", "zh-orig", "zh-hans", "zh-cn", "zh-hant", "zh-tw", "zh-hk"),
    "en": ("en", "en-orig", "en-us", "en-gb", "en-ca", "en-au"),
}

TIME_RANGE_RE = re.compile(
    r"^\s*(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)"
)
INLINE_TAG_RE = re.compile(r"<[^>]+>")
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _norm_lang(code: str) -> str:
    return code.strip().lower().replace("_", "-")


def _match_lang_key(requested: str, available_keys: Sequence[str]) -> Optional[str]:
    """Match a requested language code against available yt-dlp subtitle keys."""
    req = _norm_lang(requested)
    key_map = {_norm_lang(k): k for k in available_keys if _norm_lang(k) != "live_chat"}

    # 1. Exact match
    if req in key_map:
        return key_map[req]

    # 2. Known alias exact match (in preference order)
    for alias in LANG_ALIASES.get(req, ()):
        if alias in key_map:
            return key_map[alias]

    # 3. Prefix match (e.g. "en" -> "en-us" / "en-orig", prefer "-orig" first)
    prefix_matches = [
        orig_k
        for norm_k, orig_k in key_map.items()
        if norm_k.startswith(req + "-")
    ]
    if prefix_matches:
        prefix_matches.sort(key=lambda k: (0 if _norm_lang(k).endswith("-orig") else 1, len(k), k))
        return prefix_matches[0]

    return None


def _is_original_auto_track(key: str, formats: Any, video_lang: Optional[str]) -> bool:
    """Return True if an automatic_captions track appears to be original ASR rather than auto-translated."""
    norm_k = _norm_lang(key)
    if norm_k.endswith("-orig"):
        return True
    if isinstance(formats, list) and formats:
        urls = [str(f.get("url", "")) for f in formats if isinstance(f, dict)]
        if urls and all("tlang=" not in u for u in urls):
            return True
    if video_lang:
        vnorm = _norm_lang(video_lang)
        if norm_k == vnorm or norm_k.startswith(vnorm + "-") or vnorm.startswith(norm_k + "-"):
            if isinstance(formats, list):
                urls = [str(f.get("url", "")) for f in formats if isinstance(f, dict)]
                if not any("tlang=" in u for u in urls):
                    return True
    return False


def choose_subtitle_track(
    info: Dict[str, Any],
    preferred_langs: Sequence[str],
    allow_auto_translate: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """Select best subtitle track. Returns (source_type, lang_key) where source_type is 'manual' or 'auto'."""
    manual: Dict[str, Any] = info.get("subtitles") or {}
    auto: Dict[str, Any] = info.get("automatic_captions") or {}
    video_lang: Optional[str] = info.get("language")

    manual_keys = [k for k in manual.keys() if _norm_lang(k) != "live_chat"]
    auto_keys = [k for k in auto.keys() if _norm_lang(k) != "live_chat"]
    orig_auto_keys = [k for k in auto_keys if _is_original_auto_track(k, auto.get(k), video_lang)]

    # When no explicit --langs priority is provided, prefer the video's original language first
    # so the agent receives native-language text rather than machine-translated captions.
    effective_langs: List[str] = [x for x in preferred_langs if x]
    if not effective_langs:
        if video_lang:
            effective_langs.append(video_lang)
            base_lang = _norm_lang(video_lang).split("-", 1)[0]
            if base_lang and base_lang != _norm_lang(video_lang):
                effective_langs.append(base_lang)

    # Pass 1: Manual subtitles in preferred language order
    for lang in effective_langs:
        matched = _match_lang_key(lang, manual_keys)
        if matched:
            return "manual", matched

    # Pass 2: Original-language automatic captions in preferred language order
    for lang in effective_langs:
        matched = _match_lang_key(lang, orig_auto_keys)
        if matched:
            return "auto", matched

    # Pass 3: Any automatic caption (including machine-translated) only when explicitly allowed
    if allow_auto_translate and preferred_langs:
        for lang in preferred_langs:
            matched = _match_lang_key(lang, auto_keys)
            if matched:
                return "auto", matched

    # Pass 4: Fallback to any available manual subtitle, then any original-language auto caption
    if manual_keys:
        matched_en = _match_lang_key("en", manual_keys)
        return "manual", matched_en or manual_keys[0]
    if orig_auto_keys:
        matched_en = _match_lang_key("en", orig_auto_keys)
        return "auto", matched_en or orig_auto_keys[0]
    if allow_auto_translate and auto_keys:
        return "auto", auto_keys[0]

    return None, None


def _parse_cue_time(raw: str) -> float:
    return parse_timestamp(raw.strip().replace(",", "."))


def _clean_caption_line(line: str) -> str:
    text = INLINE_TAG_RE.sub("", line)
    text = html.unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_vtt_or_srt(content: str) -> List[Tuple[float, float, List[str]]]:
    """Parse WebVTT or SRT text into a list of (start_sec, end_sec, cleaned_lines)."""
    cues: List[Tuple[float, float, List[str]]] = []
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i].strip()
        # Skip VTT headers/metadata/comments/styles
        if not line or line.startswith(("WEBVTT", "Kind:", "Language:")):
            i += 1
            continue
        if line.startswith(("NOTE", "STYLE", "REGION")):
            i += 1
            while i < n and lines[i].strip():
                i += 1
            continue

        m = TIME_RANGE_RE.match(line)
        if not m:
            # Possibly cue index (SRT) or cue identifier (VTT) followed by time range
            if i + 1 < n and TIME_RANGE_RE.match(lines[i + 1].strip()):
                i += 1
                m = TIME_RANGE_RE.match(lines[i].strip())
            else:
                i += 1
                continue

        assert m is not None
        start = _parse_cue_time(m.group(1))
        end = _parse_cue_time(m.group(2))
        i += 1

        cue_lines: List[str] = []
        while i < n and lines[i].strip():
            cleaned = _clean_caption_line(lines[i])
            if cleaned:
                cue_lines.append(cleaned)
            i += 1

        if cue_lines:
            cues.append((start, end, cue_lines))

    return cues


def _strip_word_overlap(prev_text: str, curr_text: str) -> str:
    """If curr_text starts with a trailing overlap of prev_text, return only the new suffix."""
    if not prev_text or not curr_text:
        return curr_text

    # Character-level check for CJK or exact suffix-prefix
    p_low = prev_text.lower()
    c_low = curr_text.lower()
    if c_low == p_low:
        return ""

    # Word-based overlap (handles English/space-separated rolling captions cleanly)
    p_words = prev_text.split()
    c_words = curr_text.split()
    if len(p_words) >= 2 and len(c_words) >= 2:
        max_k = min(len(p_words), len(c_words))
        for k in range(max_k, 1, -1):
            if [w.lower() for w in p_words[-k:]] == [w.lower() for w in c_words[:k]]:
                return " ".join(c_words[k:]).strip()

    # Character-based overlap for CJK rolling captions (at least 4 chars)
    if CJK_CHAR_RE.search(prev_text) and CJK_CHAR_RE.search(curr_text):
        max_len = min(len(prev_text), len(curr_text))
        for k in range(max_len, 3, -1):
            if prev_text[-k:] == curr_text[:k]:
                return curr_text[k:].strip()

    return curr_text


def deduplicate_cues(cues: Sequence[Tuple[float, float, List[str]]]) -> List[Dict[str, Any]]:
    """Remove rolling/duplicate YouTube VTT lines while preserving earliest accurate timestamps."""
    segments: List[Dict[str, Any]] = []

    for start, end, cue_lines in cues:
        for line in cue_lines:
            if not line:
                continue

            if segments:
                prev = segments[-1]
                prev_text = prev["text"]
                # Exact repeat
                if line == prev_text:
                    prev["end"] = max(prev["end"], end)
                    continue
                # Progressive extension of previous line
                if line.startswith(prev_text):
                    prev["text"] = line
                    prev["end"] = max(prev["end"], end)
                    continue
                # Previous line already contains this shorter flash/rolling line
                if prev_text.endswith(line) or prev_text.startswith(line):
                    prev["end"] = max(prev["end"], end)
                    continue

                # Check second-to-last line in 2-line rolling windows
                if len(segments) >= 2 and line == segments[-2]["text"]:
                    continue

                # Strip suffix-prefix overlap with previous line
                trimmed = _strip_word_overlap(prev_text, line)
                if not trimmed:
                    prev["end"] = max(prev["end"], end)
                    continue
                line = trimmed

            segments.append({"start": start, "end": end, "text": line})

    return segments


def _join_texts(a: str, b: str) -> str:
    if not a:
        return b
    if not b:
        return a
    # Avoid inserting spaces between CJK characters
    if CJK_CHAR_RE.search(a[-1]) and CJK_CHAR_RE.search(b[0]):
        return a + b
    return a + " " + b


def compact_segments(
    segments: Sequence[Dict[str, Any]],
    chapters: Sequence[Dict[str, Any]],
    *,
    max_block_seconds: float = 15.0,
    max_block_chars: int = 260,
    merge_gap: float = 2.5,
) -> List[Dict[str, Any]]:
    """Merge short caption fragments into compact token-efficient timestamped blocks."""
    if not segments:
        return []

    chapter_starts = sorted(float(c.get("start_time", 0.0)) for c in chapters if c.get("start_time") is not None)

    def _chapter_idx(ts: float) -> int:
        idx = -1
        for i, cs in enumerate(chapter_starts):
            if ts + 0.5 >= cs:
                idx = i
            else:
                break
        return idx

    blocks: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_ch = -1

    for seg in segments:
        s_start = float(seg["start"])
        s_end = float(seg["end"])
        s_text = str(seg["text"]).strip()
        if not s_text:
            continue
        seg_ch = _chapter_idx(s_start)

        if cur is None:
            cur = {"start": s_start, "end": s_end, "text": s_text}
            cur_ch = seg_ch
            continue

        gap = s_start - float(cur["end"])
        span = s_end - float(cur["start"])
        combined_len = len(cur["text"]) + 1 + len(s_text)
        ends_sentence = bool(re.search(r"[.!?。！？]$", cur["text"]))

        should_split = (
            seg_ch != cur_ch
            or gap > merge_gap
            or combined_len > max_block_chars
            or (span >= max_block_seconds and ends_sentence)
            or span >= max_block_seconds * 1.4
        )

        if should_split:
            blocks.append(cur)
            cur = {"start": s_start, "end": s_end, "text": s_text}
            cur_ch = seg_ch
        else:
            cur["text"] = _join_texts(cur["text"], s_text)
            cur["end"] = max(float(cur["end"]), s_end)

    if cur is not None:
        blocks.append(cur)

    return blocks


def render_transcript_text(
    meta: Dict[str, Any],
    blocks: Sequence[Dict[str, Any]],
) -> str:
    """Render compact header + chapters + timestamped transcript text."""
    lines: List[str] = []
    lines.append(f"# {meta.get('title') or 'Untitled Video'}")
    lines.append("")
    lines.append(f"- URL: {meta.get('url', '')}")
    lines.append(f"- Channel: {meta.get('channel') or meta.get('uploader') or 'Unknown'}")
    lines.append(f"- Duration: {meta.get('duration_str', '00:00')} ({meta.get('duration', 0)}s)")
    if meta.get("upload_date"):
        ud = str(meta["upload_date"])
        if len(ud) == 8 and ud.isdigit():
            ud = f"{ud[:4]}-{ud[4:6]}-{ud[6:]}"
        lines.append(f"- Upload Date: {ud}")
    if meta.get("subtitle_lang"):
        lines.append(
            f"- Subtitle: {meta['subtitle_lang']} ({meta.get('subtitle_source', 'unknown')})"
        )
    else:
        lines.append("- Subtitle: none")

    chapters = meta.get("chapters") or []
    if chapters:
        lines.append("")
        lines.append("## Chapters")
        for ch in chapters:
            st = float(ch.get("start_time", 0.0))
            title = str(ch.get("title") or "").strip()
            lines.append(f"- [{format_timestamp(st)}] {title}")

    lines.append("")
    lines.append("## Transcript")
    if not blocks:
        lines.append("(No subtitle text available for this video.)")
        return "\n".join(lines) + "\n"

    # Emit inline chapter headers as timestamps pass chapter start times
    sorted_chapters = sorted(
        chapters, key=lambda c: float(c.get("start_time", 0.0))
    )
    ch_ptr = 0

    for blk in blocks:
        ts = float(blk["start"])
        while ch_ptr < len(sorted_chapters) and float(sorted_chapters[ch_ptr].get("start_time", 0.0)) <= ts + 1.0:
            ch = sorted_chapters[ch_ptr]
            ch_ts = format_timestamp(float(ch.get("start_time", 0.0)))
            ch_title = str(ch.get("title") or "").strip()
            lines.append("")
            lines.append(f"### [{ch_ts}] {ch_title}")
            ch_ptr += 1
        lines.append(f"[{format_timestamp(ts)}] {blk['text']}")

    return "\n".join(lines) + "\n"


def _diagnose_yt_dlp_error(stderr: str) -> str:
    lower = stderr.lower()
    if "sign in to confirm" in lower or "not a bot" in lower or "login_required" in lower:
        return (
            "YouTube requested sign-in / bot verification on this exit IP. "
            "Retry with `--cookies-from-browser chrome` (or `safari`/`firefox`/`edge`), "
            "`--cookies /path/to/cookies.txt`, or switch to a cleaner proxy node."
        )
    if "http error 429" in lower or "too many requests" in lower:
        return "YouTube returned HTTP 429 (rate limited). Wait briefly, switch proxy node, or pass `--cookies-from-browser`."
    return stderr.strip() or "yt-dlp command failed."


def fetch_metadata(url: str, args: argparse.Namespace) -> Tuple[Dict[str, Any], Optional[str]]:
    """Fetch metadata JSON. Returns (info_dict, effective_extractor_args)."""
    effective_extractor_args = args.extractor_args

    def _attempt(ext_args: Optional[str]):
        cmd, env = build_yt_dlp_base_cmd(
            proxy=args.proxy,
            cookies_from_browser=args.cookies_from_browser,
            cookies=args.cookies,
            js_runtimes=args.js_runtimes,
            extractor_args=ext_args,
            verbose=args.verbose,
        )
        cmd.extend(["--skip-download", "--dump-single-json", url])
        return run_cmd(cmd, env=env, timeout=120)

    proc = _attempt(effective_extractor_args)
    if (
        proc.returncode != 0
        and not effective_extractor_args
        and not args.cookies_from_browser
        and not args.cookies
        and is_bot_check_error(proc.stderr)
    ):
        fallback_args = "youtube:player_client=web_embedded"
        retry = _attempt(fallback_args)
        if retry.returncode == 0:
            proc = retry
            effective_extractor_args = fallback_args

    if proc.returncode != 0:
        raise RuntimeError(f"Failed to fetch metadata: {_diagnose_yt_dlp_error(proc.stderr)}")
    try:
        return json.loads(proc.stdout), effective_extractor_args
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Failed to parse yt-dlp JSON output: {exc}") from exc


def _fetch_subtitle_from_info_url(
    info: Dict[str, Any],
    source_type: str,
    lang_key: str,
    proxy: Optional[str] = None,
) -> Optional[Tuple[str, str]]:
    """Fast path: fetch VTT/SRT directly from the signed URL already returned in yt-dlp metadata JSON."""
    tracks = (info.get("subtitles") if source_type == "manual" else info.get("automatic_captions")) or {}
    formats = tracks.get(lang_key)
    if not isinstance(formats, list) or not formats:
        return None

    # Prefer vtt, then srt
    preferred = []
    for want_ext in ("vtt", "srt"):
        for item in formats:
            if isinstance(item, dict) and str(item.get("ext", "")).lower() == want_ext and item.get("url"):
                preferred.append((f".{want_ext}", str(item["url"])))

    if not preferred:
        return None

    headers = {"User-Agent": "Mozilla/5.0"}
    info_headers = info.get("http_headers")
    if isinstance(info_headers, dict):
        for k, v in info_headers.items():
            if k and v:
                headers[str(k)] = str(v)

    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    for ext, sub_url in preferred:
        try:
            req = urllib.request.Request(sub_url, headers=headers)
            with opener.open(req, timeout=30) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            if body.strip():
                return ext, body
        except Exception:
            continue
    return None


def download_subtitle_text(
    url: str,
    info: Dict[str, Any],
    source_type: str,
    lang_key: str,
    args: argparse.Namespace,
    extractor_args: Optional[str] = None,
) -> Tuple[str, str]:
    """Download subtitle without downloading video. Uses signed metadata URL first, then yt-dlp fallback."""
    # Fast path: use signed timedtext URL from metadata JSON (no second YouTube extraction)
    if not args.cookies_from_browser and not args.cookies:
        fast = _fetch_subtitle_from_info_url(info, source_type, lang_key, proxy=args.proxy)
        if fast is not None:
            return fast

    def _run_yt_dlp(ext_args: Optional[str], tmpdir: str):
        cmd, env = build_yt_dlp_base_cmd(
            proxy=args.proxy,
            cookies_from_browser=args.cookies_from_browser,
            cookies=args.cookies,
            js_runtimes=args.js_runtimes,
            extractor_args=ext_args,
            verbose=args.verbose,
        )
        out_tmpl = str(Path(tmpdir) / "sub.%(ext)s")
        cmd.append("--skip-download")
        cmd.append("--write-subs" if source_type == "manual" else "--write-auto-subs")
        cmd.extend(
            [
                "--sub-langs",
                lang_key,
                "--sub-format",
                "vtt/srt/best",
                "-o",
                out_tmpl,
                url,
            ]
        )
        return run_cmd(cmd, env=env, timeout=120)

    with tempfile.TemporaryDirectory(prefix="yt_sub_") as tmpdir:
        eff_ext_args = extractor_args or args.extractor_args
        proc = _run_yt_dlp(eff_ext_args, tmpdir)
        if (
            proc.returncode != 0
            and not eff_ext_args
            and not args.cookies_from_browser
            and not args.cookies
            and is_bot_check_error(proc.stderr)
        ):
            proc = _run_yt_dlp("youtube:player_client=web_embedded", tmpdir)

        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to download subtitle ({source_type}:{lang_key}): {_diagnose_yt_dlp_error(proc.stderr)}"
            )

        candidates = sorted(
            [
                p
                for p in Path(tmpdir).iterdir()
                if p.is_file() and p.suffix.lower() in (".vtt", ".srt")
            ],
            key=lambda p: (0 if p.suffix.lower() == ".vtt" else 1, p.name),
        )
        if not candidates:
            all_files = [p.name for p in Path(tmpdir).iterdir()]
            raise RuntimeError(
                f"Subtitle download completed but no .vtt/.srt file was produced (found: {all_files})."
            )
        chosen = candidates[0]
        return chosen.suffix.lower(), chosen.read_text(encoding="utf-8", errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch YouTube metadata, chapters, and cleaned timestamped transcript without downloading video."
    )
    parser.add_argument("url", help="YouTube video URL or video ID")
    parser.add_argument(
        "--out-dir",
        default=".",
        help="Directory to write metadata.json and transcript.txt (default: current directory).",
    )
    parser.add_argument(
        "--langs",
        default=None,
        help="Optional comma-separated subtitle language priority (e.g. 'en,zh-Hans'). Default: prefer the video's original language.",
    )
    parser.add_argument(
        "--allow-auto-translate",
        action="store_true",
        help="Allow fallback to YouTube machine-translated auto captions if native tracks are unavailable.",
    )
    parser.add_argument(
        "--raw-lines",
        action="store_true",
        help="Do not compact into multi-sentence blocks; emit every deduplicated caption line.",
    )
    parser.add_argument(
        "--max-block-seconds",
        type=float,
        default=15.0,
        help="Target max duration per transcript block when compacting (default: 15.0).",
    )
    parser.add_argument(
        "--max-block-chars",
        type=int,
        default=260,
        help="Max characters per transcript block when compacting (default: 260).",
    )
    parser.add_argument(
        "--merge-gap",
        type=float,
        default=2.5,
        help="Split transcript block when silence gap exceeds this many seconds (default: 2.5).",
    )
    add_common_yt_dlp_args(parser)
    args = parser.parse_args()

    preferred_langs = [x.strip() for x in args.langs.split(",") if x.strip()] if args.langs else []
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        info, effective_extractor_args = fetch_metadata(args.url, args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    video_id = str(info.get("id") or "")
    duration = int(round(float(info.get("duration") or 0)))
    chapters_raw = info.get("chapters") or []
    chapters = [
        {
            "start_time": float(c.get("start_time", 0.0)),
            "end_time": float(c.get("end_time", 0.0)) if c.get("end_time") is not None else None,
            "start_str": format_timestamp(float(c.get("start_time", 0.0))),
            "title": str(c.get("title") or "").strip(),
            "url": youtube_timestamp_url(video_id, float(c.get("start_time", 0.0))),
        }
        for c in chapters_raw
        if isinstance(c, dict)
    ]

    source_type, lang_key = choose_subtitle_track(
        info,
        preferred_langs,
        allow_auto_translate=args.allow_auto_translate,
    )

    subtitle_error: Optional[str] = None
    blocks: List[Dict[str, Any]] = []
    raw_cue_count = 0
    dedup_line_count = 0

    if source_type and lang_key:
        try:
            _, sub_content = download_subtitle_text(
                args.url, info, source_type, lang_key, args, extractor_args=effective_extractor_args
            )
            cues = parse_vtt_or_srt(sub_content)
            raw_cue_count = len(cues)
            deduped = deduplicate_cues(cues)
            dedup_line_count = len(deduped)
            if args.raw_lines:
                blocks = deduped
            else:
                blocks = compact_segments(
                    deduped,
                    chapters,
                    max_block_seconds=args.max_block_seconds,
                    max_block_chars=args.max_block_chars,
                    merge_gap=args.merge_gap,
                )
        except Exception as exc:
            subtitle_error = str(exc)

    manual_langs = sorted(k for k in (info.get("subtitles") or {}).keys() if _norm_lang(k) != "live_chat")
    auto_dict = info.get("automatic_captions") or {}
    orig_auto_langs = sorted(
        k
        for k in auto_dict.keys()
        if _norm_lang(k) != "live_chat" and _is_original_auto_track(k, auto_dict.get(k), info.get("language"))
    )

    description = str(info.get("description") or "").strip()
    meta: Dict[str, Any] = {
        "video_id": video_id,
        "title": info.get("title") or "",
        "url": info.get("webpage_url") or youtube_timestamp_url(video_id),
        "short_url": youtube_timestamp_url(video_id),
        "channel": info.get("channel") or info.get("uploader") or "",
        "channel_url": info.get("channel_url") or info.get("uploader_url") or "",
        "upload_date": info.get("upload_date") or "",
        "duration": duration,
        "duration_str": format_timestamp(duration),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "language": info.get("language"),
        "thumbnail": info.get("thumbnail") or "",
        "chapters": chapters,
        "subtitle_source": source_type,
        "subtitle_lang": lang_key,
        "subtitle_error": subtitle_error,
        "available_manual_langs": manual_langs,
        "available_orig_auto_langs": orig_auto_langs,
        "raw_cue_count": raw_cue_count,
        "dedup_line_count": dedup_line_count,
        "transcript_block_count": len(blocks),
        "description": description[:4000],
    }

    metadata_path = out_dir / "metadata.json"
    transcript_path = out_dir / "transcript.txt"

    metadata_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    transcript_text = render_transcript_text(meta, blocks)
    transcript_path.write_text(transcript_text, encoding="utf-8")

    summary = {
        "ok": True,
        "video_id": video_id,
        "title": meta["title"],
        "channel": meta["channel"],
        "duration": duration,
        "duration_str": meta["duration_str"],
        "url": meta["url"],
        "chapters_count": len(chapters),
        "subtitle_source": source_type,
        "subtitle_lang": lang_key,
        "subtitle_error": subtitle_error,
        "transcript_blocks": len(blocks),
        "transcript_chars": len(transcript_text),
        "metadata_path": str(metadata_path),
        "transcript_path": str(transcript_path),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
