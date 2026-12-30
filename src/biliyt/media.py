"""Produce an independent audio file without modifying the original video."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import ResolvedTarget
from .outputs import ProtectOutputsPP, _id_pattern, check_empty_owner


def extract_audio(video: Path, target: ResolvedTarget, video_id: str) -> Path:
    destination = video.with_suffix(".m4a")
    status = ProtectOutputsPP._status(destination, target.download_dir)
    if status:
        if status.st_size:
            return destination
        check_empty_owner(destination, ".m4a", _id_pattern(target.filename_template), video_id)
    ProtectOutputsPP._check_metadata(video.with_suffix(".info.json"), target.download_dir, video_id)
    with TemporaryDirectory(dir=video.parent) as tmp:
        audio = Path(tmp) / "audio.m4a"
        args = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(video), "-map", "0:a:0", "-vn"]
        for codec in ("copy", "aac"):
            result = subprocess.run([*args, "-c:a", codec, "-y", str(audio)], capture_output=True)
            if result.returncode and b"matches no streams" in (result.stderr or b""):
                # The only map is 0:a:0. Changing the encoder cannot create an input.
                raise RuntimeError(f"{video.name} 没有音轨，已保留视频，请核对平台源音频")
            if result.returncode == 0 and audio.is_file() and audio.stat().st_size:
                if ProtectOutputsPP._status(destination, target.download_dir) != status:
                    raise RuntimeError(f"文件已变化，未修改: {destination}")
                audio.replace(destination)
                return destination
    raise RuntimeError(f"无法从 {video.name} 提取音轨")
