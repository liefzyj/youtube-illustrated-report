#!/usr/bin/env python3
"""Shared helpers for the youtube-illustrated-report toolchain."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union


EXTRA_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin"))


def runtime_env() -> Dict[str, str]:
    """Return an environment dict with Homebrew / local bin directories on PATH."""
    env = os.environ.copy()
    current = env.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    prefix = [d for d in EXTRA_BIN_DIRS if os.path.isdir(d) and d not in parts]
    if prefix:
        env["PATH"] = os.pathsep.join(prefix + parts)
    return env


def find_binary(name: str) -> str:
    """Locate an executable on PATH or common install locations."""
    env = runtime_env()
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    raise FileNotFoundError(
        f"Required binary '{name}' not found on PATH ({env.get('PATH', '')})."
    )


def build_yt_dlp_base_cmd(
    *,
    proxy: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    cookies: Optional[str] = None,
    js_runtimes: Optional[str] = None,
    extractor_args: Optional[str] = None,
    verbose: bool = False,
) -> Tuple[List[str], Dict[str, str]]:
    """Build the base yt-dlp CLI command and environment."""
    env = runtime_env()
    yt_dlp = find_binary("yt-dlp")
    cmd: List[str] = [yt_dlp, "--no-playlist"]

    if not verbose:
        cmd.append("--no-warnings")

    # yt-dlp 2026+ uses deno by default when on PATH; fall back to node if deno is absent.
    if js_runtimes:
        cmd.extend(["--js-runtimes", js_runtimes])
    elif not shutil.which("deno", path=env.get("PATH")) and shutil.which("node", path=env.get("PATH")):
        cmd.extend(["--js-runtimes", "node"])

    if extractor_args:
        cmd.extend(["--extractor-args", extractor_args])

    if proxy is not None:
        cmd.extend(["--proxy", proxy])

    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])

    if cookies:
        cmd.extend(["--cookies", cookies])

    return cmd, env


def is_bot_check_error(stderr: str) -> bool:
    """Detect YouTube datacenter-IP unauthenticated login/bot-check responses."""
    lower = stderr.lower()
    return (
        "sign in to confirm" in lower
        or "not a bot" in lower
        or "login_required" in lower
    )


def add_common_yt_dlp_args(parser) -> None:
    """Register common yt-dlp network/auth CLI arguments on an argparse parser."""
    parser.add_argument(
        "--proxy",
        default=None,
        help="Optional proxy URL passed to yt-dlp (e.g. http://127.0.0.1:8080). Default: use system route or proxy env vars.",
    )
    parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="Optional browser name for yt-dlp cookies fallback (e.g. chrome, safari, edge). Default: disabled.",
    )
    parser.add_argument(
        "--cookies",
        default=None,
        help="Optional Netscape cookies.txt file path for yt-dlp.",
    )
    parser.add_argument(
        "--js-runtimes",
        default=None,
        help="Optional yt-dlp --js-runtimes value (default: auto-detect deno, fallback to node).",
    )
    parser.add_argument(
        "--extractor-args",
        default=None,
        help="Optional yt-dlp --extractor-args value (e.g. 'youtube:player_client=web_embedded').",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Keep yt-dlp warnings/diagnostic messages on stderr.",
    )


def parse_timestamp(value: Union[str, int, float]) -> float:
    """Parse seconds, MM:SS, HH:MM:SS, or 1h2m3s into non-negative float seconds."""
    if isinstance(value, (int, float)):
        secs = float(value)
        if secs < 0:
            raise ValueError(f"Timestamp cannot be negative: {value}")
        return secs

    text = str(value).strip()
    if not text:
        raise ValueError("Empty timestamp")

    # Handle pure numeric or trailing 's' (e.g. "95", "95.5", "95s")
    m_num = re.fullmatch(r"(\d+(?:\.\d+)?)s?", text, flags=re.IGNORECASE)
    if m_num:
        return float(m_num.group(1))

    # Handle 1h2m3.5s style
    m_hms_unit = re.fullmatch(
        r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?",
        text,
        flags=re.IGNORECASE,
    )
    if m_hms_unit and any(m_hms_unit.groups()):
        h = int(m_hms_unit.group(1) or 0)
        m = int(m_hms_unit.group(2) or 0)
        s = float(m_hms_unit.group(3) or 0.0)
        return h * 3600 + m * 60 + s

    # Handle MM:SS(.mmm) or HH:MM:SS(.mmm)
    parts = text.split(":")
    if 2 <= len(parts) <= 3:
        try:
            if len(parts) == 2:
                minutes = int(parts[0])
                seconds = float(parts[1])
                if minutes < 0 or seconds < 0:
                    raise ValueError(f"Invalid timestamp: {value}")
                return minutes * 60 + seconds
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = float(parts[2])
            if hours < 0 or minutes < 0 or seconds < 0:
                raise ValueError(f"Invalid timestamp: {value}")
            return hours * 3600 + minutes * 60 + seconds
        except ValueError as exc:
            raise ValueError(f"Invalid timestamp '{value}'") from exc

    raise ValueError(f"Unsupported timestamp format: '{value}'")


def format_timestamp(seconds: float) -> str:
    """Format seconds into MM:SS or H:MM:SS for human-readable transcripts and reports."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_ffmpeg_time(seconds: float) -> str:
    """Format seconds into HH:MM:SS.mmm for ffmpeg -ss."""
    secs = max(0.0, float(seconds))
    h = int(secs // 3600)
    rem = secs - h * 3600
    m = int(rem // 60)
    s = rem - m * 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def format_file_timestamp(seconds: float) -> str:
    """Format seconds into sortable filename-safe timestamp like 01m23s or 01h02m03s."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def youtube_timestamp_url(video_id: str, seconds: Optional[float] = None) -> str:
    """Return a clean clickable YouTube URL, optionally jumping to a timestamp."""
    if not video_id:
        return ""
    if seconds is None:
        return f"https://youtu.be/{video_id}"
    return f"https://youtu.be/{video_id}?t={max(0, int(round(seconds)))}"


def slugify(text: str, max_len: int = 36) -> str:
    """Create a filesystem-safe filename slug."""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", text.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_-")
    if not cleaned:
        return ""
    return cleaned[:max_len].rstrip("_-")


def run_cmd(
    cmd: Sequence[str],
    *,
    env: Optional[Dict[str, str]] = None,
    timeout: Optional[int] = 120,
) -> subprocess.CompletedProcess:
    """Run a subprocess capturing stdout/stderr as UTF-8 text."""
    return subprocess.run(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )


def probe_image(path: Path, env: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """Verify an extracted image via ffprobe and return its dimensions and file size."""
    if not path.is_file():
        return {"ok": False, "error": "File does not exist"}
    size = path.stat().st_size
    if size < 512:
        return {"ok": False, "error": f"Image file too small ({size} bytes)", "size_bytes": size}

    ffprobe = find_binary("ffprobe")
    proc = run_cmd(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,codec_name",
            "-of",
            "json",
            str(path),
        ],
        env=env or runtime_env(),
        timeout=20,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "error": f"ffprobe failed: {proc.stderr.strip() or 'unknown error'}",
            "size_bytes": size,
        }
    try:
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return {"ok": False, "error": "No video/image stream found by ffprobe", "size_bytes": size}
        s0 = streams[0]
        width = int(s0.get("width") or 0)
        height = int(s0.get("height") or 0)
        if width <= 0 or height <= 0:
            return {"ok": False, "error": f"Invalid dimensions {width}x{height}", "size_bytes": size}
        return {
            "ok": True,
            "width": width,
            "height": height,
            "codec": s0.get("codec_name", ""),
            "size_bytes": size,
        }
    except (json.JSONDecodeError, ValueError) as exc:
        return {"ok": False, "error": f"ffprobe parse error: {exc}", "size_bytes": size}
