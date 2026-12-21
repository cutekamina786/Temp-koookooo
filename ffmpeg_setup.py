"""
ffmpeg / ffprobe resolution that works on Heroku (apt buildpack OR no apt at all), Docker and VPS.

Order used to find a WORKING ffmpeg:
  1. FFMPEG_PATH env var (if set)
  2. `ffmpeg` on PATH - the heroku-buildpack-apt install lives in /app/.apt/usr/bin, that folder (and its
     shared-library folders) is added to PATH / LD_LIBRARY_PATH here, so it is found even when the
     dyno did not source .profile.d
  3. the static ffmpeg binary shipped inside the `imageio-ffmpeg` pip package (no apt needed)

Every candidate is really started once (`-version`) - a binary that exists but can not run
(missing shared libraries) is skipped instead of failing later in the middle of a download.

ffprobe is optional: duration and video size fall back to parsing the output of `ffmpeg -i`.
"""

import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple

log = logging.getLogger("ffmpeg_setup")


def _prepare_apt_env() -> None:
    """Make binaries / libraries installed by heroku-buildpack-apt visible to this process."""
    roots = []
    for base in (os.getenv("HOME"), "/app", os.getcwd()):
        if base:
            roots.append(Path(base) / ".apt")
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    lib_parts = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
    for root in roots:
        if not root.is_dir():
            continue
        for rel in ("usr/bin", "bin", "usr/local/bin"):
            d = str(root / rel)
            if (root / rel).is_dir() and d not in path_parts:
                path_parts.insert(0, d)
        for rel in ("usr/lib/x86_64-linux-gnu", "usr/lib/aarch64-linux-gnu", "usr/lib",
                    "lib/x86_64-linux-gnu", "lib/aarch64-linux-gnu", "lib",
                    "usr/lib/x86_64-linux-gnu/pulseaudio"):
            d = str(root / rel)
            if (root / rel).is_dir() and d not in lib_parts:
                lib_parts.append(d)
    os.environ["PATH"] = os.pathsep.join(p for p in path_parts if p)
    if lib_parts:
        os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(lib_parts)


def _works(binary: Optional[str]) -> bool:
    if not binary:
        return False
    try:
        res = subprocess.run([binary, "-version"], capture_output=True, text=True, timeout=15)
        return res.returncode == 0
    except Exception:
        return False


def _find_ffmpeg() -> Optional[str]:
    env_path = (os.getenv("FFMPEG_PATH") or "").strip()
    if env_path and _works(env_path):
        return env_path
    on_path = shutil.which("ffmpeg")
    if _works(on_path):
        return on_path
    if on_path:
        log.warning("ffmpeg found at %s but it can not start (missing libraries?) - trying the bundled one", on_path)
    try:
        import imageio_ffmpeg                      # static build inside the pip wheel
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if _works(bundled):
            return bundled
    except Exception as exc:
        log.debug("imageio-ffmpeg not usable: %s", exc)
    return None


def _find_ffprobe() -> Optional[str]:
    env_path = (os.getenv("FFPROBE_PATH") or "").strip()
    if env_path and _works(env_path):
        return env_path
    found = shutil.which("ffprobe")
    return found if _works(found) else None


_prepare_apt_env()
_FFMPEG = _find_ffmpeg()
_FFPROBE = _find_ffprobe()

if _FFMPEG:
    log.info("ffmpeg: %s | ffprobe: %s", _FFMPEG, _FFPROBE or "not available (using ffmpeg -i fallback)")
else:
    log.error("ffmpeg NOT FOUND. Heroku: add the heroku-buildpack-apt buildpack ABOVE heroku/python, keep "
              "`ffmpeg` in Aptfile and redeploy (or keep `imageio-ffmpeg` in requirements.txt).")


def ffmpeg_bin() -> str:
    """Path of a working ffmpeg (plain 'ffmpeg' if none was found, so the error message stays clear)."""
    return _FFMPEG or "ffmpeg"


def ffprobe_bin() -> Optional[str]:
    return _FFPROBE


def _ffmpeg_info(path: str) -> str:
    """stderr of `ffmpeg -i <file>` (contains Duration and the stream list)."""
    try:
        res = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)],
                             capture_output=True, text=True, timeout=20)
        return res.stderr or ""
    except Exception:
        return ""


def probe_duration(path) -> float:
    """Duration of a media file in seconds (0.0 when unknown)."""
    probe = ffprobe_bin()
    if probe:
        try:
            res = subprocess.run(
                [probe, "-v", "error", "-show_entries", "format=duration:stream=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, timeout=15)
            if res.returncode == 0:
                for line in res.stdout.strip().splitlines():
                    try:
                        val = float(line.strip())
                        if val > 0:
                            return val
                    except ValueError:
                        continue
        except Exception:
            pass
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", _ffmpeg_info(path))
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return 0.0


def probe_video_size(path) -> Optional[Tuple[int, int]]:
    """(width, height) of the first video stream, or None."""
    probe = ffprobe_bin()
    if probe:
        try:
            import json
            res = subprocess.run(
                [probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height", "-of", "json", str(path)],
                capture_output=True, text=True, timeout=10)
            if res.returncode == 0:
                streams = json.loads(res.stdout).get("streams") or []
                if streams and streams[0].get("width") and streams[0].get("height"):
                    return int(streams[0]["width"]), int(streams[0]["height"])
        except Exception:
            pass
    for line in _ffmpeg_info(path).splitlines():
        if "Video:" in line:
            m = re.search(r"[,\s](\d{2,5})x(\d{2,5})[,\s\[]", line + " ")
            if m:
                return int(m.group(1)), int(m.group(2))
    return None
