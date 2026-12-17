import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from backend.config_manager import ConfigManager
from backend.services.audio_merger import AudioMerger
from backend.services.db import Database
from backend.services.logger_service import LoggerService
from backend.services.text_processor import preprocess_and_chunk
from backend.services.vbee_client import JobCancelledError, VbeeClient
from backend.utils.security import slugify_vietnamese


class TTSQueueService:
    """
    Background TTS Job Queue with:
    - States: pending -> sending -> rendering -> completed / failed / cancelled / interrupted
    - Pause / Resume / Cancel / Retry (single or global)
    - Rate limiting delay between requests
    - Smart chunking & optional ffmpeg merging
    - Output naming rules & duplicate filename resolution
    """

    def __init__(
        self,
        db: Database,
        vbee_client: VbeeClient,
        config: ConfigManager,
        logger: LoggerService,
        auto_start: bool = True,
    ):
        self.db = db
        self.client = vbee_client
        self.config = config
        self.logger = logger

        self._lock = threading.RLock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._global_paused = False
        self._paused_jobs: Set[str] = set()
        self._cancelled_jobs: Set[str] = set()

        self._active_job_id: Optional[str] = None
        self._active_poll_count: int = 0
        self._worker_state: str = "idle"
        self._session_counters = {
            "completed": 0,
            "failed": 0,
            "retries": 0,
            "polls": 0,
        }
        self._sequence_counter = 0

        recovered = self.db.recover_interrupted_jobs()
        if recovered > 0:
            self.logger.warning(
                "Queue",
                f"Phát hiện {recovered} tác vụ bị gián đoạn từ phiên trước — đã chuyển sang trạng thái 'Gián đoạn'.",
            )

        self._thread: Optional[threading.Thread] = None
        if auto_start:
            self.start()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker_loop, name="VbeeTTSWorker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wakeup.set()

    def _next_index(self) -> int:
        with self._lock:
            self._sequence_counter += 1
            return self._sequence_counter

    def _build_output_path(self, title: str, audio_type: str, suffix: str = "") -> Path:
        out_dir = self.config.get_output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        pattern = self.config.get("output", "naming_pattern", "{date}_{index}_{slug}") or "{date}_{index}_{slug}"
        prefix = slugify_vietnamese(self.config.get("output", "prefix", "vbee") or "vbee", max_length=20)
        conflict_policy = self.config.get("output", "conflict_policy", "increment")

        now = datetime.now()
        idx = self._next_index()
        slug = slugify_vietnamese(title, max_length=42)
        base_name = pattern.format(
            prefix=prefix,
            date=now.strftime("%Y%m%d"),
            time=now.strftime("%H%M%S"),
            index=f"{idx:03d}",
            slug=slug,
        )
        base_name = slugify_vietnamese(base_name, max_length=80)
        if suffix:
            base_name = f"{base_name}_{suffix}"
        ext = (audio_type or "mp3").lower().lstrip(".")
        candidate = out_dir / f"{base_name}.{ext}"

        if not candidate.exists() or conflict_policy == "overwrite":
            return candidate
        if conflict_policy == "timestamp":
            return out_dir / f"{base_name}_{now.strftime('%H%M%S')}.{ext}"

        counter = 2
        while True:
            alt = out_dir / f"{base_name}_{counter}.{ext}"
            if not alt.exists():
                return alt
            counter += 1

    def enqueue(
        self,
        text: str,
        title: str = "",
        voice_code: Optional[str] = None,
        speed: Optional[float] = None,
        audio_type: Optional[str] = None,
        bitrate: Optional[int] = None,
        auto_merge: Optional[bool] = None,
        max_chunk_chars: Optional[int] = None,
        batch_id: str = "",
    ) -> Dict[str, Any]:
        raw_text = (text or "").strip()
        if not raw_text:
            raise ValueError("Nội dung văn bản không được để trống")

        tts_cfg = self.config.get_all().get("tts", {})
        v_code = (voice_code or tts_cfg.get("default_voice") or "hn_female_ngochuyen_full_48k-fhg").strip()
        spd = float(speed if speed is not None else tts_cfg.get("default_speed", 1.0))
        a_type = (audio_type or tts_cfg.get("default_audio_type") or "mp3").strip().lower()
        b_rate = int(bitrate if bitrate is not None else tts_cfg.get("default_bitrate", 128))
        merge_flag = bool(auto_merge if auto_merge is not None else tts_cfg.get("auto_merge_chunks", True))
        chunk_limit = int(max_chunk_chars if max_chunk_chars is not None else tts_cfg.get("max_chunk_chars", 1500))

        dict_entries = self.db.list_dictionary() if tts_cfg.get("apply_dictionary", True) else []
        prep = preprocess_and_chunk(
            raw_text,
            max_chars=chunk_limit,
            do_normalize=bool(tts_cfg.get("normalize_text", True)),
            dictionary_entries=dict_entries,
        )
        if not prep["chunks"]:
            raise ValueError("Văn bản sau khi chuẩn hóa không còn nội dung để đọc")

        job_id = f"job_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
        clean_title = (title or "").strip() or prep["processed_text"][:45]

        job = self.db.create_job(
            {
                "id": job_id,
                "title": clean_title,
                "original_text": raw_text,
                "processed_text": prep["processed_text"],
                "voice_code": v_code,
                "speed": spd,
                "audio_type": a_type,
                "bitrate": b_rate,
                "char_count": prep["char_count"],
                "chunk_count": prep["chunk_count"],
                "auto_merge": merge_flag,
                "batch_id": batch_id,
                "status": "pending",
                "status_detail": f"Chờ xử lý ({prep['chunk_count']} đoạn, {prep['char_count']} ký tự)",
            }
        )
        self.logger.info("Queue", f"Đã thêm tác vụ mới '{clean_title}' ({prep['chunk_count']} đoạn)", job_id=job_id)
        self.logger.log_queue_event("enqueued", f"Thêm job '{clean_title}'", job_id=job_id, stats=self.get_monitor_state())
        self._wakeup.set()
        return job

    def enqueue_batch(self, items: List[Dict[str, Any]], common_options: Dict[str, Any]) -> List[Dict[str, Any]]:
        if not items:
            raise ValueError("Danh sách hàng loạt trống")
        batch_id = f"batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
        created = []
        for idx, item in enumerate(items, start=1):
            text = (item.get("text") or "").strip()
            if not text:
                continue
            title = (item.get("title") or "").strip() or f"Muc_{idx:03d}"
            job = self.enqueue(
                text=text,
                title=title,
                voice_code=item.get("voice_code") or common_options.get("voice_code"),
                speed=item.get("speed") if item.get("speed") is not None else common_options.get("speed"),
                audio_type=common_options.get("audio_type"),
                bitrate=common_options.get("bitrate"),
                auto_merge=common_options.get("auto_merge"),
                max_chunk_chars=common_options.get("max_chunk_chars"),
                batch_id=batch_id,
            )
            created.append(job)
        if not created:
            raise ValueError("Không có mục hợp lệ nào trong danh sách hàng loạt")
        return created

    # --- Controls ---
    def pause_all(self) -> None:
        with self._lock:
            self._global_paused = True
        self.logger.warning("Queue", "Đã tạm dừng toàn bộ hàng đợi")
        self.logger.log_queue_event("pause_all", "Tạm dừng toàn bộ hàng đợi", stats=self.get_monitor_state())

    def resume_all(self) -> None:
        with self._lock:
            self._global_paused = False
            self._paused_jobs.clear()
        self.logger.info("Queue", "Đã tiếp tục chạy hàng đợi")
        self.logger.log_queue_event("resume_all", "Tiếp tục hàng đợi", stats=self.get_monitor_state())
        self._wakeup.set()

    def pause_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.db.get_job(job_id)
        if not job:
            return None
        with self._lock:
            self._paused_jobs.add(job_id)
        if job["status"] == "pending":
            job = self.db.update_job(job_id, status="paused", status_detail="Đã tạm dừng bởi người dùng")
        self.logger.log_queue_event("pause_job", f"Tạm dừng job {job_id}", job_id=job_id, stats=self.get_monitor_state())
        return job

    def resume_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.db.get_job(job_id)
        if not job:
            return None
        with self._lock:
            self._paused_jobs.discard(job_id)
            self._cancelled_jobs.discard(job_id)
        if job["status"] in ("paused", "interrupted"):
            job = self.db.update_job(job_id, status="pending", status_detail="Đang chờ tiếp tục xử lý")
        self._wakeup.set()
        self.logger.log_queue_event("resume_job", f"Tiếp tục job {job_id}", job_id=job_id, stats=self.get_monitor_state())
        return job

    def cancel_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.db.get_job(job_id)
        if not job:
            return None
        with self._lock:
            self._cancelled_jobs.add(job_id)
            self._paused_jobs.discard(job_id)
        if job["status"] in ("pending", "paused", "interrupted"):
            job = self.db.update_job(
                job_id,
                status="cancelled",
                status_detail="Đã hủy bởi người dùng",
                finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
        self.logger.warning("Queue", f"Đã yêu cầu hủy tác vụ {job_id}", job_id=job_id)
        self.logger.log_queue_event("cancel_job", f"Hủy job {job_id}", job_id=job_id, stats=self.get_monitor_state())
        return job

    def cancel_all(self) -> int:
        jobs = self.db.list_jobs(statuses=["pending", "paused", "sending", "rendering", "interrupted"], limit=500)
        count = 0
        for j in jobs:
            self.cancel_job(j["id"])
            count += 1
        return count

    def retry_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.db.get_job(job_id)
        if not job:
            return None
        with self._lock:
            self._cancelled_jobs.discard(job_id)
            self._paused_jobs.discard(job_id)
            self._session_counters["retries"] += 1
        updated = self.db.update_job(
            job_id,
            status="pending",
            progress=0,
            completed_chunks=0,
            error_message="",
            status_detail="Đang chờ thử lại",
            retry_count=int(job.get("retry_count", 0)) + 1,
            finished_at="",
        )
        self._wakeup.set()
        self.logger.info("Queue", f"Đã đưa tác vụ {job_id} vào hàng đợi thử lại", job_id=job_id)
        self.logger.log_queue_event("retry_job", f"Thử lại job {job_id}", job_id=job_id, stats=self.get_monitor_state())
        return updated

    def retry_failed_and_interrupted(self) -> int:
        jobs = self.db.list_jobs(statuses=["failed", "interrupted", "cancelled"], limit=500)
        for j in jobs:
            self.retry_job(j["id"])
        return len(jobs)

    def get_monitor_state(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "worker_state": self._worker_state,
                "global_paused": self._global_paused,
                "active_job_id": self._active_job_id,
                "active_poll_count": self._active_poll_count,
                "counters": dict(self._session_counters),
                "delay_between_requests": self.config.get("queue", "delay_between_requests", 2.0),
            }

    def _pick_next_pending(self) -> Optional[Dict[str, Any]]:
        pending = self.db.list_jobs(statuses=["pending"], limit=200)
        # FIFO order (oldest created_at first)
        pending.sort(key=lambda j: j["created_at"])
        with self._lock:
            for job in pending:
                if job["id"] not in self._paused_jobs and job["id"] not in self._cancelled_jobs:
                    return job
        return None

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                paused = self._global_paused
            if paused:
                self._worker_state = "paused"
                self._wakeup.wait(timeout=1.0)
                self._wakeup.clear()
                continue

            job = self._pick_next_pending()
            if not job:
                self._worker_state = "idle"
                self._active_job_id = None
                self._active_poll_count = 0
                self._wakeup.wait(timeout=1.0)
                self._wakeup.clear()
                continue

            self._process_job(job)

            delay = float(self.config.get("queue", "delay_between_requests", 2.0))
            if delay > 0 and not self._stop_event.is_set():
                self._worker_state = f"rate_limit_wait ({delay}s)"
                self._stop_event.wait(timeout=delay)

    def _process_job(self, job: Dict[str, Any]) -> None:
        job_id = job["id"]
        with self._lock:
            self._active_job_id = job_id
            self._active_poll_count = 0
            self._worker_state = "running"

        def is_cancelled() -> bool:
            with self._lock:
                return self._stop_event.is_set() or job_id in self._cancelled_jobs

        temp_job_dir = self.config.temp_dir / job_id
        temp_job_dir.mkdir(parents=True, exist_ok=True)

        try:
            max_chars = int(self.config.get("tts", "max_chunk_chars", 1500))
            prep = preprocess_and_chunk(job["processed_text"], max_chars=max_chars, do_normalize=False)
            chunks = prep["chunks"]
            total_chunks = max(1, len(chunks))

            self.db.update_job(
                job_id,
                chunk_count=total_chunks,
                completed_chunks=0,
                status="sending",
                progress=1,
                status_detail=f"Bắt đầu xử lý {total_chunks} đoạn...",
                error_message="",
            )
            self.logger.log_queue_event("job_started", f"Bắt đầu xử lý '{job['title']}' ({total_chunks} đoạn)", job_id=job_id, stats=self.get_monitor_state())

            chunk_files: List[Path] = []
            delay_between = float(self.config.get("queue", "delay_between_requests", 2.0))

            for idx, chunk_text in enumerate(chunks, start=1):
                if is_cancelled():
                    raise JobCancelledError("Tác vụ đã bị hủy")

                chunk_path = temp_job_dir / f"chunk_{idx:03d}.{job['audio_type']}"

                def _on_status(st: str, pct: int, detail: str, _idx: int = idx):
                    overall = int((((_idx - 1) + (pct / 100.0)) / total_chunks) * 95)
                    self.db.update_job(
                        job_id,
                        status=st,
                        progress=max(1, min(95, overall)),
                        status_detail=f"[Đoạn {_idx}/{total_chunks}] {detail}",
                    )

                def _on_poll(attempt: int, pct: int, st: str, _idx: int = idx):
                    with self._lock:
                        self._active_poll_count = attempt
                        self._session_counters["polls"] += 1
                    self.logger.log_queue_event(
                        "poll",
                        f"Đoạn {_idx}/{total_chunks} - Poll #{attempt}: {pct}% ({st})",
                        job_id=job_id,
                        stats=self.get_monitor_state(),
                    )

                self.client.synthesize_chunk(
                    text=chunk_text,
                    output_path=chunk_path,
                    voice_code=job["voice_code"],
                    speed=job["speed"],
                    audio_type=job["audio_type"],
                    bitrate=job["bitrate"],
                    job_id=job_id,
                    on_status=_on_status,
                    on_poll=_on_poll,
                    is_cancelled=is_cancelled,
                )
                chunk_files.append(chunk_path)
                self.db.update_job(job_id, completed_chunks=idx)

                if idx < total_chunks and delay_between > 0:
                    time.sleep(delay_between)

            # Finalize output files (single, merged, or kept as separate parts)
            merger = AudioMerger(self.config.get("maintenance", "ffmpeg_path", ""))
            final_files: List[str] = []
            primary_file: Path
            merge_note = ""

            if len(chunk_files) == 1:
                primary_file = self._build_output_path(job["title"], job["audio_type"])
                shutil.move(str(chunk_files[0]), str(primary_file))
                final_files = [primary_file.name]
            elif job.get("auto_merge", True):
                primary_file = self._build_output_path(job["title"], job["audio_type"])
                ok, msg = merger.merge_audio_files(chunk_files, primary_file)
                if ok:
                    final_files = [primary_file.name]
                    merge_note = msg
                else:
                    # Keep parts in output/ and notify clearly
                    self.logger.warning("AudioMerger", msg, job_id=job_id)
                    merge_note = msg
                    saved_parts: List[Path] = []
                    for i, cf in enumerate(chunk_files, start=1):
                        part_out = self._build_output_path(job["title"], job["audio_type"], suffix=f"part{i:02d}")
                        shutil.move(str(cf), str(part_out))
                        saved_parts.append(part_out)
                    primary_file = saved_parts[0]
                    final_files = [p.name for p in saved_parts]
            else:
                saved_parts = []
                for i, cf in enumerate(chunk_files, start=1):
                    part_out = self._build_output_path(job["title"], job["audio_type"], suffix=f"part{i:02d}")
                    shutil.move(str(cf), str(part_out))
                    saved_parts.append(part_out)
                primary_file = saved_parts[0]
                final_files = [p.name for p in saved_parts]

            out_dir = self.config.get_output_dir()
            total_size = sum((out_dir / fname).stat().st_size for fname in final_files if (out_dir / fname).exists())
            duration = merger.probe_duration(primary_file, bitrate_kbps=int(job.get("bitrate", 128)))

            with self._lock:
                self._session_counters["completed"] += 1

            detail_text = f"Hoàn tất -> {primary_file.name}"
            if merge_note and len(final_files) > 1:
                detail_text = f"Hoàn tất ({len(final_files)} đoạn lẻ — {merge_note})"

            self.db.update_job(
                job_id,
                status="completed",
                progress=100,
                completed_chunks=total_chunks,
                status_detail=detail_text,
                output_files=final_files,
                final_file=primary_file.name,
                file_size=total_size,
                duration_seconds=duration,
                finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            self.logger.success("Queue", f"Hoàn tất tác vụ '{job['title']}' -> {primary_file.name}", job_id=job_id)
            self.logger.log_queue_event("job_completed", f"Hoàn tất '{job['title']}'", job_id=job_id, stats=self.get_monitor_state())

        except JobCancelledError as exc:
            self.db.update_job(
                job_id,
                status="cancelled",
                status_detail=str(exc),
                finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            self.logger.warning("Queue", f"Tác vụ đã bị hủy: {job['title']}", job_id=job_id)
            self.logger.log_queue_event("job_cancelled", f"Đã hủy '{job['title']}'", job_id=job_id, stats=self.get_monitor_state())

        except Exception as exc:
            with self._lock:
                self._session_counters["failed"] += 1
            err_msg = str(exc)
            self.db.update_job(
                job_id,
                status="failed",
                status_detail="Thất bại",
                error_message=err_msg,
                finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            self.logger.error("Queue", f"Lỗi xử lý tác vụ '{job['title']}': {err_msg}", job_id=job_id, exc_info=True)
            self.logger.log_queue_event("job_failed", f"Lỗi '{job['title']}': {err_msg}", job_id=job_id, stats=self.get_monitor_state())

        finally:
            shutil.rmtree(temp_job_dir, ignore_errors=True)
            with self._lock:
                self._cancelled_jobs.discard(job_id)
                self._active_job_id = None
                self._active_poll_count = 0
