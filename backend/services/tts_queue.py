import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from backend.config_manager import ConfigManager
from backend.services.audio_merger import AudioMerger
from backend.services.auth_token import AuthError
from backend.services.db import Database
from backend.services.logger_service import LoggerService
from backend.services.text_processor import preprocess_and_chunk, smart_take_chunk
from backend.services.vbee_client import JobCancelledError, QuotaExceededError, VbeeClient
from backend.services.watermark_remover import WatermarkRemover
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
        chunk_limit = int(max_chunk_chars if max_chunk_chars is not None else tts_cfg.get("max_chunk_chars", 3000))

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
            max_chars = int(self.config.get("tts", "max_chunk_chars", 3000))
            auto_switch = bool(self.config.get("auth", "auto_switch_account", True))
            adaptive_quota = bool(self.config.get("auth", "adaptive_chunking_by_quota", True))
            watermark_enabled = bool(self.config.get("watermark", "enabled", True))
            delay_between = float(self.config.get("queue", "delay_between_requests", 2.0))

            full_text = (job["processed_text"] or "").strip()
            total_chars = max(1, len(full_text))
            est_chunks = max(1, preprocess_and_chunk(full_text, max_chars=max_chars, do_normalize=False)["chunk_count"])

            self.db.update_job(
                job_id,
                chunk_count=est_chunks,
                completed_chunks=0,
                status="sending",
                progress=1,
                status_detail=f"Bắt đầu xử lý (~{est_chunks} đoạn, {total_chars} ký tự)...",
                error_message="",
            )
            self.logger.log_queue_event(
                "job_started",
                f"Bắt đầu xử lý '{job['title']}' (~{est_chunks} đoạn, {total_chars} ký tự)",
                job_id=job_id,
                stats=self.get_monitor_state(),
            )

            chunk_files: List[Path] = []
            watermark_remover = WatermarkRemover(config=self.config, logger=self.logger)
            total_wm_removed = 0

            remaining_text = full_text
            processed_chars = 0
            chunk_idx = 0

            while remaining_text:
                if is_cancelled():
                    raise JobCancelledError("Tác vụ đã bị hủy")

                chunk_idx += 1
                failed_profiles: Set[str] = set()
                chunk_done = False

                while not chunk_done:
                    if is_cancelled():
                        raise JobCancelledError("Tác vụ đã bị hủy")

                    # Slice next clean chunk <= max_chars without cutting mid-sentence/mid-word
                    chunk_text, next_remaining = smart_take_chunk(remaining_text, max_chars)
                    chosen_profile: Optional[Dict[str, Any]] = None

                    if auto_switch:
                        chosen_profile = self.client.auth.select_profile_for_chars(
                            len(chunk_text), exclude_ids=failed_profiles
                        )
                        if chosen_profile is None and adaptive_quota:
                            best_prof = self.client.auth.get_best_available_profile(exclude_ids=failed_profiles)
                            if best_prof and int(best_prof["quota_remaining"]) >= 50:
                                fit_limit = min(max_chars, int(best_prof["quota_remaining"]))
                                chunk_text, next_remaining = smart_take_chunk(remaining_text, fit_limit)
                                chosen_profile = best_prof
                                self.logger.info(
                                    "Queue",
                                    f"Cắt thích ứng {len(chunk_text)} ký tự (không cắt giữa câu) để khớp hạn mức còn {best_prof['quota_remaining']} của '{best_prof['name']}'",
                                    job_id=job_id,
                                )

                        if chosen_profile is None:
                            raise RuntimeError(
                                "Tất cả tài khoản Vbee đã hết hạn mức ký tự hoặc không còn token hợp lệ. "
                                "Vui lòng thêm tài khoản mới hoặc nạp lại hạn mức trong mục 'Quản lý Token'."
                            )

                    prof_id = chosen_profile["id"] if chosen_profile else None
                    prof_label = f" [{chosen_profile['name']}]" if chosen_profile else ""
                    chunk_path = temp_job_dir / f"chunk_{chunk_idx:03d}.{job['audio_type']}"
                    cur_chunk_len = len(chunk_text)

                    def _on_status(st: str, pct: int, detail: str, _idx: int = chunk_idx, _pl: str = prof_label, _clen: int = cur_chunk_len):
                        done_ratio = (processed_chars + (_clen * (pct / 100.0))) / total_chars
                        overall = int(done_ratio * 92)
                        self.db.update_job(
                            job_id,
                            status=st,
                            progress=max(1, min(92, overall)),
                            status_detail=f"[Đoạn {_idx}{_pl}] {detail}",
                        )

                    def _on_poll(attempt: int, pct: int, st: str, _idx: int = chunk_idx):
                        with self._lock:
                            self._active_poll_count = attempt
                            self._session_counters["polls"] += 1
                        self.logger.log_queue_event(
                            "poll",
                            f"Đoạn {_idx} - Poll #{attempt}: {pct}% ({st})",
                            job_id=job_id,
                            stats=self.get_monitor_state(),
                        )

                    try:
                        if chosen_profile:
                            self.logger.info(
                                "Queue",
                                f"Đoạn {chunk_idx} ({len(chunk_text)} ký tự) -> tài khoản '{chosen_profile['name']}' (còn {chosen_profile['quota_remaining']} ký tự)",
                                job_id=job_id,
                            )

                        self.client.synthesize_chunk(
                            text=chunk_text,
                            output_path=chunk_path,
                            voice_code=job["voice_code"],
                            speed=job["speed"],
                            audio_type=job["audio_type"],
                            bitrate=job["bitrate"],
                            job_id=job_id,
                            profile_id=prof_id,
                            on_status=_on_status,
                            on_poll=_on_poll,
                            is_cancelled=is_cancelled,
                        )
                        if prof_id:
                            sync_res = self.client.auth.sync_quota_from_api(prof_id)
                            if not sync_res.get("ok"):
                                self.client.auth.deduct_quota(prof_id, len(chunk_text))

                        # Silent background watermark detection & removal per chunk before merging
                        if watermark_enabled:
                            self.db.update_job(
                                job_id,
                                status_detail=f"[Đoạn {chunk_idx}] Đang dò & xoá watermark ngầm...",
                            )
                            wm_res = watermark_remover.clean_audio_file(
                                chunk_path,
                                bitrate_kbps=int(job.get("bitrate", 128)),
                                job_id=job_id,
                            )
                            if wm_res.get("cleaned"):
                                total_wm_removed += len(wm_res.get("hits") or [])

                        chunk_files.append(chunk_path)
                        processed_chars += len(chunk_text)
                        remaining_text = next_remaining
                        chunk_done = True
                        self.db.update_job(
                            job_id,
                            chunk_count=max(est_chunks, chunk_idx),
                            completed_chunks=chunk_idx,
                        )

                    except QuotaExceededError as q_exc:
                        if auto_switch and prof_id:
                            self.client.auth.mark_quota_exhausted(prof_id, str(q_exc))
                            failed_profiles.add(prof_id)
                            self.logger.warning(
                                "Queue",
                                f"Tài khoản '{chosen_profile['name']}' báo hết hạn mức -> tự động chuyển tài khoản khác cho đoạn {chunk_idx}",
                                job_id=job_id,
                            )
                            continue
                        raise
                    except AuthError as a_exc:
                        if auto_switch and prof_id:
                            failed_profiles.add(prof_id)
                            self.logger.warning(
                                "Queue",
                                f"Tài khoản '{chosen_profile['name']}' lỗi xác thực ({a_exc}) -> thử tài khoản khác cho đoạn {chunk_idx}",
                                job_id=job_id,
                            )
                            continue
                        raise

                if remaining_text and delay_between > 0:
                    time.sleep(delay_between)

            total_chunks = len(chunk_files)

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
                self.db.update_job(job_id, progress=96, status_detail=f"Đang ghép {len(chunk_files)} đoạn âm thanh...")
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

            wm_suffix = f" (đã xoá {total_wm_removed} watermark)" if total_wm_removed > 0 else ""
            detail_text = f"Hoàn tất -> {primary_file.name}{wm_suffix}"
            if merge_note and len(final_files) > 1:
                detail_text = f"Hoàn tất ({len(final_files)} đoạn lẻ — {merge_note}){wm_suffix}"

            self.db.update_job(
                job_id,
                status="completed",
                progress=100,
                chunk_count=total_chunks,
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
