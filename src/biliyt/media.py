"""Produce an independent audio file without modifying the original video."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def extract_audio(video: Path) -> Path:
    destination = video.with_suffix(".m4a")
    if destination.exists() and destination.stat().st_size:
        return destination
    with TemporaryDirectory(dir=video.parent) as tmp:
        audio = Path(tmp) / "audio.m4a"
        args = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(video), "-map", "0:a:0", "-vn"]
        for codec in ("copy", "aac"):
            result = subprocess.run([*args, "-c:a", codec, "-y", str(audio)], capture_output=True)
            if result.returncode == 0 and audio.is_file() and audio.stat().st_size:
                audio.replace(destination)
                return destination
    raise RuntimeError(f"无法从 {video.name} 提取音轨")
