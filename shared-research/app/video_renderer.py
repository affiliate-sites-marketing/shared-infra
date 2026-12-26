"""Low-RAM, 0-token MP4 video renderer (Pillow + Edge TTS / Google TTS fallback + FFmpeg)."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
import textwrap
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("shared-research.video_renderer")

_RENDER_LOCK = asyncio.Semaphore(1)


def _find_font() -> str | None:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _probe_duration(path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            timeout=10,
            text=True,
        ).strip()
        return max(1.0, float(out))
    except Exception:
        return 3.5


async def _synth_tts(text: str, voice: str, out_mp3: Path, client: httpx.AsyncClient) -> bool:
    clean = " ".join((text or "").split())
    if not clean or voice.upper() == "OFF":
        return False

    # Tier 1: edge-tts CLI
    edge_bin = shutil.which("edge-tts")
    if edge_bin:
        try:
            proc = await asyncio.create_subprocess_exec(
                edge_bin,
                "--voice",
                voice,
                "--text",
                clean,
                "--write-media",
                str(out_mp3),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=25)
            if proc.returncode == 0 and out_mp3.exists() and out_mp3.stat().st_size > 200:
                return True
        except Exception:
            pass

    # Tier 2: chunked Google Translate TTS HTTP fallback
    try:
        lang = "en" if voice.lower().startswith("en-") else "vi"
        chunks = textwrap.wrap(clean, width=170, break_long_words=False)
        with out_mp3.open("wb") as fh:
            for ch in chunks:
                q = urllib.parse.quote(ch)
                url = f"https://translate.googleapis.com/translate_tts?ie=UTF-8&tl={lang}&client=tw-ob&q={q}"
                resp = await client.get(url, timeout=15.0)
                if resp.status_code == 200 and len(resp.content) > 200:
                    fh.write(resp.content)
        return out_mp3.exists() and out_mp3.stat().st_size > 200
    except Exception:
        return False


def _render_slide_png(
    out_png: Path,
    width: int,
    height: int,
    headline: str,
    subtext: str,
    accent_hex: str,
    scene_idx: int,
    total_scenes: int,
) -> None:
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (width, height), (11, 16, 32))
    try:
        draw = ImageDraw.Draw(img)
        font_path = _find_font()
        title_font = ImageFont.truetype(font_path, max(36, width // 22)) if font_path else ImageFont.load_default()
        sub_font = ImageFont.truetype(font_path, max(24, width // 36)) if font_path else ImageFont.load_default()
        badge_font = ImageFont.truetype(font_path, max(18, width // 54)) if font_path else ImageFont.load_default()

        accent = tuple(int(accent_hex[i : i + 2], 16) for i in (0, 2, 4))
        draw.rectangle([(0, 0), (width, 10)], fill=accent)
        draw.rounded_rectangle([(64, 56), (260, 104)], radius=18, fill=accent)
        draw.text((88, 68), f"SCENE {scene_idx + 1}/{total_scenes}", fill=(255, 255, 255), font=badge_font)

        y = int(height * 0.28)
        for line in textwrap.wrap(headline or "", width=26)[:4]:
            draw.text((64, y), line, fill=(248, 250, 252), font=title_font)
            y += max(48, width // 17)

        y += 24
        for line in textwrap.wrap(subtext or "", width=42)[:5]:
            draw.text((64, y), line, fill=(148, 163, 184), font=sub_font)
            y += max(34, width // 28)

        img.save(out_png, format="PNG", optimize=True)
    finally:
        img.close()


async def render_video_to_temp_file(payload: dict[str, Any], client: httpx.AsyncClient) -> tuple[Path, float]:
    """Render scenes into a standalone temp MP4 file (caller must delete file after streaming)."""
    scenes = payload.get("scenes") or []
    if not scenes or len(scenes) > 40:
        raise ValueError("scenes must contain between 1 and 40 items")

    ratio = str(payload.get("aspectRatio") or "16:9").strip()
    width, height = (720, 1280) if ratio == "9:16" else ((1080, 1080) if ratio == "1:1" else (1280, 720))
    voice = str(payload.get("voice") or "vi-VN-HoaiMyNeural").strip()
    accent_raw = str(payload.get("accentColor") or "#2563EB").strip().lstrip("#")
    accent_hex = accent_raw if len(accent_raw) == 6 else "2563EB"

    async with _RENDER_LOCK:
        with tempfile.TemporaryDirectory(prefix="sr_vid_") as tmp:
            work = Path(tmp)
            seg_paths: list[Path] = []
            total_dur = 0.0

            for idx, sc in enumerate(scenes):
                headline = str(sc.get("headline") or "").strip()
                subtext = str(sc.get("subtext") or "").strip()
                narration = str(sc.get("narration") or "").strip() or f"{headline}. {subtext}".strip(". ")

                png = work / f"slide_{idx}.png"
                _render_slide_png(png, width, height, headline, subtext, accent_hex, idx, len(scenes))

                tts_mp3 = work / f"tts_{idx}.mp3"
                has_tts = await _synth_tts(narration, voice, tts_mp3, client)
                dur = max(2.2, min(45.0, float(sc.get("durationSec") or 3.5)))
                if has_tts:
                    dur = max(dur, _probe_duration(tts_mp3) + 0.45)
                total_dur += dur

                seg = work / f"seg_{idx}.mp4"
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-threads", "2",
                    "-loop", "1", "-t", f"{dur:.2f}", "-i", str(png),
                ]
                if has_tts:
                    cmd += ["-i", str(tts_mp3)]
                else:
                    cmd += ["-f", "lavfi", "-t", f"{dur:.2f}", "-i", "anullsrc=r=44100:cl=stereo"]
                cmd += [
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "128k", "-shortest", str(seg),
                ]
                subprocess.run(cmd, check=True, timeout=90)
                seg_paths.append(seg)

            concat_txt = work / "concat.txt"
            concat_txt.write_text("\n".join(f"file '{p.name}'" for p in seg_paths), encoding="utf-8")

            fd, out_name = tempfile.mkstemp(prefix="sr_final_", suffix=".mp4")
            os.close(fd)
            out_mp4 = Path(out_name)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-threads", "2",
                    "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                    "-c", "copy", "-movflags", "+faststart", str(out_mp4),
                ],
                check=True,
                timeout=120,
            )
            return out_mp4, _probe_duration(out_mp4)
