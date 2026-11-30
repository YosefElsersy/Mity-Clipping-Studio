#!/usr/bin/env python3
"""Batch-compose Instagram Reels with an auto-sized blurred background.

Project layout (relative to this script):
  input/reels/*                 Source reels (square, portrait, or landscape)
  input/rejected/*              Videos rejected during preflight
  input/assets/greenscreen.mp4  VAVADA green-screen watermark video
  input/assets/cover.jpg        Image used for output frame 0 only
  output/                       Processed videos
  logs/                         FFmpeg logs

Examples:
  python3 process_videos.py --test --force       # one sample only
  python3 process_videos.py --batch              # every video; skip existing outputs
  python3 process_videos.py --batch --force      # every video; replace existing outputs

Composition:
- Output is always 1080x1920 (9:16), 30 FPS, H.264.
- Exact 9:16 inputs fill the canvas edge-to-edge without changing aspect ratio.
- Other aspect ratios are preserved in full and centered over a blurred,
  darkened, full-screen copy of that reel. Square 1:1 inputs therefore become
  a sharp 1080x1080 centered video with blurred fill above and below.
- The greenscreen watermark is keyed to transparency and overlaid near the top.
- watermark.png is overlaid near the bottom, inside the vertical-video safe area.
- A subtle contrast/saturation/brightness grade is applied to the source composition.
- cover.jpg replaces frame zero only; it does not add duration.
- Original reel audio is retained when present.
- Output duration is capped to the source Reel duration; a longer watermark clip
  cannot add frozen frames at the end.

The script never modifies source files. Existing output files are skipped unless
--force is supplied. A new output replaces an old one only after encoding succeeds.
--test processes the first eligible input; --batch processes all eligible inputs (9 seconds or longer).
Videos shorter than 9 seconds are moved into input/rejected before rendering.
Files whose video stream or duration cannot be verified are also moved there for manual review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
REELS_DIR = ROOT / "input" / "reels"
REJECTED_DIR = ROOT / "input" / "rejected"
ASSETS_DIR = ROOT / "input" / "assets"
OVERLAY_FILE = ASSETS_DIR / "greenscreen.mp4"
COVER_FILE = ASSETS_DIR / "cover.jpg"
WATERMARK_FILE = ASSETS_DIR / "watermark.png"
OUTPUT_DIR = ROOT / "output"
LOG_DIR = ROOT / "logs"
SUPPORTED_SUFFIXES = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".webm"}
OUT_W = 1080
OUT_H = 1920
OUT_FPS = 30
TARGET_AR = OUT_W / OUT_H
MIN_REEL_DURATION_SECONDS = 9.0
PROCESSING_MANIFEST_FILE = ROOT / "processing_manifest.json"
PROCESSING_MANIFEST_VERSION = 1


def run_probe(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate,sample_aspect_ratio,display_aspect_ratio,sample_rate,channels",
        "-of", "json", str(path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path.name}: {result.stderr.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse ffprobe output for {path.name}") from exc


def media_duration(probe: dict[str, Any]) -> float:
    try:
        return float(probe.get("format", {}).get("duration", 0.0))
    except (TypeError, ValueError):
        return 0.0


def is_duration_eligible(duration: float) -> bool:
    """Return True only when a video meets the mandatory 9-second minimum."""
    return duration >= MIN_REEL_DURATION_SECONDS


def first_video_stream(probe: dict[str, Any]) -> dict[str, Any]:
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "video":
            return stream
    raise RuntimeError("No video stream found.")


def has_audio(probe: dict[str, Any]) -> bool:
    return any(s.get("codec_type") == "audio" for s in probe.get("streams", []))


def move_to_rejected(source: Path) -> Path:
    """Move a rejected input to input/rejected without overwriting any file."""
    REJECTED_DIR.mkdir(parents=True, exist_ok=True)
    destination = REJECTED_DIR / source.name
    if destination.exists():
        index = 1
        while True:
            destination = REJECTED_DIR / f"{source.stem}__rejected_{index:03d}{source.suffix}"
            if not destination.exists():
                break
            index += 1
    source.rename(destination)
    return destination


def validate_inputs() -> None:
    missing = [p for p in (REELS_DIR, OVERLAY_FILE, COVER_FILE, WATERMARK_FILE) if not p.exists()]
    if missing:
        lines = "\n".join(f"  - {p}" for p in missing)
        raise FileNotFoundError(f"Required input path(s) not found:\n{lines}")
    if not REELS_DIR.is_dir():
        raise NotADirectoryError(f"Reels path is not a directory: {REELS_DIR}")


def _extract_rgb_frame(path: Path, timestamp: float, width: int, height: int) -> bytes:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, timestamp):.3f}",
        "-i", str(path), "-frames:v", "1", "-an", "-sn", "-dn",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    result = subprocess.run(cmd, capture_output=True, check=False)
    expected = width * height * 3
    if result.returncode != 0 or len(result.stdout) != expected:
        detail = result.stderr.decode("utf-8", errors="replace")[-1200:]
        raise RuntimeError(
            f"Could not sample a frame from {path.name} at {timestamp:.2f}s. {detail}"
        )
    return result.stdout


def detect_key_color(path: Path) -> str:
    """Estimate green-screen background RGB from several outer-border samples."""
    probe = run_probe(path)
    stream = first_video_stream(probe)
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    duration = media_duration(probe)
    if width < 16 or height < 16 or duration <= 0:
        raise RuntimeError("Green-screen video has invalid dimensions or duration.")

    timestamps = sorted({
        min(max(duration * fraction, 0.05), max(0.05, duration - 0.05))
        for fraction in (0.08, 0.25, 0.50, 0.75, 0.92)
    })
    border_x = max(3, int(width * 0.08))
    border_y = max(3, int(height * 0.06))
    sampled: list[tuple[int, int, int]] = []
    step = 3

    for timestamp in timestamps:
        frame = _extract_rgb_frame(path, timestamp, width, height)
        for y in range(0, height, step):
            for x in range(0, width, step):
                if not (x < border_x or x >= width - border_x or y < border_y or y >= height - border_y):
                    continue
                offset = (y * width + x) * 3
                r, g, b = frame[offset], frame[offset + 1], frame[offset + 2]
                if g >= 35 and g > r * 1.18 and g > b * 1.12:
                    sampled.append((r, g, b))

    if len(sampled) < 100:
        raise RuntimeError(
            "Could not confidently detect green in the outer border of greenscreen.mp4. "
            "Make sure the green background reaches the frame edges, or use --key-color 0xRRGGBB."
        )

    red = int(statistics.median(pixel[0] for pixel in sampled))
    green = int(statistics.median(pixel[1] for pixel in sampled))
    blue = int(statistics.median(pixel[2] for pixel in sampled))
    return f"0x{red:02X}{green:02X}{blue:02X}"


def build_filter_graph(
    args: argparse.Namespace, key_color: str, source_ar: float, reel_duration: float
) -> tuple[str, str]:
    """Return a duration-bounded filter graph and a description of the reel layout."""
    duration_text = f"{reel_duration:.6f}"
    if abs(source_ar - TARGET_AR) <= args.portrait_tolerance:
        # A true 9:16 Reel needs no background fill: scale it to the canvas
        # while preserving the full image and avoiding any crop or distortion.
        base = (
            "[0:v]"
            f"trim=duration={duration_text},setpts=PTS-STARTPTS,"
            f"scale={OUT_W}:{OUT_H}:flags=lanczos,"
            f"setsar=1,fps={OUT_FPS}"
            "[base]"
        )
        layout = "native 9:16: full-screen, aspect ratio preserved"
    else:
        # Fill the canvas using a blurred/dimmed copy, then place the complete
        # sharp original in the largest rectangle that fits the 9:16 canvas.
        # A square source becomes 1080x1080 in the middle, with blurred fill
        # above and below. Wider/taller non-9:16 sources are treated likewise.
        base = (
            "[0:v]"
            f"trim=duration={duration_text},setpts=PTS-STARTPTS,split=2[bgsrc][fgsrc];"
            f"[bgsrc]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={OUT_W}:{OUT_H},boxblur={args.background_blur}:2,"
            f"eq=brightness={args.background_brightness:.3f}:saturation={args.background_saturation:.3f},"
            f"setsar=1,fps={OUT_FPS}[bg];"
            f"[fgsrc]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease:"
            f"force_divisible_by=2:flags=lanczos,setsar=1,fps={OUT_FPS}[sharp];"
            "[bg][sharp]overlay=x=(W-w)/2:y=(H-h)/2:shortest=1:format=auto[base]"
        )
        layout = "blurred full-screen background + complete sharp original centered"

    # Apply a restrained, natural-looking grade to the video composition only.
    # Brand overlays and the cover remain unchanged by this filter.
    graded = (
        "[base]"
        f"eq=contrast={args.color_contrast:.3f}:"
        f"saturation={args.color_saturation:.3f}:"
        f"brightness={args.color_brightness:.3f}[graded]"
    )

    # Keep the successful VAVADA watermark sizing/positioning. Convert to RGBA
    # before RGB colorkey so FFmpeg has an alpha channel to remove the green.
    foreground = (
        "[1:v]"
        f"trim=duration={duration_text},setpts=PTS-STARTPTS,fps=30,"
        f"scale={args.overlay_width}:-2:flags=lanczos,"
        "format=rgba,"
        f"colorkey={key_color}:{args.similarity:.3f}:{args.blend:.3f},"
        "format=yuva444p[fg]"
    )

    overlay_x = "(W-w)/2" if args.overlay_x == "center" else args.overlay_x
    composite = (
        f"[graded][fg]overlay=x={overlay_x}:y={args.overlay_y}:"
        "eof_action=repeat:shortest=0:format=auto,"
        f"trim=duration={duration_text},setpts=PTS-STARTPTS[comp]"
    )

    # Cover image replaces output frame 0 only; no extra duration is added.
    cover = (
        f"[2:v]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={OUT_W}:{OUT_H},setsar=1,format=rgba[cover]"
    )
    first_frame = (
        "[comp][cover]overlay=0:0:enable='eq(n,0)':"
        "eof_action=repeat:shortest=0:format=auto,"
        f"trim=duration={duration_text},setpts=PTS-STARTPTS,"
        "scale=in_range=full:out_range=tv,setparams=range=limited[covered]"
    )

    # The MITY/Penguiny creator mark is a transparent portrait PNG. Keep it
    # small and very subtle in the lower-left safe area, away from the right-side
    # Reel controls. It is composited after the cover and remains visible on frame 0.
    bottom_watermark = (
        f"[3:v]scale={args.watermark_width}:-2:flags=lanczos,format=rgba,"
        f"colorchannelmixer=aa={args.watermark_opacity:.3f}[wm]"
    )
    watermark_overlay = (
        f"[covered][wm]overlay=x={args.watermark_x}:"
        f"y=H-h-{args.watermark_bottom_margin}:shortest=1:format=auto,"
        "format=yuv420p,setparams=range=limited[outv]"
    )
    return ";".join((base, graded, foreground, composite, cover, first_frame, bottom_watermark, watermark_overlay)), layout



def sha256_file(path: Path) -> str:
    """Return a content fingerprint; filenames and output renames do not matter."""
    digest = hashlib.sha256()
    with path.open("rb") as source_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def save_processing_manifest(state: dict[str, Any]) -> None:
    """Atomically persist successful processing fingerprints."""
    PROCESSING_MANIFEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = PROCESSING_MANIFEST_FILE.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    temporary.replace(PROCESSING_MANIFEST_FILE)


def load_processing_manifest() -> dict[str, Any]:
    """Load the processing history; fail closed if legacy outputs need adoption."""
    if not PROCESSING_MANIFEST_FILE.exists():
        existing_outputs = [
            item for item in OUTPUT_DIR.iterdir()
            if item.is_file() and item.suffix.lower() in SUPPORTED_SUFFIXES
        ] if OUTPUT_DIR.is_dir() else []
        if existing_outputs:
            raise RuntimeError(
                f"Found {len(existing_outputs)} existing output video(s), but no processing manifest. "
                "Run bootstrap_processing_manifest.py once to adopt the previously processed inputs "
                "before using Option 2 or Option 3. No video was processed."
            )
        state = {
            "version": PROCESSING_MANIFEST_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "processed": {},
            "legacy_adoption": None,
        }
        save_processing_manifest(state)
        return state

    try:
        state = json.loads(PROCESSING_MANIFEST_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("version") != PROCESSING_MANIFEST_VERSION:
            raise ValueError("Unsupported processing manifest version.")
        if not isinstance(state.get("processed"), dict):
            raise ValueError("The processed-fingerprint table is invalid.")
        return state
    except Exception as exc:
        raise RuntimeError(
            f"Cannot read processing manifest {PROCESSING_MANIFEST_FILE}: {exc}. "
            "Do not delete it until its processing history has been reviewed."
        ) from exc


def record_processed_source(
    state: dict[str, Any], reel: Path, output: Path, fingerprint: str
) -> None:
    state.setdefault("processed", {})[fingerprint] = {
        "source_name": reel.name,
        "output_name": output.name,
        "status": "processed",
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save_processing_manifest(state)


def output_path_for(reel: Path) -> Path:
    return OUTPUT_DIR / f"{reel.stem}_processed.mp4"


def process_one(
    reel: Path,
    args: argparse.Namespace,
    processing_state: dict[str, Any],
    fingerprint: str,
    base_probe: dict[str, Any] | None = None,
) -> Path | None:
    if not args.force and fingerprint in processing_state.get("processed", {}):
        print(f"Skipping (source fingerprint already processed): {reel.name}")
        return None

    output = output_path_for(reel)
    temp_output = output.with_name(f"{output.stem}.partial{output.suffix}")
    log_path = LOG_DIR / f"{reel.stem}_ffmpeg.log"

    # Validate duration before checking existing outputs. Even force mode must
    # never render a source shorter than the mandatory minimum.
    base_probe = base_probe if base_probe is not None else run_probe(reel)
    duration = media_duration(base_probe)
    if duration <= 0:
        raise RuntimeError(f"Could not determine a valid duration for {reel.name}")
    if not is_duration_eligible(duration):
        raise RuntimeError(
            f"Rejected: {reel.name} is {duration:.3f}s; minimum is "
            f"{MIN_REEL_DURATION_SECONDS:.1f}s."
        )

    if output.exists() and not args.force:
        print(f"Skipping (matching output already exists): {output.name}")
        record_processed_source(processing_state, reel, output, fingerprint)
        return None

    source_stream = first_video_stream(base_probe)
    source_w = int(source_stream.get("width") or 0)
    source_h = int(source_stream.get("height") or 0)
    if source_w <= 0 or source_h <= 0:
        raise RuntimeError(f"Invalid video dimensions for {reel.name}: {source_w}x{source_h}")
    source_ar = source_w / source_h

    key_color = args.key_color if args.key_color != "auto" else detect_key_color(OVERLAY_FILE)
    graph, layout = build_filter_graph(args, key_color, source_ar, duration)

    cmd = [
        "ffmpeg", "-hide_banner", "-y", "-i", str(reel), "-stream_loop", "-1", "-i", str(OVERLAY_FILE), "-i", str(COVER_FILE),
        "-loop", "1", "-framerate", str(OUT_FPS), "-i", str(WATERMARK_FILE),
        "-filter_complex", graph,
        "-map", "[outv]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
        "-pix_fmt", "yuv420p", "-r", str(OUT_FPS), "-fps_mode", "cfr",
        "-c:a", "aac", "-b:a", args.audio_bitrate,
        "-movflags", "+faststart", "-map_metadata", "0",
        # Hard cap the output to the reel's probed duration. This prevents a
        # longer greenscreen/watermark asset from extending the finished Reel.
        "-t", f"{duration:.6f}",
        "-progress", "pipe:1", "-nostats", str(temp_output),
    ]

    print(f"\nProcessing: {reel.name}")
    print(f"Input dimensions: {source_w}x{source_h} (aspect ratio {source_ar:.5f})")
    print(f"Reel layout: {layout}")
    print(f"Detected chroma key color: {key_color}")
    print(f"Top overlay width: {args.overlay_width}px; position y={args.overlay_y}px")
    print(
        f"Bottom watermark: {args.watermark_width}px wide, "
        f"x={args.watermark_x}px, {args.watermark_bottom_margin}px bottom margin, "
        f"{args.watermark_opacity:.0%} opacity"
    )
    print(
        f"Color grade: contrast {args.color_contrast:.2f}, "
        f"saturation {args.color_saturation:.2f}, "
        f"brightness {args.color_brightness:+.3f}"
    )
    print(f"RGB colorkey similarity: {args.similarity:.2f} | edge blend: {args.blend:.2f}")
    print(f"Target: {OUT_W}x{OUT_H}, {OUT_FPS} FPS | FFmpeg log: {log_path}")

    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=log_file, text=True, bufsize=1
        )
        assert process.stdout is not None
        last_shown = -1
        for raw_line in process.stdout:
            line = raw_line.strip()
            if line.startswith("out_time_ms="):
                try:
                    elapsed = int(line.split("=", 1)[1]) / 1_000_000
                    percent = min(100, int((elapsed / duration) * 100))
                    if percent != last_shown:
                        print(f"  Progress: {percent}%", end="\r", flush=True)
                        last_shown = percent
                except ValueError:
                    pass
            elif line == "progress=end":
                print("  Progress: 100%          ")
        return_code = process.wait()

    if return_code != 0:
        try:
            error_text = log_path.read_text(encoding="utf-8", errors="replace")[-5000:]
        except OSError:
            error_text = "Could not read FFmpeg log."
        temp_output.unlink(missing_ok=True)
        raise RuntimeError(
            f"FFmpeg failed for {reel.name} (exit code {return_code}).\nLast log lines:\n{error_text}"
        )

    if not temp_output.exists() or temp_output.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg reported success but temporary output is missing/empty: {temp_output}")

    # Only replace prior output after a successful full encode.
    temp_output.replace(output)

    result_probe = run_probe(output)
    video_stream = first_video_stream(result_probe)
    width = video_stream.get("width")
    height = video_stream.get("height")
    fps = video_stream.get("avg_frame_rate", "unknown")
    audio = has_audio(result_probe)
    out_duration = media_duration(result_probe)

    print(f"Created: {output}")
    print(f"Verified: {width}x{height}, average frame rate {fps}, duration {out_duration:.3f}s")
    print(f"Original audio present: {'yes' if audio else 'no'}")
    print(f"Output size: {output.stat().st_size / (1024 * 1024):.2f} MiB")
    if width != OUT_W or height != OUT_H:
        print(f"WARNING: expected {OUT_W}x{OUT_H}, got {width}x{height}.")

    # Record only after FFmpeg completed and the output passed ffprobe verification.
    record_processed_source(processing_state, reel, output, fingerprint)
    return output


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Process only Reels at least 9 seconds long; auto-fit, blur-fill, add the chroma-keyed watermark, and apply a first-frame cover."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--test", action="store_true", help="Process the first eligible video (minimum 9 seconds).")
    mode.add_argument("--batch", action="store_true", help="Process all supported videos at least 9 seconds long.")

    parser.add_argument("--overlay-width", type=int, default=960,
                        help="Top green-screen overlay width in pixels; default 960.")
    parser.add_argument("--watermark-width", type=int, default=160,
                        help="Bottom creator watermark width in pixels; default 160.")
    parser.add_argument("--watermark-x", type=int, default=40,
                        help="Horizontal position of the bottom watermark in pixels; default 40.")
    parser.add_argument("--watermark-bottom-margin", type=int, default=420,
                        help="Gap between the bottom watermark and frame bottom; default 420px.")
    parser.add_argument("--watermark-opacity", type=float, default=0.14,
                        help="Bottom watermark opacity from 0 to 1; default 0.14.")
    parser.add_argument("--color-contrast", type=float, default=1.04,
                        help="Subtle color-grade contrast; default 1.04.")
    parser.add_argument("--color-saturation", type=float, default=1.08,
                        help="Subtle color-grade saturation; default 1.08.")
    parser.add_argument("--color-brightness", type=float, default=0.005,
                        help="Subtle color-grade brightness; default 0.005.")
    parser.add_argument("--overlay-y", type=int, default=-40,
                        help="Watermark y position in pixels; default -40.")
    parser.add_argument("--overlay-x", default="center",
                        help="Overlay x position: 'center' or a pixel number (default: center).")
    parser.add_argument("--key-color", default="auto",
                        help="Key color as 0xRRGGBB, or 'auto' to sample the green background (default: auto).")
    parser.add_argument("--similarity", type=float, default=0.12,
                        help="RGB colorkey tolerance, 0..1; default 0.12 protects gold details.")
    parser.add_argument("--blend", type=float, default=0.02,
                        help="Softness of the transparency edge, 0..1; default 0.02.")
    parser.add_argument("--portrait-tolerance", type=float, default=0.002,
                        help="Aspect-ratio tolerance for treating input as native 9:16; default 0.002.")
    parser.add_argument("--background-blur", type=int, default=22,
                        help="Blur radius for non-9:16 background; default 22.")
    parser.add_argument("--background-brightness", type=float, default=-0.18,
                        help="Background brightness for non-9:16 reels, -1..1; default -0.18.")
    parser.add_argument("--background-saturation", type=float, default=0.82,
                        help="Background saturation for non-9:16 reels, 0..3; default 0.82.")
    parser.add_argument("--crf", type=int, default=18,
                        help="H.264 quality; lower is higher quality (default: 18).")
    parser.add_argument("--preset", default="medium",
                        choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"],
                        help="x264 speed/size preset (default: medium).")
    parser.add_argument("--audio-bitrate", default="192k", help="AAC audio bitrate (default: 192k).")
    parser.add_argument("--force", action="store_true",
                        help="Reprocess and replace existing output files after a successful render.")

    args = parser.parse_args()
    if args.overlay_width <= 0 or args.watermark_width <= 0:
        parser.error("Overlay widths must be positive")
    if args.watermark_x < 0 or args.watermark_x + args.watermark_width > OUT_W:
        parser.error("The watermark must fit horizontally inside the 1080px output frame")
    if args.watermark_bottom_margin < 0:
        parser.error("--watermark-bottom-margin cannot be negative")
    if not 0 <= args.watermark_opacity <= 1:
        parser.error("--watermark-opacity must be between 0 and 1")
    if not 0.5 <= args.color_contrast <= 2:
        parser.error("--color-contrast must be between 0.5 and 2")
    if not 0 <= args.color_saturation <= 3:
        parser.error("--color-saturation must be between 0 and 3")
    if not -1 <= args.color_brightness <= 1:
        parser.error("--color-brightness must be between -1 and 1")
    if not 0 <= args.similarity <= 1 or not 0 <= args.blend <= 1:
        parser.error("--similarity and --blend must be between 0 and 1")
    if not 0 <= args.crf <= 51:
        parser.error("--crf must be between 0 and 51")
    if not 0 <= args.portrait_tolerance <= 0.1:
        parser.error("--portrait-tolerance must be between 0 and 0.1")
    if args.background_blur < 0:
        parser.error("--background-blur cannot be negative")
    if not -1 <= args.background_brightness <= 1:
        parser.error("--background-brightness must be between -1 and 1")
    if not 0 <= args.background_saturation <= 3:
        parser.error("--background-saturation must be between 0 and 3")
    if args.overlay_x != "center":
        try:
            int(args.overlay_x)
        except ValueError:
            parser.error("--overlay-x must be 'center' or an integer pixel position")
    if args.key_color != "auto" and not (
        args.key_color.lower().startswith("0x") and len(args.key_color) == 8
    ):
        parser.error("--key-color must be 'auto' or 0xRRGGBB (for example 0x00FF00)")
    return args


def main() -> int:
    args = parse_args()
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("Error: ffmpeg and ffprobe must be installed and available on PATH.", file=sys.stderr)
        return 2

    try:
        validate_inputs()
        reels = sorted(
            (p for p in REELS_DIR.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES),
            key=lambda p: p.name.lower(),
        )
        if not reels:
            raise FileNotFoundError(f"No supported video files found in {REELS_DIR}")

        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        processing_state = load_processing_manifest()

        print(f"Found {len(reels)} supported video(s) in {REELS_DIR}.")
        print(f"Processing manifest: {len(processing_state.get('processed', {}))} source fingerprint(s) already recorded.")
        REJECTED_DIR.mkdir(parents=True, exist_ok=True)
        print(
            f"Minimum duration: {MIN_REEL_DURATION_SECONDS:.1f}s "
            "(shorter videos will be moved to input/rejected)."
        )

        # Preflight every source before selecting work. This ensures --test
        # chooses the first eligible Reel rather than accidentally selecting a
        # short file, and batch/force modes reject the same inputs consistently.
        eligible: list[tuple[Path, dict[str, Any], str]] = []
        rejected_short = 0
        failures: list[tuple[str, str]] = []

        for reel in reels:
            try:
                probe = run_probe(reel)
                first_video_stream(probe)
                duration = media_duration(probe)
                if duration <= 0:
                    raise RuntimeError("Duration could not be verified by ffprobe.")
                if not is_duration_eligible(duration):
                    rejected_short += 1
                    try:
                        rejected_path = move_to_rejected(reel)
                        print(
                            f"[REJECTED - TOO SHORT] {reel.name}: {duration:.3f}s "
                            f"(minimum {MIN_REEL_DURATION_SECONDS:.1f}s) -> "
                            f"{rejected_path.relative_to(ROOT)}"
                        )
                    except OSError as move_error:
                        failures.append((reel.name, f"Too short but could not move to rejected: {move_error}"))
                        print(
                            f"[MOVE FAILED] {reel.name}: {move_error}. Source remains in input/reels.",
                            file=sys.stderr,
                        )
                    continue
                fingerprint = sha256_file(reel)
                print(f"[ELIGIBLE] {reel.name}: {duration:.3f}s")
                eligible.append((reel, probe, fingerprint))
            except Exception as exc:
                try:
                    rejected_path = move_to_rejected(reel)
                    failures.append((reel.name, f"Could not verify video: {exc}; moved to {rejected_path}"))
                    print(
                        f"[REJECTED - CANNOT VERIFY] {reel.name}: {exc} -> "
                        f"{rejected_path.relative_to(ROOT)}",
                        file=sys.stderr,
                    )
                except OSError as move_error:
                    failures.append((reel.name, f"Could not verify: {exc}; could not move: {move_error}"))
                    print(
                        f"[REJECTED - CANNOT VERIFY / MOVE FAILED] {reel.name}: {exc}; "
                        f"source remains in input/reels ({move_error})",
                        file=sys.stderr,
                    )

        previously_processed = sum(
            1 for _, _, fingerprint in eligible
            if fingerprint in processing_state.get("processed", {})
        )
        pending = [
            item for item in eligible
            if args.force or item[2] not in processing_state.get("processed", {})
        ]
        selected = pending[:1] if args.test else pending
        print(
            f"\nEligible: {len(eligible)} | Previously processed: {previously_processed} "
            f"| New/unprocessed: {len(pending)} | Selected for this run: {len(selected)} "
            f"| Rejected (short and moved): {rejected_short} | "
            f"Unverifiable/move/render issues: {len(failures)}"
        )

        completed = 0
        skipped = 0
        for reel, probe, fingerprint in selected:
            try:
                result = process_one(
                    reel, args, processing_state, fingerprint, base_probe=probe
                )
                if result is None:
                    skipped += 1
                else:
                    completed += 1
            except Exception as exc:
                failures.append((reel.name, str(exc)))
                print(f"\nERROR processing {reel.name}: {exc}", file=sys.stderr)

        print(
            f"\nFinished: {completed} processed, {skipped} skipped, "
            f"{rejected_short} short videos moved to rejected (under {MIN_REEL_DURATION_SECONDS:.1f}s), "
            f"{len(failures)} failed/unverifiable or could not be moved."
        )
        print(f"Output folder: {OUTPUT_DIR}")
        print(f"Log folder: {LOG_DIR}")
        if failures:
            print("Failures / unverifiable files:")
            for name, message in failures:
                print(f"- {name}: {message.splitlines()[0]}")
            return 1
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
