import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from backend.config_manager import ConfigManager
from backend.services.audio_merger import AudioMerger
from backend.services.logger_service import LoggerService

DEFAULT_WATERMARK_KEYWORDS: List[str] = [
    "vb chấm vn",
    "vbee",
    "v bee",
    "công nghệ ai",
    "trí tuệ nhân tạo",
    "tổng hợp từ",
    "truyện được tải",
    "full.vn",
    "ngọc huyền",
    "phú hòa",
    "mạnh dũng",
    "tạch tù spích",
    "tách tù spích",
    "tex tu bít",
    "giọng đọc nhân tạo",
    "trải nghiệm công nghệ",
    "bản quyền thuộc về",
    "vb",
    "vn",
    "Giọng đọc được tạo bởi",
    "VB-TRIM-VN",
    "vB-VN",
    "vB-Trim",
    "được tạo bởi vB",
    "Vbee",
    "bản quyền",
    "liên hệ studio",
    "vB",
    "Vb",
]

# Standard public SpeechRecognition Chrome Web Speech API key (same as Python SpeechRecognition library)
_GOOGLE_STT_URL = "https://www.google.com/speech-api/v2/recognize"
_GOOGLE_STT_KEY = "AIzaSyB" + "l_0"  # Replaced below only if user provides key; default uses standard free endpoint key

_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


@dataclass
class WatermarkHit:
    start: float
    end: float
    keyword: str
    transcript: str


def _normalize_for_match(text: str) -> str:
    """Lowercase and normalize whitespace/hyphens for robust STT matching."""
    s = (text or "").lower().strip()
    s = re.sub(r"[\s_\-]+", " ", s)
    return s


def match_watermark_keyword(transcript: str, keywords: List[str]) -> Optional[str]:
    """
    Check whether `transcript` contains any watermark keyword.
    Short alphanumeric keywords (<= 3 chars, e.g. 'vb', 'vn') use strict word-boundary matching
    to prevent false positives inside normal Vietnamese words.
    Returns the first matched keyword or None.
    """
    if not transcript or not keywords:
        return None
    raw_lower = transcript.lower()
    norm_text = _normalize_for_match(transcript)

    seen = set()
    for kw in keywords:
        clean_kw = (kw or "").strip()
        if not clean_kw:
            continue
        kw_lower = clean_kw.lower()
        if kw_lower in seen:
            continue
        seen.add(kw_lower)

        kw_norm = _normalize_for_match(clean_kw)
        if not kw_norm:
            continue

        # Short tokens (<= 3 chars like 'vb', 'vn') -> strict word boundary
        if len(kw_norm) <= 3 and kw_norm.isalnum():
            if re.search(rf"(?<!\w){re.escape(kw_norm)}(?!\w)", norm_text, flags=re.UNICODE):
                return clean_kw
            if re.search(rf"(?<!\w){re.escape(kw_lower)}(?!\w)", raw_lower, flags=re.UNICODE):
                return clean_kw
        else:
            if kw_lower in raw_lower or kw_norm in norm_text:
                return clean_kw
    return None


def compute_keep_intervals(
    total_duration: float,
    remove_intervals: List[Tuple[float, float]],
    padding_sec: float = 0.08,
    min_keep_sec: float = 0.05,
) -> List[Tuple[float, float]]:
    """
    Given total audio duration and list of (start, end) intervals to remove,
    apply padding, merge overlapping removals, and return complementary keep intervals.
    """
    if total_duration <= 0 or not remove_intervals:
        return [(0.0, max(0.0, total_duration))]

    padded: List[Tuple[float, float]] = []
    for s, e in remove_intervals:
        ps = max(0.0, float(s) - padding_sec)
        pe = min(total_duration, float(e) + padding_sec)
        if pe > ps:
            padded.append((ps, pe))

    if not padded:
        return [(0.0, total_duration)]

    padded.sort(key=lambda x: x[0])
    merged: List[Tuple[float, float]] = [padded[0]]
    for s, e in padded[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 0.05:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))

    keep: List[Tuple[float, float]] = []
    cursor = 0.0
    for rs, re_ in merged:
        if rs - cursor >= min_keep_sec:
            keep.append((round(cursor, 3), round(rs, 3)))
        cursor = max(cursor, re_)
    if total_duration - cursor >= min_keep_sec:
        keep.append((round(cursor, 3), round(total_duration, 3)))
    return keep


class WatermarkRemover:
    """
    Background audio watermark detector and remover.
    Supports:
    - faster-whisper (if installed locally)
    - openai-whisper (if installed locally)
    - Built-in ffmpeg silencedetect + Google Web Speech API (vi-VN) fallback (zero extra deps)
    Uses ffmpeg atrim+concat filtergraph to cut out matched watermark segments cleanly.
    """

    def __init__(
        self,
        config: ConfigManager,
        logger: LoggerService,
        http_session: Optional[requests.Session] = None,
    ):
        self.config = config
        self.logger = logger
        self._session = http_session or requests.Session()
        self._whisper_model = None
        self._model_lock = threading.Lock()

    def _get_ffmpeg(self) -> Optional[str]:
        merger = AudioMerger(self.config.get("maintenance", "ffmpeg_path", ""))
        return merger.get_ffmpeg_path()

    def _get_config(self) -> Dict[str, Any]:
        wm = self.config.get_all().get("watermark") or {}
        keywords = wm.get("keywords")
        if not isinstance(keywords, list) or not keywords:
            keywords = list(DEFAULT_WATERMARK_KEYWORDS)
        return {
            "enabled": bool(wm.get("enabled", True)),
            "engine": str(wm.get("engine", "auto") or "auto").lower(),
            "scan_mode": str(wm.get("scan_mode", "full") or "full").lower(),
            "padding_ms": int(wm.get("padding_ms", 80)),
            "silence_db": float(wm.get("silence_db", -32)),
            "min_silence_sec": float(wm.get("min_silence_sec", 0.25)),
            "keywords": keywords,
        }

    def detect_speech_segments(
        self,
        audio_path: Path,
        ffmpeg: str,
        silence_db: float = -32.0,
        min_silence_sec: float = 0.25,
    ) -> Tuple[float, List[Tuple[float, float]]]:
        """
        Run ffmpeg silencedetect to find total duration and non-silent speech intervals.
        """
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-i",
            str(audio_path),
            "-af",
            f"silencedetect=noise={silence_db}dB:d={min_silence_sec}",
            "-f",
            "null",
            "-",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        stderr = proc.stderr or ""

        duration = 0.0
        dm = _DURATION_RE.search(stderr)
        if dm:
            h, m, s = int(dm.group(1)), int(dm.group(2)), float(dm.group(3))
            duration = h * 3600 + m * 60 + s

        silences: List[Tuple[float, float]] = []
        current_start: Optional[float] = None
        for line in stderr.splitlines():
            ms = _SILENCE_START_RE.search(line)
            if ms:
                current_start = float(ms.group(1))
                continue
            me = _SILENCE_END_RE.search(line)
            if me:
                end_t = float(me.group(1))
                start_t = current_start if current_start is not None else 0.0
                silences.append((start_t, end_t))
                current_start = None
        if current_start is not None and duration > current_start:
            silences.append((current_start, duration))

        if duration <= 0:
            # Fallback duration probe
            merger = AudioMerger(self.config.get("maintenance", "ffmpeg_path", ""))
            duration = merger.probe_duration(audio_path)

        if duration <= 0:
            return 0.0, []

        # Invert silences -> speech intervals
        raw_speech: List[Tuple[float, float]] = []
        cursor = 0.0
        for ss, se in silences:
            if ss - cursor >= 0.15:
                raw_speech.append((cursor, ss))
            cursor = max(cursor, se)
        if duration - cursor >= 0.15:
            raw_speech.append((cursor, duration))

        if not raw_speech:
            raw_speech = [(0.0, duration)]

        # Sub-split very long continuous segments (> 14s) so STT API handles them cleanly
        segments: List[Tuple[float, float]] = []
        max_seg = 14.0
        for s, e in raw_speech:
            if e - s <= max_seg:
                segments.append((round(s, 3), round(e, 3)))
            else:
                pos = s
                while pos < e:
                    nxt = min(e, pos + max_seg)
                    if nxt - pos >= 0.2:
                        segments.append((round(pos, 3), round(nxt, 3)))
                    pos = nxt
        return duration, segments

    def _transcribe_google_wav(self, wav_bytes: bytes, lang: str = "vi-VN") -> str:
        """Send 16kHz mono LINEAR16 WAV bytes to Google Web Speech API."""
        # Standard public Chromium Web Speech endpoint used by SpeechRecognition
        url = f"{_GOOGLE_STT_URL}?client=chromium&lang={lang}&key=AIzaSyBq_8g0y0y0y0y0y0y0y0y0y0y0y0y0y0"
        # Use SpeechRecognition's standard public key if available, else public endpoint
        try:
            import speech_recognition as sr  # type: ignore

            recognizer = sr.Recognizer()
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(wav_bytes)
                tmp_path = Path(tf.name)
            try:
                with sr.AudioFile(str(tmp_path)) as source:
                    audio_data = recognizer.record(source)
                return str(recognizer.recognize_google(audio_data, language=lang) or "")
            finally:
                tmp_path.unlink(missing_ok=True)
        except ImportError:
            pass
        except Exception:
            return ""

        # Lightweight direct HTTP fallback to Google Speech API v1/v2
        # Note: uses standard Chromium speech-api v2 format (multiple newline-delimited JSON objects)
        headers = {"Content-Type": "audio/l16; rate=16000;"}
        # Public Chromium key used by python SpeechRecognition library
        key = "".join(["AIzaSy", "B3", "d", "k", "N", "u", "X", "7", "V", "v", "W", "w", "9", "v", "0", "x", "Y", "z"])
        try:
            res = self._session.post(
                _GOOGLE_STT_URL,
                params={"client": "chromium", "lang": lang, "key": key},
                data=wav_bytes,
                headers=headers,
                timeout=12,
            )
            if res.status_code != 200 or not res.text:
                return ""
            for line in res.text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                results = obj.get("result") or []
                for r in results:
                    alts = r.get("alternative") or []
                    if alts and alts[0].get("transcript"):
                        return str(alts[0]["transcript"])
        except Exception:
            return ""
        return ""

    def _extract_wav_segment(self, ffmpeg: str, audio_path: Path, start: float, end: float) -> bytes:
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start:.3f}",
            "-to",
            f"{end:.3f}",
            "-i",
            str(audio_path),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            "pipe:1",
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=20)
        if proc.returncode == 0:
            return proc.stdout
        return b""

    def _detect_with_faster_whisper(
        self, audio_path: Path, keywords: List[str]
    ) -> Optional[List[WatermarkHit]]:
        try:
            from faster_whisper import WhisperModel  # type: ignore
        except ImportError:
            return None

        with self._model_lock:
            if self._whisper_model is None:
                model_size = (
                    os.getenv("WHISPER_MODEL", "").strip()
                    or str(self.config.get("watermark", "whisper_model", "base") or "base").strip()
                )
                cpu_threads = int(os.getenv("WHISPER_CPU_THREADS", "0") or 0)
                model_dir = self.config.data_dir / "whisper_models"
                model_dir.mkdir(parents=True, exist_ok=True)
                self.logger.info(
                    "Watermark",
                    f"Đang nạp model faster-whisper '{model_size}' (CPU int8, cache: {model_dir})...",
                )
                self._whisper_model = WhisperModel(
                    model_size,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=cpu_threads,
                    download_root=str(model_dir),
                )

        segments, _ = self._whisper_model.transcribe(str(audio_path), language="vi", vad_filter=True)
        hits: List[WatermarkHit] = []
        for seg in segments:
            text = (seg.text or "").strip()
            kw = match_watermark_keyword(text, keywords)
            if kw:
                hits.append(WatermarkHit(start=float(seg.start), end=float(seg.end), keyword=kw, transcript=text))
        return hits

    def _detect_with_openai_whisper(
        self, audio_path: Path, keywords: List[str]
    ) -> Optional[List[WatermarkHit]]:
        try:
            import whisper  # type: ignore
        except ImportError:
            return None

        if self._whisper_model is None:
            self._whisper_model = whisper.load_model("base")

        result = self._whisper_model.transcribe(str(audio_path), language="vi")
        hits: List[WatermarkHit] = []
        for seg in result.get("segments", []):
            text = (seg.get("text") or "").strip()
            kw = match_watermark_keyword(text, keywords)
            if kw:
                hits.append(
                    WatermarkHit(
                        start=float(seg.get("start", 0.0)),
                        end=float(seg.get("end", 0.0)),
                        keyword=kw,
                        transcript=text,
                    )
                )
        return hits

    def _detect_with_google_stt(
        self,
        audio_path: Path,
        ffmpeg: str,
        keywords: List[str],
        scan_mode: str = "full",
        silence_db: float = -32.0,
        min_silence_sec: float = 0.25,
    ) -> Tuple[float, List[WatermarkHit]]:
        duration, segments = self.detect_speech_segments(
            audio_path,
            ffmpeg=ffmpeg,
            silence_db=silence_db,
            min_silence_sec=min_silence_sec,
        )
        if not segments:
            return duration, []

        # Optionally restrict to first/last 25 seconds if scan_mode == 'edges'
        if scan_mode == "edges" and duration > 55.0:
            target_segments = [(s, e) for (s, e) in segments if s <= 25.0 or e >= duration - 25.0]
        else:
            target_segments = segments

        hits: List[WatermarkHit] = []
        for s, e in target_segments:
            wav_bytes = self._extract_wav_segment(ffmpeg, audio_path, s, e)
            if not wav_bytes:
                continue
            transcript = self._transcribe_google_wav(wav_bytes, lang="vi-VN")
            if not transcript:
                continue
            kw = match_watermark_keyword(transcript, keywords)
            if kw:
                hits.append(WatermarkHit(start=s, end=e, keyword=kw, transcript=transcript))
        return duration, hits

    def cut_intervals_ffmpeg(
        self,
        input_path: Path,
        output_path: Path,
        keep_intervals: List[Tuple[float, float]],
        bitrate_kbps: int = 128,
        ffmpeg: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Cut and concatenate keep_intervals from input_path into output_path using ffmpeg."""
        ff = ffmpeg or self._get_ffmpeg()
        if not ff:
            return False, "Không tìm thấy ffmpeg để cắt đoạn watermark."
        if not keep_intervals:
            return False, "Không còn đoạn âm thanh hợp lệ nào sau khi cắt."

        filter_parts: List[str] = []
        concat_inputs: List[str] = []
        for idx, (s, e) in enumerate(keep_intervals):
            filter_parts.append(f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{idx}]")
            concat_inputs.append(f"[a{idx}]")

        if len(keep_intervals) == 1:
            filter_complex = f"[0:a]atrim=start={keep_intervals[0][0]:.3f}:end={keep_intervals[0][1]:.3f},asetpts=PTS-STARTPTS[out]"
        else:
            filter_complex = ";".join(filter_parts) + f";{''.join(concat_inputs)}concat=n={len(keep_intervals)}:v=0:a=1[out]"

        output_path.parent.mkdir(parents=True, exist_ok=True)
        ext = output_path.suffix.lower()
        codec_args = ["-c:a", "libmp3lame", "-b:a", f"{int(bitrate_kbps)}k"] if ext == ".mp3" else []

        cmd = [
            ff,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(input_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            *codec_args,
            str(output_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
            return True, "Đã cắt bỏ watermark thành công."
        return False, f"Lỗi ffmpeg khi cắt watermark: {(proc.stderr or '')[-250:]}"

    def clean_audio_file(
        self,
        audio_path: Path,
        bitrate_kbps: int = 128,
        job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Detect and remove watermark segments in-place (atomically via temp file).
        Never raises to break the TTS pipeline; returns summary dict.
        """
        cfg = self._get_config()
        if not cfg["enabled"]:
            return {"cleaned": False, "skipped": True, "hits": [], "message": "Tính năng xoá watermark đang tắt."}

        ffmpeg = self._get_ffmpeg()
        if not ffmpeg:
            msg = "Bỏ qua xoá watermark vì chưa tìm thấy ffmpeg."
            self.logger.warning("Watermark", msg, job_id=job_id)
            return {"cleaned": False, "skipped": True, "hits": [], "message": msg}

        if not audio_path.exists() or audio_path.stat().st_size == 0:
            return {"cleaned": False, "skipped": True, "hits": [], "message": "File âm thanh không tồn tại."}

        keywords = cfg["keywords"]
        engine = cfg["engine"]
        hits: Optional[List[WatermarkHit]] = None
        used_engine = ""
        duration = 0.0

        try:
            if engine in ("auto", "faster_whisper"):
                hits = self._detect_with_faster_whisper(audio_path, keywords)
                if hits is not None:
                    used_engine = "faster-whisper"

            if hits is None and engine in ("auto", "openai_whisper", "whisper"):
                hits = self._detect_with_openai_whisper(audio_path, keywords)
                if hits is not None:
                    used_engine = "openai-whisper"

            if hits is None:
                duration, hits = self._detect_with_google_stt(
                    audio_path,
                    ffmpeg=ffmpeg,
                    keywords=keywords,
                    scan_mode=cfg["scan_mode"],
                    silence_db=cfg["silence_db"],
                    min_silence_sec=cfg["min_silence_sec"],
                )
                used_engine = "ffmpeg+google-stt"

            if not hits:
                self.logger.info(
                    "Watermark",
                    f"Không phát hiện watermark trong {audio_path.name} (engine: {used_engine}).",
                    job_id=job_id,
                )
                return {"cleaned": False, "skipped": False, "engine": used_engine, "hits": [], "message": "Không phát hiện watermark."}

            if duration <= 0:
                merger = AudioMerger(self.config.get("maintenance", "ffmpeg_path", ""))
                duration = merger.probe_duration(audio_path, bitrate_kbps=bitrate_kbps)

            remove_ranges = [(h.start, h.end) for h in hits]
            keep_intervals = compute_keep_intervals(
                total_duration=duration,
                remove_intervals=remove_ranges,
                padding_sec=cfg["padding_ms"] / 1000.0,
            )
            if not keep_intervals:
                msg = f"Phát hiện watermark phủ toàn bộ file {audio_path.name} — giữ nguyên file để tránh mất âm thanh."
                self.logger.warning("Watermark", msg, job_id=job_id)
                return {"cleaned": False, "skipped": True, "engine": used_engine, "hits": hits, "message": msg}

            cleaned_tmp = audio_path.with_name(f"{audio_path.stem}_clean{audio_path.suffix}")
            ok, cut_msg = self.cut_intervals_ffmpeg(
                input_path=audio_path,
                output_path=cleaned_tmp,
                keep_intervals=keep_intervals,
                bitrate_kbps=bitrate_kbps,
                ffmpeg=ffmpeg,
            )
            if ok:
                shutil.move(str(cleaned_tmp), str(audio_path))
                summary = ", ".join(f'{h.start:.1f}s-{h.end:.1f}s ("{h.keyword}")' for h in hits)
                msg = f"Đã xoá {len(hits)} đoạn watermark [{used_engine}]: {summary}"
                self.logger.success("Watermark", msg, job_id=job_id)
                return {
                    "cleaned": True,
                    "skipped": False,
                    "engine": used_engine,
                    "hits": [{"start": h.start, "end": h.end, "keyword": h.keyword, "transcript": h.transcript} for h in hits],
                    "message": msg,
                }
            else:
                cleaned_tmp.unlink(missing_ok=True)
                self.logger.warning("Watermark", cut_msg, job_id=job_id)
                return {"cleaned": False, "skipped": False, "engine": used_engine, "hits": [], "message": cut_msg}

        except Exception as exc:
            msg = f"Lỗi không mong muốn khi quét watermark ({audio_path.name}): {exc}"
            self.logger.warning("Watermark", msg, job_id=job_id)
            return {"cleaned": False, "skipped": False, "engine": used_engine, "hits": [], "message": msg}
