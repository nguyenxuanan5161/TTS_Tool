import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple


class AudioMerger:
    """Detect ffmpeg/ffprobe, merge chunk MP3 files, and estimate/probe audio duration."""

    def __init__(self, configured_ffmpeg_path: str = ""):
        self.configured_ffmpeg_path = configured_ffmpeg_path

    def get_ffmpeg_path(self) -> Optional[str]:
        if self.configured_ffmpeg_path:
            p = Path(self.configured_ffmpeg_path)
            if p.exists():
                return str(p)
        found = shutil.which("ffmpeg")
        if found:
            return found
        try:
            import imageio_ffmpeg

            exe = imageio_ffmpeg.get_ffmpeg_exe()
            if exe and Path(exe).exists():
                return exe
        except Exception:
            pass
        return None

    def get_ffprobe_path(self) -> Optional[str]:
        ffmpeg = self.get_ffmpeg_path()
        if ffmpeg:
            candidate = Path(ffmpeg).with_name("ffprobe.exe" if ffmpeg.lower().endswith(".exe") else "ffprobe")
            if candidate.exists():
                return str(candidate)
        return shutil.which("ffprobe")

    def is_available(self) -> bool:
        return self.get_ffmpeg_path() is not None

    def merge_audio_files(self, input_files: List[Path], output_path: Path) -> Tuple[bool, str]:
        """
        Merge multiple audio files into output_path using ffmpeg concat demuxer.
        Returns (success, message).
        """
        if not input_files:
            return False, "Không có file đoạn lẻ nào để ghép."
        if len(input_files) == 1:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(input_files[0], output_path)
            return True, "Chỉ có 1 đoạn, đã sao chép thành file đầu ra."

        ffmpeg = self.get_ffmpeg_path()
        if not ffmpeg:
            return (
                False,
                "Không tìm thấy ffmpeg trên hệ thống. Các đoạn lẻ vẫn được giữ lại; hãy cài đặt ffmpeg hoặc cấu hình đường dẫn trong Cài đặt để tự động ghép file.",
            )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
            list_file = Path(tf.name)
            for f in input_files:
                safe_p = str(f.resolve()).replace("\\", "/").replace("'", "'\\''")
                tf.write(f"file '{safe_p}'\n")

        try:
            # Try lossless stream copy first (fast)
            cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", str(output_path)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if proc.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                return True, f"Đã ghép {len(input_files)} đoạn thành công bằng ffmpeg."

            # Fallback: re-encode to MP3 if stream copy failed
            cmd_re = [
                ffmpeg,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-c:a",
                "libmp3lame",
                "-b:a",
                "128k",
                str(output_path),
            ]
            proc2 = subprocess.run(cmd_re, capture_output=True, text=True, timeout=180)
            if proc2.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                return True, f"Đã ghép {len(input_files)} đoạn (re-encode) thành công bằng ffmpeg."
            err_tail = (proc2.stderr or proc.stderr or "")[-300:]
            return False, f"Lỗi ffmpeg khi ghép file: {err_tail}"
        except Exception as exc:
            return False, f"Lỗi khi chạy ffmpeg: {exc}"
        finally:
            list_file.unlink(missing_ok=True)

    def probe_duration(self, audio_path: Path, bitrate_kbps: int = 128) -> float:
        """Return audio duration in seconds via ffprobe, or bitrate estimate fallback."""
        if not audio_path.exists():
            return 0.0
        ffprobe = self.get_ffprobe_path()
        if ffprobe:
            try:
                cmd = [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(audio_path),
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if proc.returncode == 0 and proc.stdout.strip():
                    return round(float(proc.stdout.strip()), 2)
            except Exception:
                pass
        # Fallback estimate from file size & bitrate
        try:
            size_bytes = audio_path.stat().st_size
            bps = max(32000, int(bitrate_kbps) * 1000)
            return round((size_bytes * 8) / bps, 2)
        except Exception:
            return 0.0

    def get_status(self) -> Dict[str, object]:
        path = self.get_ffmpeg_path()
        return {"available": path is not None, "path": path or ""}
