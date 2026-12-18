#!/usr/bin/env python3
"""Capture sharp keyframes from a YouTube video at specified timestamps without downloading the full video."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    add_common_yt_dlp_args,
    build_yt_dlp_base_cmd,
    find_binary,
    format_ffmpeg_time,
    format_file_timestamp,
    format_timestamp,
    is_bot_check_error,
    parse_timestamp,
    probe_image,
    run_cmd,
    slugify,
    youtube_timestamp_url,
)


def build_format_selector(max_height: int) -> str:
    """Prefer 720p..max_height HD streams (direct HTTP first, HLS fallback) before lower resolutions."""
    mh = max(240, int(max_height))
    min_hd = min(720, mh)
    return (
        f"bestvideo[height<={mh}][height>={min_hd}][protocol^=http][protocol!=m3u8_native][ext=mp4]/"
        f"bestvideo[height<={mh}][height>={min_hd}][protocol^=http][protocol!=m3u8_native]/"
        f"best[height<={mh}][height>={min_hd}][protocol^=http][protocol!=m3u8_native]/"
        f"bestvideo[height<={mh}][height>={min_hd}]/"
        f"best[height<={mh}][height>={min_hd}]/"
        f"bestvideo[height<={mh}]/"
        f"best[height<={mh}]/"
        f"best"
    )


def _parse_cli_token(token: str) -> Dict[str, Any]:
    """Parse '01:23' or '01:23|Architecture Diagram' into a normalized frame spec."""
    text = token.strip()
    if "|" in text:
        ts_part, label_part = text.split("|", 1)
        return {"time": parse_timestamp(ts_part.strip()), "label": label_part.strip()}
    return {"time": parse_timestamp(text), "label": ""}


def load_frame_specs(
    timestamps_csv: Optional[str],
    at_list: Optional[Sequence[str]],
    timestamps_json: Optional[str],
) -> List[Dict[str, Any]]:
    """Collect and normalize target frame specs from CLI flags and/or JSON."""
    specs: List[Dict[str, Any]] = []

    if timestamps_csv:
        for raw in timestamps_csv.split(","):
            raw = raw.strip()
            if raw:
                specs.append(_parse_cli_token(raw))

    if at_list:
        for raw in at_list:
            if raw and raw.strip():
                specs.append(_parse_cli_token(raw))

    if timestamps_json:
        p = Path(timestamps_json).expanduser()
        if p.is_file():
            raw_data = json.loads(p.read_text(encoding="utf-8"))
        else:
            raw_data = json.loads(timestamps_json)

        if isinstance(raw_data, dict):
            items = raw_data.get("frames") or raw_data.get("timestamps") or []
        elif isinstance(raw_data, list):
            items = raw_data
        else:
            raise ValueError("JSON timestamps input must be a list or an object containing 'frames'/'timestamps'.")

        for item in items:
            if isinstance(item, (str, int, float)):
                specs.append(_parse_cli_token(str(item)))
            elif isinstance(item, dict):
                raw_ts = (
                    item.get("time")
                    if item.get("time") is not None
                    else item.get("timestamp")
                    if item.get("timestamp") is not None
                    else item.get("ts")
                    if item.get("ts") is not None
                    else item.get("seconds")
                )
                if raw_ts is None:
                    raise ValueError(f"Missing time/timestamp/ts/seconds in JSON item: {item}")
                specs.append(
                    {
                        "time": parse_timestamp(raw_ts),
                        "label": str(item.get("label") or item.get("title") or "").strip(),
                        "name": str(item.get("name") or item.get("slug") or "").strip(),
                        "filename": str(item.get("filename") or "").strip(),
                    }
                )
            else:
                raise ValueError(f"Unsupported JSON frame item: {item!r}")

    if not specs:
        raise ValueError("No target timestamps provided. Use --timestamps, --at, or --timestamps-json.")

    return specs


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


def resolve_stream_info(
    url: str,
    format_selector: str,
    args: argparse.Namespace,
) -> Dict[str, Any]:
    """Resolve video stream URL, headers, and metadata with yt-dlp without downloading the video."""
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
        cmd.extend(["--skip-download", "--dump-single-json", "-f", format_selector, url])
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
        raise RuntimeError(f"Failed to resolve video stream: {_diagnose_yt_dlp_error(proc.stderr)}")

    info = json.loads(proc.stdout)

    # Selected format may be in requested_downloads[0], requested_formats[0], or top-level
    chosen: Dict[str, Any] = info
    req_formats = info.get("requested_formats")
    if isinstance(req_formats, list) and req_formats:
        # Pick the video stream from requested_formats
        for fmt in req_formats:
            if isinstance(fmt, dict) and fmt.get("vcodec") not in (None, "none"):
                chosen = fmt
                break
        else:
            chosen = req_formats[0]

    stream_url = chosen.get("url") or info.get("url") or ""
    http_headers = chosen.get("http_headers") or info.get("http_headers") or {}
    protocol = str(chosen.get("protocol") or info.get("protocol") or "")

    return {
        "video_id": str(info.get("id") or ""),
        "title": str(info.get("title") or ""),
        "duration": float(info.get("duration") or 0.0),
        "stream_url": str(stream_url),
        "http_headers": http_headers if isinstance(http_headers, dict) else {},
        "protocol": protocol,
        "format_id": str(chosen.get("format_id") or info.get("format_id") or ""),
        "width": chosen.get("width") or info.get("width"),
        "height": chosen.get("height") or info.get("height"),
        "vcodec": chosen.get("vcodec") or info.get("vcodec"),
        "extractor_args": effective_extractor_args,
    }


def _format_ffmpeg_headers(headers: Dict[str, Any]) -> str:
    lines: List[str] = []
    for k, v in headers.items():
        if v is None:
            continue
        k_clean = str(k).replace("\r", "").replace("\n", "").strip()
        v_clean = str(v).replace("\r", "").replace("\n", "").strip()
        if k_clean and v_clean:
            lines.append(f"{k_clean}: {v_clean}")
    return "\r\n".join(lines) + "\r\n" if lines else ""


def _build_ffmpeg_output_args(image_format: str, quality: int, max_width: Optional[int]) -> List[str]:
    out_args: List[str] = ["-frames:v", "1"]
    if max_width and max_width > 0:
        out_args.extend(["-vf", f"scale='min({max_width},iw)':-2"])
    fmt = image_format.lower()
    if fmt in ("jpg", "jpeg"):
        out_args.extend(["-q:v", str(max(1, min(31, quality)))])
    elif fmt == "webp":
        out_args.extend(["-quality", str(max(1, min(100, 100 - (quality - 1) * 3)))])
    return out_args


def capture_direct_seek(
    stream_url: str,
    http_headers: Dict[str, Any],
    target_sec: float,
    out_path: Path,
    *,
    image_format: str,
    quality: int,
    max_width: Optional[int],
    proxy: Optional[str],
    env: Dict[str, str],
    timeout: int = 45,
) -> Tuple[bool, str]:
    """Attempt fast HTTP range-request frame extraction directly via ffmpeg -ss."""
    if not stream_url:
        return False, "No direct stream URL resolved."

    ffmpeg = find_binary("ffmpeg")
    cmd: List[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]

    ff_env = env.copy()
    if proxy:
        ff_env["http_proxy"] = proxy
        ff_env["https_proxy"] = proxy

    header_blob = _format_ffmpeg_headers(http_headers)
    if header_blob:
        cmd.extend(["-headers", header_blob])

    cmd.extend(["-ss", format_ffmpeg_time(target_sec), "-i", stream_url])
    cmd.extend(_build_ffmpeg_output_args(image_format, quality, max_width))
    cmd.append(str(out_path))

    last_err = ""
    for attempt in range(2):
        try:
            proc = run_cmd(cmd, env=ff_env, timeout=timeout)
        except Exception as exc:
            last_err = f"Direct ffmpeg seek timed out or crashed: {exc}"
            if attempt == 0:
                time.sleep(0.5)
                continue
            return False, last_err

        if proc.returncode == 0:
            probe = probe_image(out_path, env=env)
            if probe.get("ok"):
                return True, ""
            last_err = f"Direct seek produced invalid image: {probe.get('error')}"
        else:
            last_err = f"Direct ffmpeg seek failed: {proc.stderr.strip() or f'exit {proc.returncode}'}"

        if attempt == 0:
            time.sleep(0.5)

    return False, last_err


def capture_via_download_sections(
    url: str,
    format_selector: str,
    target_sec: float,
    duration: float,
    out_path: Path,
    args: argparse.Namespace,
    env: Dict[str, str],
    extractor_args: Optional[str] = None,
) -> Tuple[bool, str]:
    """Fallback: download only a tiny ~4s section via yt-dlp --download-sections and extract the target frame."""
    pad_before = 2.0
    pad_after = 2.0
    sec_start = max(0.0, target_sec - pad_before)
    sec_end = target_sec + pad_after
    if duration > 0:
        sec_end = min(duration, max(sec_start + 1.0, sec_end))

    offset_in_clip = max(0.0, target_sec - sec_start)

    def _run_sections(ext_args: Optional[str], tmpdir: str):
        yt_cmd, yt_env = build_yt_dlp_base_cmd(
            proxy=args.proxy,
            cookies_from_browser=args.cookies_from_browser,
            cookies=args.cookies,
            js_runtimes=args.js_runtimes,
            extractor_args=ext_args,
            verbose=args.verbose,
        )
        clip_tmpl = str(Path(tmpdir) / "clip.%(ext)s")
        yt_cmd.extend(
            [
                "-f",
                format_selector,
                "--download-sections",
                f"*{sec_start:.3f}-{sec_end:.3f}",
                "-o",
                clip_tmpl,
                url,
            ]
        )
        return run_cmd(yt_cmd, env=yt_env, timeout=90)

    with tempfile.TemporaryDirectory(prefix="yt_sec_") as tmpdir:
        eff_ext_args = extractor_args or args.extractor_args
        try:
            proc = _run_sections(eff_ext_args, tmpdir)
            if (
                proc.returncode != 0
                and not eff_ext_args
                and not args.cookies_from_browser
                and not args.cookies
                and is_bot_check_error(proc.stderr)
            ):
                proc = _run_sections("youtube:player_client=web_embedded", tmpdir)
        except Exception as exc:
            return False, f"yt-dlp --download-sections timed out or crashed: {exc}"

        if proc.returncode != 0:
            return False, f"yt-dlp --download-sections failed: {_diagnose_yt_dlp_error(proc.stderr)}"

        clips = [p for p in Path(tmpdir).iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not clips:
            return False, "yt-dlp --download-sections produced no clip file."
        clip_path = clips[0]

        ffmpeg = find_binary("ffmpeg")
        # Try exact offset within the keyframe-aligned slice, then midpoint/start fallback
        for seek_offset in (offset_in_clip, max(0.0, offset_in_clip / 2.0), 0.0):
            ff_cmd: List[str] = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                format_ffmpeg_time(seek_offset),
                "-i",
                str(clip_path),
            ]
            ff_cmd.extend(_build_ffmpeg_output_args(args.image_format, args.quality, args.max_width))
            ff_cmd.append(str(out_path))
            ff_proc = run_cmd(ff_cmd, env=env, timeout=30)
            if ff_proc.returncode == 0:
                probe = probe_image(out_path, env=env)
                if probe.get("ok"):
                    return True, ""

        return False, "ffmpeg failed to extract a valid frame from downloaded section clip."


def _resolve_output_filename(
    index: int,
    spec: Dict[str, Any],
    target_sec: float,
    prefix: str,
    image_format: str,
) -> str:
    ext = image_format.lower().lstrip(".")
    explicit = spec.get("filename") or ""
    if explicit:
        p = Path(explicit)
        return p.name if p.suffix else f"{p.name}.{ext}"

    ts_tag = format_file_timestamp(target_sec)
    slug = slugify(spec.get("name") or spec.get("label") or "")
    if slug:
        return f"{prefix}_{index:02d}_{ts_tag}_{slug}.{ext}"
    return f"{prefix}_{index:02d}_{ts_tag}.{ext}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Capture sharp keyframes from a YouTube video at specified timestamps without full download."
    )
    parser.add_argument("url", help="YouTube video URL or video ID")
    parser.add_argument(
        "--timestamps",
        default=None,
        help="Comma-separated timestamps (e.g. '00:35,02:15,05:40' or '00:35|Intro,02:15|Architecture').",
    )
    parser.add_argument(
        "--at",
        action="append",
        default=None,
        help="Repeatable timestamp flag (e.g. --at '00:35|Intro' --at '02:15|Demo').",
    )
    parser.add_argument(
        "--timestamps-json",
        default=None,
        help="Path to JSON file or inline JSON array of timestamps / frame specs.",
    )
    parser.add_argument(
        "--out-dir",
        default="assets",
        help="Output directory for captured images (default: ./assets).",
    )
    parser.add_argument(
        "--prefix",
        default="frame",
        help="Filename prefix for captured images (default: frame).",
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=1080,
        help="Maximum video resolution height to select (default: 1080, prefers 720p-1080p).",
    )
    parser.add_argument(
        "--image-format",
        choices=("jpg", "png", "webp"),
        default="jpg",
        help="Output image format (default: jpg).",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=2,
        help="JPEG quality 1-31 (lower is sharper, default: 2).",
    )
    parser.add_argument(
        "--max-width",
        type=int,
        default=None,
        help="Optional max image width in pixels (keeps aspect ratio).",
    )
    parser.add_argument(
        "--method",
        choices=("auto", "direct", "sections"),
        default="auto",
        help="Frame capture strategy: auto (direct seek with --download-sections fallback), direct, or sections.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Parallel ffmpeg capture workers (1-8, default: 4).",
    )
    parser.add_argument(
        "--no-manifest",
        action="store_true",
        help="Do not write frames_manifest.json into --out-dir.",
    )
    add_common_yt_dlp_args(parser)
    args = parser.parse_args()

    try:
        specs = load_frame_specs(args.timestamps, args.at, args.timestamps_json)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cwd = Path.cwd().resolve()

    format_selector = build_format_selector(args.max_height)
    _, env = build_yt_dlp_base_cmd(
        proxy=args.proxy,
        cookies_from_browser=args.cookies_from_browser,
        cookies=args.cookies,
        js_runtimes=args.js_runtimes,
        verbose=args.verbose,
    )

    try:
        stream_info = resolve_stream_info(args.url, format_selector, args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    video_id = stream_info["video_id"]
    duration = float(stream_info["duration"] or 0.0)
    workers = max(1, min(8, int(args.workers)))

    def _capture_one(item: Tuple[int, Dict[str, Any]]) -> Dict[str, Any]:
        idx, spec = item
        req_sec = float(spec["time"])
        target_sec = req_sec
        clamped = False
        if duration > 0 and target_sec >= duration:
            target_sec = max(0.0, duration - 0.2)
            clamped = True

        filename = _resolve_output_filename(idx, spec, target_sec, args.prefix, args.image_format)
        out_path = out_dir / filename

        ok = False
        used_method = ""
        errors: List[str] = []

        if args.method in ("auto", "direct"):
            d_ok, d_err = capture_direct_seek(
                stream_info["stream_url"],
                stream_info["http_headers"],
                target_sec,
                out_path,
                image_format=args.image_format,
                quality=args.quality,
                max_width=args.max_width,
                proxy=args.proxy,
                env=env,
            )
            if d_ok:
                ok = True
                used_method = "direct_seek"
            else:
                errors.append(d_err)

        if not ok and args.method in ("auto", "sections"):
            s_ok, s_err = capture_via_download_sections(
                args.url,
                format_selector,
                target_sec,
                duration,
                out_path,
                args,
                env,
                extractor_args=stream_info.get("extractor_args"),
            )
            if s_ok:
                ok = True
                used_method = "download_sections"
            else:
                errors.append(s_err)

        probe = probe_image(out_path, env=env) if ok else {"ok": False}
        if ok and not probe.get("ok"):
            ok = False
            errors.append(str(probe.get("error") or "Post-capture probe failed"))

        try:
            rel_path = str(out_path.relative_to(cwd))
        except ValueError:
            rel_path = str(out_path)

        return {
            "index": idx,
            "ok": ok,
            "requested_seconds": req_sec,
            "captured_seconds": round(target_sec, 3),
            "clamped": clamped,
            "timestamp_str": format_timestamp(target_sec),
            "label": spec.get("label", ""),
            "filename": filename,
            "path": str(out_path),
            "relative_path": rel_path,
            "youtube_url": youtube_timestamp_url(video_id, target_sec),
            "method": used_method,
            "width": probe.get("width") if ok else None,
            "height": probe.get("height") if ok else None,
            "size_bytes": probe.get("size_bytes") if ok else None,
            "error": "; ".join(e for e in errors if e) if not ok else None,
        }

    indexed_specs = list(enumerate(specs, start=1))
    if workers == 1 or len(indexed_specs) <= 1:
        results = [_capture_one(item) for item in indexed_specs]
    else:
        with ThreadPoolExecutor(max_workers=min(workers, len(indexed_specs))) as pool:
            results = list(pool.map(_capture_one, indexed_specs))

    success_count = sum(1 for r in results if r["ok"])

    manifest = {
        "ok": success_count == len(specs),
        "video_id": video_id,
        "title": stream_info["title"],
        "duration": duration,
        "stream_format_id": stream_info["format_id"],
        "stream_resolution": (
            f"{stream_info['width']}x{stream_info['height']}"
            if stream_info.get("width") and stream_info.get("height")
            else None
        ),
        "stream_protocol": stream_info["protocol"],
        "out_dir": str(out_dir),
        "requested_count": len(specs),
        "captured_count": success_count,
        "frames": results,
    }

    if not args.no_manifest:
        manifest_path = out_dir / "frames_manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest["manifest_path"] = str(manifest_path)

    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if success_count > 0 and success_count == len(specs) else 1


if __name__ == "__main__":
    sys.exit(main())
