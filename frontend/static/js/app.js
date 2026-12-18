(() => {
  const state = {
    activeView: "single",
    voices: [],
    presets: [],
    settings: null,
    authStatus: null,
    tokenRemainingSec: null,
    batchItems: [],
    historyRows: [],
    selectedHistoryIds: new Set(),
    activeLogFile: null,
    estimateTimer: null,
    lastCompletedIds: new Set(),
  };

  const STATUS_LABELS = {
    pending: "Chờ xử lý",
    sending: "Đang gửi",
    rendering: "Đang render",
    completed: "Hoàn tất",
    failed: "Lỗi",
    cancelled: "Đã hủy",
    interrupted: "Gián đoạn",
    paused: "Tạm dừng",
  };

  document.addEventListener("DOMContentLoaded", () => {
    initNavigation();
    initSingleView();
    initBatchView();
    initQueueView();
    initHistoryView();
    initAuthView();
    initLogsView();
    initSettingsView();
    initAudioPlayer();
    initShortcuts();
    ConsoleDock.init();
    bootstrapData();

    // Live token countdown ticker (1s)
    setInterval(() => {
      if (typeof state.tokenRemainingSec === "number") {
        state.tokenRemainingSec = Math.max(0, state.tokenRemainingSec - 1);
        document.getElementById("headerTokenCountdown").textContent = VbeeAPI.formatCountdown(state.tokenRemainingSec);
      }
    }, 1000);

    // Periodic queue & stats refresh
    setInterval(() => {
      refreshQueue(true);
      if (state.activeView === "history") refreshStats();
    }, 2500);
  });

  async function bootstrapData() {
    await Promise.allSettled([
      loadVoices(),
      loadPresets(),
      loadSettings(),
      refreshAuth(),
      refreshStats(),
      refreshQueue(true),
    ]);
  }

  // ================= NAVIGATION =================
  function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === viewName));
    document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${viewName}`));
    document.getElementById("sidebar").classList.remove("open");

    if (viewName === "queue") refreshQueue();
    else if (viewName === "history") {
      refreshHistory();
      refreshStats();
    } else if (viewName === "auth") refreshAuth();
    else if (viewName === "logs") refreshLogFiles();
    else if (viewName === "settings") {
      loadSettings();
      loadDictionary();
    }
  }

  function initNavigation() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });
    document.getElementById("headerConnChip").addEventListener("click", () => switchView("auth"));
    document.getElementById("btnToggleSidebar").addEventListener("click", () => {
      document.getElementById("sidebar").classList.toggle("open");
    });
  }

  function initShortcuts() {
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && state.activeView === "single") {
        e.preventDefault();
        document.getElementById("btnSubmitSingle").click();
      }
    });
  }

  // ================= VOICES & PRESETS =================
  async function loadVoices() {
    try {
      const res = await VbeeAPI.get("/api/voices");
      state.voices = res.data || [];
      const opts = state.voices
        .map((v) => `<option value="${VbeeAPI.escapeHtml(v.code)}">${VbeeAPI.escapeHtml(v.name)} (${VbeeAPI.escapeHtml(v.region || "")})</option>`)
        .join("");
      document.getElementById("singleVoice").innerHTML = opts;
      document.getElementById("batchVoice").innerHTML = opts;
      document.getElementById("histVoiceFilter").innerHTML = `<option value="">Tất cả giọng đọc</option>` + opts;
    } catch (err) {
      Toast.error(err.message, "Không tải được danh sách giọng");
    }
  }

  async function loadPresets() {
    try {
      const res = await VbeeAPI.get("/api/presets");
      state.presets = res.data || [];
      const sel = document.getElementById("singlePresetSelect");
      sel.innerHTML =
        `<option value="">— Áp dụng Preset nhanh —</option>` +
        state.presets.map((p) => `<option value="${p.id}">${VbeeAPI.escapeHtml(p.name)}</option>`).join("");

      const chips = document.getElementById("presetChipList");
      if (!state.presets.length) {
        chips.innerHTML = `<span class="muted small">Chưa có preset nào.</span>`;
        return;
      }
      chips.innerHTML = state.presets
        .map(
          (p) => `
          <span class="preset-chip">
            <button type="button" data-apply-preset="${p.id}" title="Áp dụng">${VbeeAPI.escapeHtml(p.name)}</button>
            <button type="button" data-del-preset="${p.id}" title="Xóa preset">✕</button>
          </span>`
        )
        .join("");

      chips.querySelectorAll("[data-apply-preset]").forEach((b) =>
        b.addEventListener("click", () => applyPresetById(Number(b.dataset.applyPreset)))
      );
      chips.querySelectorAll("[data-del-preset]").forEach((b) =>
        b.addEventListener("click", () => deletePresetById(Number(b.dataset.delPreset)))
      );
    } catch {
      // ignore
    }
  }

  function applyPresetById(id) {
    const p = state.presets.find((x) => x.id === id);
    if (!p) return;
    const voiceSel = document.getElementById("singleVoice");
    if ([...voiceSel.options].some((o) => o.value === p.voice_code)) {
      voiceSel.value = p.voice_code;
      document.getElementById("singleCustomVoice").value = "";
    } else {
      document.getElementById("singleCustomVoice").value = p.voice_code;
    }
    document.getElementById("singleSpeed").value = p.speed;
    document.getElementById("singleSpeedVal").textContent = `${Number(p.speed).toFixed(2)}x`;
    document.getElementById("singleAudioType").value = p.audio_type;
    document.getElementById("singleBitrate").value = p.bitrate;
    Toast.success(`Đã áp dụng preset "${p.name}"`);
  }

  async function deletePresetById(id) {
    const p = state.presets.find((x) => x.id === id);
    if (!p) return;
    const ans = await CustomModal.confirmDelete({
      title: "Xóa Preset cấu hình",
      targetLabel: p.name,
      description: "Thao tác này không ảnh hưởng tới các file âm thanh đã tạo.",
    });
    if (!ans.confirmed) return;
    try {
      await VbeeAPI.del(`/api/presets/${id}`);
      Toast.success(`Đã xóa preset "${p.name}"`);
      loadPresets();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  // ================= VIEW 1: SINGLE TTS =================
  function initSingleView() {
    const textEl = document.getElementById("singleText");
    const maxChunkEl = document.getElementById("singleMaxChunk");
    const speedEl = document.getElementById("singleSpeed");

    speedEl.addEventListener("input", () => {
      document.getElementById("singleSpeedVal").textContent = `${Number(speedEl.value).toFixed(2)}x`;
    });

    const scheduleEstimate = () => {
      clearTimeout(state.estimateTimer);
      state.estimateTimer = setTimeout(updateSingleEstimate, 260);
    };
    textEl.addEventListener("input", scheduleEstimate);
    maxChunkEl.addEventListener("input", scheduleEstimate);

    document.getElementById("singlePresetSelect").addEventListener("change", (e) => {
      if (e.target.value) applyPresetById(Number(e.target.value));
    });

    document.getElementById("btnSavePreset").addEventListener("click", async () => {
      const name = await CustomModal.promptInput({
        title: "Lưu Preset cấu hình giọng đọc",
        label: "Tên Preset",
        placeholder: "Ví dụ: Ngọc Huyền - Đọc truyện 1.05x",
      });
      if (!name) return;
      const voice_code = document.getElementById("singleCustomVoice").value.trim() || document.getElementById("singleVoice").value;
      try {
        await VbeeAPI.post("/api/presets", {
          name,
          voice_code,
          speed: Number(speedEl.value),
          audio_type: document.getElementById("singleAudioType").value,
          bitrate: Number(document.getElementById("singleBitrate").value),
        });
        Toast.success(`Đã lưu preset "${name}"`);
        loadPresets();
      } catch (err) {
        Toast.error(err.message);
      }
    });

    document.getElementById("btnClearSingle").addEventListener("click", () => {
      textEl.value = "";
      document.getElementById("singleTitle").value = "";
      updateSingleEstimate();
    });

    document.getElementById("btnPreviewNormalize").addEventListener("click", async () => {
      const text = textEl.value.trim();
      if (!text) return Toast.warning("Vui lòng nhập văn bản trước khi xem trước.");
      try {
        const res = await VbeeAPI.post("/api/tts/estimate", {
          text,
          max_chunk_chars: Number(maxChunkEl.value || 1500),
        });
        const chunks = res.data.chunks || [];
        const html = chunks
          .map(
            (c, i) =>
              `<div style="margin-bottom:8px;padding:8px;background:var(--bg);border:1px solid var(--border);border-radius:6px">
                 <div class="small muted">Đoạn ${i + 1}/${chunks.length} (${c.length} ký tự)</div>
                 <div style="white-space:pre-wrap;margin-top:4px">${VbeeAPI.escapeHtml(c)}</div>
               </div>`
          )
          .join("");
        await CustomModal.alertBox({
          type: "info",
          title: `Xem trước tách đoạn (${chunks.length} đoạn, ${res.data.char_count} ký tự)`,
          htmlMessage: `<div style="max-height:340px;overflow:auto">${html}</div>`,
        });
      } catch (err) {
        Toast.error(err.message);
      }
    });

    const submitBtn = document.getElementById("btnSubmitSingle");
    submitBtn.addEventListener("click", async () => {
      const text = textEl.value.trim();
      if (!text) {
        Toast.warning("Vui lòng nhập nội dung văn bản cần đọc.");
        textEl.focus();
        return;
      }
      submitBtn.disabled = true;
      try {
        const voice_code = document.getElementById("singleCustomVoice").value.trim() || document.getElementById("singleVoice").value;
        const res = await VbeeAPI.post("/api/tts/single", {
          title: document.getElementById("singleTitle").value.trim(),
          text,
          voice_code,
          speed: Number(speedEl.value),
          audio_type: document.getElementById("singleAudioType").value,
          bitrate: Number(document.getElementById("singleBitrate").value),
          max_chunk_chars: Number(maxChunkEl.value || 1500),
          auto_merge: document.getElementById("singleAutoMerge").checked,
        });
        Toast.success(`Đã đưa "${res.data.title}" vào hàng đợi (${res.data.chunk_count} đoạn).`);
        refreshQueue();
      } catch (err) {
        CustomModal.alertBox({
          type: "error",
          title: "Không thể tạo tác vụ TTS",
          message: err.message,
          technicalDetail: err.payload || "",
        });
      } finally {
        submitBtn.disabled = false;
      }
    });
  }

  async function updateSingleEstimate() {
    const text = document.getElementById("singleText").value;
    if (!text.trim()) {
      document.getElementById("singleCharCount").textContent = "0 ký tự";
      document.getElementById("singleChunkEst").textContent = "0 đoạn dự kiến";
      return;
    }
    try {
      const res = await VbeeAPI.post("/api/tts/estimate", {
        text,
        max_chunk_chars: Number(document.getElementById("singleMaxChunk").value || 1500),
      });
      document.getElementById("singleCharCount").textContent = `${res.data.char_count.toLocaleString("vi-VN")} ký tự`;
      document.getElementById("singleChunkEst").textContent = `${res.data.chunk_count} đoạn dự kiến`;
    } catch {
      document.getElementById("singleCharCount").textContent = `${text.length} ký tự`;
    }
  }

  // ================= VIEW 2: BATCH TTS =================
  function initBatchView() {
    const dropZone = document.getElementById("batchDropZone");
    const fileInput = document.getElementById("batchFileInput");

    dropZone.addEventListener("click", () => fileInput.click());
    dropZone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropZone.classList.add("dragover");
    });
    dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
    dropZone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropZone.classList.remove("dragover");
      if (e.dataTransfer.files.length) handleBatchFileUpload(e.dataTransfer.files[0]);
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files.length) handleBatchFileUpload(fileInput.files[0]);
      fileInput.value = "";
    });

    document.getElementById("btnAddBatchRow").addEventListener("click", () => {
      state.batchItems.push({ title: `Muc_${String(state.batchItems.length + 1).padStart(3, "0")}`, text: "" });
      renderBatchItems();
    });

    document.getElementById("btnClearBatchList").addEventListener("click", () => {
      state.batchItems = [];
      renderBatchItems();
    });

    const submitBatchBtn = document.getElementById("btnSubmitBatch");
    submitBatchBtn.addEventListener("click", async () => {
      const valid = state.batchItems.filter((it) => (it.text || "").trim());
      if (!valid.length) return Toast.warning("Chưa có mục văn bản hợp lệ nào trong danh sách.");
      submitBatchBtn.disabled = true;
      try {
        const res = await VbeeAPI.post("/api/tts/batch", {
          items: valid,
          voice_code: document.getElementById("batchVoice").value,
          speed: Number(document.getElementById("batchSpeed").value || 1.0),
        });
        Toast.success(res.message);
        state.batchItems = [];
        renderBatchItems();
        switchView("queue");
      } catch (err) {
        CustomModal.alertBox({ type: "error", title: "Lỗi tạo hàng loạt", message: err.message });
      } finally {
        submitBatchBtn.disabled = false;
      }
    });

    renderBatchItems();
  }

  async function handleBatchFileUpload(file) {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("split_mode", document.getElementById("batchSplitMode").value);
    try {
      const res = await VbeeAPI.post("/api/tts/parse-file", fd);
      const parsed = res.data.items || [];
      state.batchItems = state.batchItems.concat(parsed);
      renderBatchItems();
      Toast.success(`Đã nạp ${parsed.length} mục từ file "${res.data.filename}".`);
    } catch (err) {
      CustomModal.alertBox({ type: "error", title: "Không đọc được file", message: err.message });
    }
  }

  function renderBatchItems() {
    document.getElementById("batchCountLabel").textContent = state.batchItems.length;
    const root = document.getElementById("batchItemsContainer");
    if (!state.batchItems.length) {
      root.innerHTML = `<div class="empty-state"><p>Chưa có mục nào. Hãy nạp file (.txt, .docx, .csv, .xlsx) hoặc bấm "+ Thêm dòng".</p></div>`;
      return;
    }
    root.innerHTML = state.batchItems
      .map(
        (it, idx) => `
        <div class="batch-row" data-bidx="${idx}">
          <input type="text" class="input b-title" value="${VbeeAPI.escapeHtml(it.title)}" placeholder="Tiêu đề / tên file" />
          <textarea class="textarea b-text" rows="2" placeholder="Nội dung cần đọc...">${VbeeAPI.escapeHtml(it.text)}</textarea>
          <button type="button" class="btn btn-danger-outline btn-xs b-del" title="Xóa dòng">✕</button>
        </div>`
      )
      .join("");

    root.querySelectorAll(".batch-row").forEach((row) => {
      const idx = Number(row.dataset.bidx);
      row.querySelector(".b-title").addEventListener("input", (e) => (state.batchItems[idx].title = e.target.value));
      row.querySelector(".b-text").addEventListener("input", (e) => (state.batchItems[idx].text = e.target.value));
      row.querySelector(".b-del").addEventListener("click", () => {
        state.batchItems.splice(idx, 1);
        renderBatchItems();
      });
    });
  }

  // ================= VIEW 3: QUEUE =================
  function initQueueView() {
    document.getElementById("btnQueuePauseAll").addEventListener("click", async () => {
      await VbeeAPI.post("/api/queue/pause-all");
      Toast.warning("Đã tạm dừng toàn bộ hàng đợi");
      refreshQueue();
    });
    document.getElementById("btnQueueResumeAll").addEventListener("click", async () => {
      await VbeeAPI.post("/api/queue/resume-all");
      Toast.success("Đã tiếp tục hàng đợi");
      refreshQueue();
    });
    document.getElementById("btnQueueRetryFailed").addEventListener("click", async () => {
      const res = await VbeeAPI.post("/api/queue/retry-failed");
      Toast.info(res.message);
      refreshQueue();
    });
    document.getElementById("btnQueueCancelAll").addEventListener("click", async () => {
      const ans = await CustomModal.confirmDelete({
        title: "Hủy tất cả tác vụ đang chờ",
        targetLabel: "toàn bộ hàng đợi đang chờ/chạy",
        description: "Các tác vụ đã hoàn tất trước đó sẽ không bị ảnh hưởng.",
        confirmLabel: "Hủy tất cả",
      });
      if (!ans.confirmed) return;
      const res = await VbeeAPI.post("/api/queue/cancel-all");
      Toast.warning(res.message);
      refreshQueue();
    });
  }

  async function refreshQueue(silent = false) {
    try {
      const res = await VbeeAPI.get("/api/queue");
      const jobs = res.data.jobs || [];
      const mon = res.data.monitor || {};

      // Notify on newly completed job
      jobs.forEach((j) => {
        if (j.status === "completed" && !state.lastCompletedIds.has(j.id)) {
          if (state.lastCompletedIds.size > 0) {
            Toast.success(`Hoàn tất: ${j.title}`, "Tạo giọng xong");
          }
          state.lastCompletedIds.add(j.id);
        }
      });

      const activeJobs = jobs.filter((j) => ["pending", "sending", "rendering", "paused"].includes(j.status));
      const badge = document.getElementById("navQueueBadge");
      badge.hidden = activeJobs.length === 0;
      badge.textContent = String(activeJobs.length);

      document.getElementById("qWorkerState").textContent = mon.global_paused ? "Đang tạm dừng" : mon.worker_state || "idle";
      document.getElementById("qPendingCount").textContent = String(jobs.filter((j) => j.status === "pending").length);
      document.getElementById("qActiveCount").textContent = String(jobs.filter((j) => ["sending", "rendering"].includes(j.status)).length);
      document.getElementById("qFailedCount").textContent = String(jobs.filter((j) => ["failed", "interrupted"].includes(j.status)).length);

      if (state.activeView !== "queue" && silent) return;
      const root = document.getElementById("queueListContainer");
      if (!jobs.length) {
        root.innerHTML = `<div class="empty-state"><p>Hàng đợi đang trống. Hãy tạo giọng mới ở mục "Tạo giọng (Single)" hoặc "Xử lý hàng loạt".</p></div>`;
        return;
      }

      root.innerHTML = jobs
        .slice(0, 80)
        .map((j) => {
          const stLabel = STATUS_LABELS[j.status] || j.status;
          const canPause = j.status === "pending";
          const canResume = ["paused", "interrupted"].includes(j.status);
          const canCancel = ["pending", "sending", "rendering", "paused", "interrupted"].includes(j.status);
          const canRetry = ["failed", "cancelled", "interrupted"].includes(j.status);
          const canPlay = j.status === "completed" && j.final_file;
          return `
            <div class="queue-item">
              <div class="queue-item-top">
                <div>
                  <span class="badge badge-${VbeeAPI.escapeHtml(j.status)}">${VbeeAPI.escapeHtml(stLabel)}</span>
                  <span class="queue-item-title" style="margin-left:6px">${VbeeAPI.escapeHtml(j.title)}</span>
                  <div class="queue-item-meta">${VbeeAPI.escapeHtml(j.voice_code)} • ${j.speed}x • ${j.char_count} ký tự • ${j.completed_chunks}/${j.chunk_count} đoạn • ${VbeeAPI.escapeHtml(j.created_at)}</div>
                </div>
                <div class="row-actions">
                  ${canPlay ? `<button class="btn btn-primary btn-xs" data-qplay="${j.id}">▶ Nghe</button>` : ""}
                  ${canPause ? `<button class="btn btn-secondary btn-xs" data-qact="pause" data-qid="${j.id}">Tạm dừng</button>` : ""}
                  ${canResume ? `<button class="btn btn-secondary btn-xs" data-qact="resume" data-qid="${j.id}">Tiếp tục</button>` : ""}
                  ${canRetry ? `<button class="btn btn-secondary btn-xs" data-qact="retry" data-qid="${j.id}">Thử lại</button>` : ""}
                  ${canCancel ? `<button class="btn btn-danger-outline btn-xs" data-qact="cancel" data-qid="${j.id}">Hủy</button>` : ""}
                </div>
              </div>
              <div class="progress-bar"><div class="progress-fill" style="width:${j.progress || 0}%"></div></div>
              <div class="small muted">${j.progress || 0}% — ${VbeeAPI.escapeHtml(j.status_detail || "")}</div>
              ${j.error_message ? `<div class="queue-item-err">${VbeeAPI.escapeHtml(j.error_message)}</div>` : ""}
            </div>`;
        })
        .join("");

      root.querySelectorAll("[data-qact]").forEach((b) => {
        b.addEventListener("click", async () => {
          try {
            const r = await VbeeAPI.post(`/api/queue/${b.dataset.qid}/${b.dataset.qact}`);
            Toast.info(r.message);
            refreshQueue();
          } catch (err) {
            Toast.error(err.message);
          }
        });
      });
      root.querySelectorAll("[data-qplay]").forEach((b) => {
        b.addEventListener("click", () => {
          const job = jobs.find((x) => x.id === b.dataset.qplay);
          if (job) playAudioJob(job);
        });
      });
    } catch {
      // ignore polling error
    }
  }

  // ================= VIEW 4: HISTORY & STATS =================
  function initHistoryView() {
    document.getElementById("btnHistFilter").addEventListener("click", refreshHistory);
    document.getElementById("histSearch").addEventListener("keydown", (e) => {
      if (e.key === "Enter") refreshHistory();
    });
    document.getElementById("histSelectAll").addEventListener("change", (e) => {
      if (e.target.checked) state.historyRows.forEach((r) => state.selectedHistoryIds.add(r.id));
      else state.selectedHistoryIds.clear();
      renderHistoryTable();
    });
    document.getElementById("btnHistoryExportCsv").addEventListener("click", () => window.open("/api/history/export?format=csv", "_blank"));
    document.getElementById("btnHistoryExportJson").addEventListener("click", () => window.open("/api/history/export?format=json", "_blank"));

    document.getElementById("btnHistoryZip").addEventListener("click", async () => {
      const ids = Array.from(state.selectedHistoryIds);
      if (!ids.length) return;
      try {
        const res = await fetch("/api/audio/zip", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids }),
        });
        if (!res.ok) throw new Error("Không thể nén file ZIP từ các mục đã chọn");
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "vbee_audio_bundle.zip";
        a.click();
        URL.revokeObjectURL(url);
        Toast.success("Đã tải xuống gói ZIP âm thanh");
      } catch (err) {
        Toast.error(err.message);
      }
    });

    document.getElementById("btnHistoryBulkDelete").addEventListener("click", async () => {
      const ids = Array.from(state.selectedHistoryIds);
      if (!ids.length) return;
      const totalBytes = state.historyRows
        .filter((r) => state.selectedHistoryIds.has(r.id))
        .reduce((acc, r) => acc + Number(r.file_size || 0), 0);

      const ans = await CustomModal.confirmDelete({
        title: "Xác nhận xóa hàng loạt",
        targetLabel: `${ids.length} mục lịch sử (tổng dung lượng audio: ${VbeeAPI.formatBytes(totalBytes)})`,
        description: "Thao tác xóa lịch sử không thể hoàn tác.",
        showDeleteFilesCheckbox: true,
        defaultDeleteFiles: true,
      });
      if (!ans.confirmed) return;
      try {
        const res = await VbeeAPI.post("/api/history/bulk-delete", { ids, delete_files: ans.deleteFiles });
        Toast.success(res.message);
        state.selectedHistoryIds.clear();
        refreshHistory();
        refreshStats();
      } catch (err) {
        Toast.error(err.message);
      }
    });
  }

  async function refreshStats() {
    try {
      const res = await VbeeAPI.get("/api/stats");
      const d = res.data;
      document.getElementById("headerCharsToday").textContent = Number(d.chars_today || 0).toLocaleString("vi-VN");
      document.getElementById("statCharsPeriod").textContent = `${Number(d.chars_today || 0).toLocaleString("vi-VN")} / ${Number(d.chars_week || 0).toLocaleString("vi-VN")}`;
      document.getElementById("statCharsMonth").textContent = Number(d.chars_month || 0).toLocaleString("vi-VN");
      document.getElementById("statSuccessFail").textContent = `${d.completed_count || 0} / ${d.failed_count || 0}`;
      document.getElementById("statDiskUsage").textContent = `${VbeeAPI.formatBytes(d.output_size_bytes)} / ${VbeeAPI.formatBytes(d.logs_size_bytes)}`;

      const ff = d.ffmpeg || {};
      const ffEl = document.getElementById("sidebarFfmpegStatus");
      ffEl.className = `ffmpeg-pill ${ff.available ? "ok" : "warn"}`;
      ffEl.textContent = ff.available ? "FFmpeg: Sẵn sàng ghép MP3" : "FFmpeg: Chưa có (chỉ xuất đoạn lẻ)";
    } catch {
      // ignore
    }
  }

  async function refreshHistory() {
    const params = new URLSearchParams();
    const s = document.getElementById("histSearch").value.trim();
    const v = document.getElementById("histVoiceFilter").value;
    const st = document.getElementById("histStatusFilter").value;
    const df = document.getElementById("histDateFrom").value;
    const dt = document.getElementById("histDateTo").value;
    if (s) params.set("search", s);
    if (v) params.set("voice_code", v);
    if (st) params.set("status", st);
    if (df) params.set("date_from", df);
    if (dt) params.set("date_to", dt);

    try {
      const res = await VbeeAPI.get(`/api/history?${params.toString()}`);
      state.historyRows = res.data || [];
      renderHistoryTable();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  function renderHistoryTable() {
    const tbody = document.getElementById("historyTableBody");
    const empty = document.getElementById("historyEmptyState");
    const selCount = state.selectedHistoryIds.size;
    document.getElementById("btnHistoryZip").disabled = selCount === 0;
    document.getElementById("btnHistoryBulkDelete").disabled = selCount === 0;

    if (!state.historyRows.length) {
      tbody.innerHTML = "";
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    tbody.innerHTML = state.historyRows
      .map((r) => {
        const checked = state.selectedHistoryIds.has(r.id) ? "checked" : "";
        const stLabel = STATUS_LABELS[r.status] || r.status;
        const snippet = (r.original_text || "").slice(0, 70);
        return `
          <tr>
            <td><input type="checkbox" class="h-cb" data-hid="${r.id}" ${checked} /></td>
            <td>
              <strong>${VbeeAPI.escapeHtml(r.title)}</strong>
              <div class="muted small">${VbeeAPI.escapeHtml(snippet)}${r.original_text.length > 70 ? "..." : ""}</div>
            </td>
            <td class="small"><div>${VbeeAPI.escapeHtml(r.voice_code)}</div><div class="muted">${r.speed}x • ${r.audio_type.toUpperCase()}</div></td>
            <td class="small"><div>${r.char_count} ký tự</div><div class="muted">${VbeeAPI.formatDuration(r.duration_seconds)} • ${VbeeAPI.formatBytes(r.file_size)}</div></td>
            <td><span class="badge badge-${VbeeAPI.escapeHtml(r.status)}">${VbeeAPI.escapeHtml(stLabel)}</span></td>
            <td class="small muted">${VbeeAPI.escapeHtml(r.created_at)}</td>
            <td>
              <div class="row-actions">
                ${r.file_exists ? `<button class="btn btn-primary btn-xs" data-hplay="${r.id}" title="Nghe thử">▶</button>` : ""}
                ${r.file_exists ? `<a class="btn btn-secondary btn-xs" href="/api/audio/${r.id}/download" title="Tải xuống">⬇</a>` : ""}
                ${r.file_exists ? `<button class="btn btn-secondary btn-xs" data-hopen="${r.id}" title="Mở thư mục">📁</button>` : ""}
                <button class="btn btn-secondary btn-xs" data-hrerun="${r.id}" title="Tạo lại">↻</button>
                <button class="btn btn-danger-outline btn-xs" data-hdel="${r.id}" title="Xóa">🗑</button>
              </div>
            </td>
          </tr>`;
      })
      .join("");

    tbody.querySelectorAll(".h-cb").forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) state.selectedHistoryIds.add(cb.dataset.hid);
        else state.selectedHistoryIds.delete(cb.dataset.hid);
        document.getElementById("btnHistoryZip").disabled = state.selectedHistoryIds.size === 0;
        document.getElementById("btnHistoryBulkDelete").disabled = state.selectedHistoryIds.size === 0;
      });
    });
    tbody.querySelectorAll("[data-hplay]").forEach((b) =>
      b.addEventListener("click", () => {
        const job = state.historyRows.find((x) => x.id === b.dataset.hplay);
        if (job) playAudioJob(job);
      })
    );
    tbody.querySelectorAll("[data-hopen]").forEach((b) =>
      b.addEventListener("click", async () => {
        try {
          const r = await VbeeAPI.post(`/api/audio/${b.dataset.hopen}/open-folder`);
          Toast.info(r.message);
        } catch (err) {
          Toast.error(err.message);
        }
      })
    );
    tbody.querySelectorAll("[data-hrerun]").forEach((b) =>
      b.addEventListener("click", async () => {
        try {
          const r = await VbeeAPI.post(`/api/history/${b.dataset.hrerun}/rerun`);
          Toast.success(r.message);
          refreshQueue();
        } catch (err) {
          Toast.error(err.message);
        }
      })
    );
    tbody.querySelectorAll("[data-hdel]").forEach((b) =>
      b.addEventListener("click", async () => {
        const job = state.historyRows.find((x) => x.id === b.dataset.hdel);
        if (!job) return;
        const ans = await CustomModal.confirmDelete({
          title: "Xác nhận xóa mục lịch sử",
          targetLabel: job.title,
          description: job.final_file ? `File đầu ra: ${job.final_file} (${VbeeAPI.formatBytes(job.file_size)})` : "",
          showDeleteFilesCheckbox: Boolean(job.final_file),
          defaultDeleteFiles: true,
        });
        if (!ans.confirmed) return;
        try {
          await VbeeAPI.del(`/api/history/${job.id}?delete_files=${ans.deleteFiles ? "true" : "false"}`);
          Toast.success(`Đã xóa "${job.title}"`);
          state.selectedHistoryIds.delete(job.id);
          refreshHistory();
          refreshStats();
        } catch (err) {
          Toast.error(err.message);
        }
      })
    );
  }

  // ================= AUDIO PLAYER =================
  function initAudioPlayer() {
    const audio = document.getElementById("audioElement");
    document.getElementById("audioPlaybackRate").addEventListener("change", (e) => {
      audio.playbackRate = Number(e.target.value || 1);
    });
    document.getElementById("btnCloseAudioBar").addEventListener("click", () => {
      audio.pause();
      document.getElementById("audioPlayerBar").hidden = true;
    });
  }

  function playAudioJob(job) {
    const bar = document.getElementById("audioPlayerBar");
    const audio = document.getElementById("audioElement");
    document.getElementById("audioPlayerTitle").textContent = job.title;
    document.getElementById("audioPlayerMeta").textContent = `${job.final_file} • ${VbeeAPI.formatBytes(job.file_size)}`;
    audio.src = `/api/audio/${job.id}?t=${Date.now()}`;
    audio.playbackRate = Number(document.getElementById("audioPlaybackRate").value || 1);
    bar.hidden = false;
    audio.play().catch(() => {});
  }

  // ================= VIEW 5: AUTH & PROFILES =================
  function initAuthView() {
    document.getElementById("btnTestToken").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await VbeeAPI.post("/api/auth/test", {});
        Toast.success(res.data.message);
      } catch (err) {
        CustomModal.alertBox({
          type: "warning",
          title: "Kiểm tra kết nối thất bại",
          message: err.message,
          technicalDetail: err.payload || "",
        });
      } finally {
        btn.disabled = false;
        refreshAuth();
      }
    });

    document.getElementById("btnRefreshTokenNow").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await VbeeAPI.post("/api/auth/refresh", {});
        Toast.success(res.message);
      } catch (err) {
        CustomModal.alertBox({
          type: "error",
          title: "Làm mới token thất bại",
          message: err.message,
        });
      } finally {
        btn.disabled = false;
        refreshAuth();
      }
    });

    document.getElementById("btnSaveTokens").addEventListener("click", async () => {
      const name = document.getElementById("authProfileName").value.trim();
      const access = document.getElementById("authAccessToken").value.trim();
      const refresh = document.getElementById("authRefreshToken").value.trim();
      const payloadRaw = document.getElementById("authRefreshPayload").value.trim() || "{}";
      const quota_limit = Number(document.getElementById("authQuotaLimit").value || 3000);
      const quota_remaining = Number(document.getElementById("authQuotaRemaining").value || 0);
      const enabled = document.getElementById("authProfileEnabled").checked;
      let refresh_payload;
      try {
        refresh_payload = JSON.parse(payloadRaw);
      } catch {
        return Toast.error("Refresh Payload không phải JSON hợp lệ.");
      }

      const body = { name, refresh_payload, quota_limit, quota_remaining, enabled };
      if (access) body.access_token = access;
      if (refresh) body.refresh_token = refresh;

      try {
        const res = await VbeeAPI.post("/api/auth/token", body);
        Toast.success(res.message);
        document.getElementById("authAccessToken").value = "";
        document.getElementById("authRefreshToken").value = "";
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      }
    });

    document.getElementById("btnResetAllQuotas").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Đang đồng bộ...";
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/sync-quotas");
        Toast.success(res.message);
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = origText;
      }
    });

    document.getElementById("btnNewProfile").addEventListener("click", async () => {
      const name = await CustomModal.promptInput({
        title: "Tạo Profile tài khoản mới",
        label: "Tên Profile",
        placeholder: "Ví dụ: Tài khoản phụ 2",
      });
      if (!name) return;
      try {
        await VbeeAPI.post("/api/auth/profiles", { name });
        Toast.success(`Đã tạo profile "${name}"`);
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      }
    });
  }

  async function refreshAuth() {
    try {
      const [stRes, profRes] = await Promise.all([VbeeAPI.get("/api/auth/status"), VbeeAPI.get("/api/auth/profiles")]);
      const st = stRes.data;
      state.authStatus = st;
      state.tokenRemainingSec = st.access_info ? st.access_info.remaining_seconds : null;

      // Update Header
      const dot = document.getElementById("headerConnDot");
      dot.className = "status-dot";
      if (st.connection_state === "connected") dot.classList.add("connected");
      else if (["expiring_soon", "needs_refresh"].includes(st.connection_state)) dot.classList.add("warning");
      else dot.classList.add("danger");

      document.getElementById("headerConnText").textContent = `${st.profile_name}: ${st.connection_label}`;
      document.getElementById("headerTokenCountdown").textContent = VbeeAPI.formatCountdown(state.tokenRemainingSec);

      // Update Auth View
      document.getElementById("authProfileName").value = st.profile_name || "";
      document.getElementById("authQuotaLimit").value = st.quota_limit ?? 3000;
      document.getElementById("authQuotaRemaining").value = st.quota_remaining ?? 3000;
      document.getElementById("authProfileEnabled").checked = st.enabled !== false;
      document.getElementById("authRefreshPayload").value = JSON.stringify(st.refresh_payload || {}, null, 2);

      const qSum = profRes.quota_summary || {};
      const qSumEl = document.getElementById("authQuotaSummary");
      if (qSumEl) {
        qSumEl.innerHTML = `
          <div><strong>Tổng hạn mức đa tài khoản:</strong> <strong>${Number(qSum.total_remaining || 0).toLocaleString()}</strong> / ${Number(qSum.total_limit || 0).toLocaleString()} ký tự</div>
          <div class="muted small">Tài khoản sẵn sàng: <strong>${qSum.eligible_profiles || 0}/${qSum.total_profiles || 0}</strong> • Lớn nhất còn: <strong>${Number(qSum.max_single_remaining || 0).toLocaleString()}</strong> ký tự</div>
        `;
      }

      const acc = st.access_info || {};
      const ref = st.refresh_info || {};
      const claims = acc.claims || {};
      document.getElementById("authStatusCard").innerHTML = `
        <div><strong>Trạng thái:</strong> ${VbeeAPI.escapeHtml(st.connection_label)} • <strong>Hạn mức:</strong> ${Number(st.quota_remaining ?? 0).toLocaleString()} / ${Number(st.quota_limit ?? 3000).toLocaleString()} ký tự</div>
        <div><strong>Tài khoản JWT:</strong> ${VbeeAPI.escapeHtml(claims.email || claims.username || "Chưa có thông tin")}</div>
        <div><strong>Access Token:</strong> <code>${VbeeAPI.escapeHtml(st.access_token_masked || "(chưa nhập)")}</code> — Hạn còn: <strong>${VbeeAPI.escapeHtml(VbeeAPI.formatCountdown(acc.remaining_seconds))}</strong></div>
        <div><strong>Refresh Token:</strong> <code>${VbeeAPI.escapeHtml(st.refresh_token_masked || "(chưa nhập)")}</code> — ${ref.is_jwt ? `Hạn còn: <strong>${VbeeAPI.escapeHtml(VbeeAPI.formatCountdown(ref.remaining_seconds))}</strong>` : (st.has_refresh_token ? "Đã lưu (opaque)" : "Chưa có")}</div>
        <div class="muted small">Cập nhật gần nhất: ${VbeeAPI.escapeHtml(st.updated_at || "—")} • Gia hạn gần nhất: ${VbeeAPI.escapeHtml(st.last_refresh_at || "—")}</div>
      `;

      const listEl = document.getElementById("authProfileList");
      listEl.innerHTML = (profRes.data || [])
        .map(
          (p) => `
          <div class="profile-row ${p.is_active ? "active" : ""}">
            <div>
              <strong>${VbeeAPI.escapeHtml(p.name)}</strong>
              ${p.is_active ? `<span class="badge badge-completed">Đang chọn</span>` : ""}
              ${p.quota_exhausted ? `<span class="badge badge-failed">Hết hạn mức</span>` : (p.enabled === false ? `<span class="badge badge-paused">Tạm tắt</span>` : `<span class="badge badge-pending">Còn ${Number(p.quota_remaining || 0).toLocaleString()}/${Number(p.quota_limit || 3000).toLocaleString()}</span>`)}
              <div class="muted small">${VbeeAPI.escapeHtml(p.access_info?.claims?.email || p.access_token_masked || "Chưa có token")}</div>
            </div>
            <div class="row-actions">
              <button class="btn btn-secondary btn-xs" data-presetq="${p.id}" title="Đồng bộ hạn mức thực tế từ Vbee API (/api/v1/me)">↻</button>
              ${!p.is_active ? `<button class="btn btn-secondary btn-xs" data-pact="${p.id}">Chọn</button>` : ""}
              ${(profRes.data || []).length > 1 ? `<button class="btn btn-danger-outline btn-xs" data-pdel="${p.id}" data-pname="${VbeeAPI.escapeHtml(p.name)}">Xóa</button>` : ""}
            </div>
          </div>`
        )
        .join("");

      listEl.querySelectorAll("[data-presetq]").forEach((b) =>
        b.addEventListener("click", async () => {
          b.disabled = true;
          try {
            const r = await VbeeAPI.post(`/api/auth/profiles/${b.dataset.presetq}/sync-quota`);
            Toast.success(r.message);
            refreshAuth();
          } catch (err) {
            Toast.error(err.message);
          } finally {
            b.disabled = false;
          }
        })
      );

      listEl.querySelectorAll("[data-pact]").forEach((b) =>
        b.addEventListener("click", async () => {
          const r = await VbeeAPI.post(`/api/auth/profiles/${b.dataset.pact}/activate`);
          Toast.success(r.message);
          refreshAuth();
        })
      );
      listEl.querySelectorAll("[data-pdel]").forEach((b) =>
        b.addEventListener("click", async () => {
          const ans = await CustomModal.confirmDelete({
            title: "Xóa Profile tài khoản",
            targetLabel: b.dataset.pname,
            description: "Token của profile này sẽ bị xóa khỏi data/tokens.json.",
          });
          if (!ans.confirmed) return;
          try {
            await VbeeAPI.del(`/api/auth/profiles/${b.dataset.pdel}`);
            Toast.success("Đã xóa profile");
            refreshAuth();
          } catch (err) {
            Toast.error(err.message);
          }
        })
      );
    } catch {
      // ignore
    }
  }

  // ================= VIEW 6: LOGS =================
  function initLogsView() {
    document.getElementById("btnRefreshLogFiles").addEventListener("click", refreshLogFiles);
    document.getElementById("btnApplyLogFilter").addEventListener("click", () => {
      if (state.activeLogFile) loadLogFileContent(state.activeLogFile);
    });
    document.getElementById("btnDownloadCurrentLog").addEventListener("click", () => {
      if (state.activeLogFile) window.open(`/api/logs/${encodeURIComponent(state.activeLogFile)}/download`, "_blank");
    });
    document.getElementById("btnDeleteCurrentLog").addEventListener("click", async () => {
      if (!state.activeLogFile) return;
      const ans = await CustomModal.confirmDelete({
        title: "Xóa / Làm trống file log",
        targetLabel: state.activeLogFile,
        description: "Nếu là file log đang ghi (app.log/error.log), hệ thống sẽ làm trống nội dung an toàn.",
      });
      if (!ans.confirmed) return;
      try {
        const res = await VbeeAPI.del(`/api/logs/${encodeURIComponent(state.activeLogFile)}`);
        Toast.success(res.message);
        refreshLogFiles();
      } catch (err) {
        Toast.error(err.message);
      }
    });
  }

  async function refreshLogFiles() {
    try {
      const res = await VbeeAPI.get("/api/logs");
      const files = res.data || [];
      const listEl = document.getElementById("logFileList");
      if (!files.length) {
        listEl.innerHTML = `<div class="muted small">Chưa có file log nào.</div>`;
        return;
      }
      if (!state.activeLogFile || !files.some((f) => f.name === state.activeLogFile)) {
        state.activeLogFile = files[0].name;
      }
      listEl.innerHTML = files
        .map(
          (f) => `
          <button type="button" class="log-file-btn ${f.name === state.activeLogFile ? "active" : ""}" data-lfile="${VbeeAPI.escapeHtml(f.name)}">
            <span>${VbeeAPI.escapeHtml(f.name)}</span>
            <span class="muted small">${VbeeAPI.formatBytes(f.size_bytes)}</span>
          </button>`
        )
        .join("");

      listEl.querySelectorAll("[data-lfile]").forEach((b) =>
        b.addEventListener("click", () => {
          state.activeLogFile = b.dataset.lfile;
          listEl.querySelectorAll(".log-file-btn").forEach((x) => x.classList.toggle("active", x === b));
          loadLogFileContent(state.activeLogFile);
        })
      );
      loadLogFileContent(state.activeLogFile);
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function loadLogFileContent(filename) {
    document.getElementById("logViewerTitle").textContent = filename;
    document.getElementById("btnDownloadCurrentLog").disabled = false;
    document.getElementById("btnDeleteCurrentLog").disabled = false;
    const params = new URLSearchParams();
    const s = document.getElementById("logSearchInput").value.trim();
    const lvl = document.getElementById("logLevelFilter").value;
    if (s) params.set("search", s);
    if (lvl) params.set("level", lvl);
    try {
      const res = await VbeeAPI.get(`/api/logs/${encodeURIComponent(filename)}?${params.toString()}`);
      const lines = res.data.lines || [];
      document.getElementById("logFileContent").textContent = lines.length ? lines.join("\n") : "(Không có dòng log nào phù hợp bộ lọc)";
    } catch (err) {
      document.getElementById("logFileContent").textContent = `Lỗi đọc log: ${err.message}`;
    }
  }

  // ================= VIEW 7: SETTINGS & DICTIONARY =================
  function initSettingsView() {
    document.getElementById("btnSaveSettings").addEventListener("click", saveSettings);
    document.getElementById("btnExportSettings").addEventListener("click", () => window.open("/api/settings/export", "_blank"));
    document.getElementById("btnImportSettings").addEventListener("click", () => document.getElementById("importSettingsInput").click());
    document.getElementById("importSettingsInput").addEventListener("change", async (e) => {
      const file = e.target.files[0];
      e.target.value = "";
      if (!file) return;
      try {
        const parsed = JSON.parse(await file.text());
        const res = await VbeeAPI.post("/api/settings/import", parsed);
        Toast.success(res.message);
        loadSettings();
      } catch (err) {
        Toast.error(`Không thể nhập cấu hình: ${err.message}`);
      }
    });

    document.getElementById("btnCleanupTemp").addEventListener("click", async () => {
      try {
        const prev = await VbeeAPI.get("/api/system/cleanup-preview");
        const d = prev.data;
        const ans = await CustomModal.confirmDelete({
          title: "Dọn dẹp thư mục tạm (temp/)",
          targetLabel: `${d.temp_file_count} file tạm (${VbeeAPI.formatBytes(d.temp_bytes)})`,
          description: `Ngoài ra có ${d.failed_job_count} tác vụ lỗi/hủy trong lịch sử (chỉ dọn file tạm trong temp/).`,
          confirmLabel: "Dọn dẹp ngay",
        });
        if (!ans.confirmed) return;
        const res = await VbeeAPI.post("/api/system/cleanup", { clear_temp: true, clear_failed_jobs: false });
        Toast.success(`Đã giải phóng ${VbeeAPI.formatBytes(res.data.freed_bytes)} (${res.data.removed_files} file).`);
        refreshStats();
      } catch (err) {
        Toast.error(err.message);
      }
    });

    document.getElementById("btnAddDict").addEventListener("click", async () => {
      const src = document.getElementById("dictSource").value.trim();
      const rep = document.getElementById("dictReplace").value.trim();
      if (!src) return Toast.warning("Vui lòng nhập từ gốc cần thay thế.");
      try {
        await VbeeAPI.post("/api/dictionary", {
          source_term: src,
          replacement: rep,
          is_regex: document.getElementById("dictRegex").checked,
          case_sensitive: document.getElementById("dictCase").checked,
          enabled: true,
        });
        document.getElementById("dictSource").value = "";
        document.getElementById("dictReplace").value = "";
        Toast.success("Đã lưu mục từ điển phát âm");
        loadDictionary();
      } catch (err) {
        Toast.error(err.message);
      }
    });
  }

  async function loadSettings() {
    try {
      const res = await VbeeAPI.get("/api/settings");
      const c = res.data;
      state.settings = c;
      document.getElementById("setOutputDir").value = c.output.directory || "output";
      document.getElementById("setNamingPattern").value = c.output.naming_pattern || "{date}_{index}_{slug}";
      document.getElementById("setPrefix").value = c.output.prefix || "vbee";
      document.getElementById("setConflictPolicy").value = c.output.conflict_policy || "increment";
      document.getElementById("setMaxChunkChars").value = c.tts.max_chunk_chars || 3000;
      document.getElementById("setFfmpegPath").value = c.maintenance.ffmpeg_path || "";
      document.getElementById("setAutoMerge").checked = Boolean(c.tts.auto_merge_chunks);
      document.getElementById("setNormalizeText").checked = Boolean(c.tts.normalize_text);
      document.getElementById("setApplyDict").checked = Boolean(c.tts.apply_dictionary);
      document.getElementById("setAutoSwitchAccount").checked = c.auth?.auto_switch_account !== false;
      document.getElementById("setAdaptiveQuotaChunk").checked = c.auth?.adaptive_chunking_by_quota !== false;

      const wm = c.watermark || {};
      document.getElementById("setWatermarkEnabled").checked = wm.enabled !== false;
      document.getElementById("setWatermarkEngine").value = wm.engine || "auto";
      document.getElementById("setWatermarkScanMode").value = wm.scan_mode || "full";
      document.getElementById("setWatermarkKeywords").value = (wm.keywords || []).join("\n");

      document.getElementById("setInitialWait").value = c.queue.initial_wait_seconds;
      document.getElementById("setPollInterval").value = c.queue.poll_interval_seconds;
      document.getElementById("setMaxPolls").value = c.queue.max_poll_attempts;
      document.getElementById("setTimeout").value = c.queue.request_timeout_seconds;
      document.getElementById("setDelayBetween").value = c.queue.delay_between_requests;
      document.getElementById("setMaxRetries").value = c.queue.max_retries;
      document.getElementById("setLogDays").value = c.maintenance.log_retention_days;
      document.getElementById("setHistoryDays").value = c.maintenance.history_retention_days;

      // Sync defaults to Single View
      document.getElementById("singleMaxChunk").value = c.tts.max_chunk_chars || 3000;
      document.getElementById("singleAutoMerge").checked = Boolean(c.tts.auto_merge_chunks);
    } catch {
      // ignore
    }
  }

  async function saveSettings() {
    const payload = {
      output: {
        directory: document.getElementById("setOutputDir").value.trim() || "output",
        naming_pattern: document.getElementById("setNamingPattern").value.trim() || "{date}_{index}_{slug}",
        prefix: document.getElementById("setPrefix").value.trim() || "vbee",
        conflict_policy: document.getElementById("setConflictPolicy").value,
      },
      tts: {
        max_chunk_chars: Number(document.getElementById("setMaxChunkChars").value || 3000),
        auto_merge_chunks: document.getElementById("setAutoMerge").checked,
        normalize_text: document.getElementById("setNormalizeText").checked,
        apply_dictionary: document.getElementById("setApplyDict").checked,
      },
      auth: {
        auto_switch_account: document.getElementById("setAutoSwitchAccount").checked,
        adaptive_chunking_by_quota: document.getElementById("setAdaptiveQuotaChunk").checked,
      },
      watermark: {
        enabled: document.getElementById("setWatermarkEnabled").checked,
        engine: document.getElementById("setWatermarkEngine").value || "auto",
        scan_mode: document.getElementById("setWatermarkScanMode").value || "full",
        keywords: document
          .getElementById("setWatermarkKeywords")
          .value.split("\n")
          .map((s) => s.trim())
          .filter(Boolean),
      },
      queue: {
        initial_wait_seconds: Number(document.getElementById("setInitialWait").value || 10),
        poll_interval_seconds: Number(document.getElementById("setPollInterval").value || 2),
        max_poll_attempts: Number(document.getElementById("setMaxPolls").value || 30),
        request_timeout_seconds: Number(document.getElementById("setTimeout").value || 20),
        delay_between_requests: Number(document.getElementById("setDelayBetween").value || 2),
        max_retries: Number(document.getElementById("setMaxRetries").value || 3),
      },
      maintenance: {
        ffmpeg_path: document.getElementById("setFfmpegPath").value.trim(),
        log_retention_days: Number(document.getElementById("setLogDays").value || 14),
        history_retention_days: Number(document.getElementById("setHistoryDays").value || 90),
      },
    };
    try {
      const res = await VbeeAPI.put("/api/settings", payload);
      Toast.success(res.message);
      refreshStats();
    } catch (err) {
      Toast.error(err.message);
    }
  }

  async function loadDictionary() {
    try {
      const res = await VbeeAPI.get("/api/dictionary");
      const items = res.data || [];
      const root = document.getElementById("dictListContainer");
      if (!items.length) {
        root.innerHTML = `<div class="muted small">Chưa có quy tắc thay thế phát âm nào.</div>`;
        return;
      }
      root.innerHTML = items
        .map(
          (d) => `
          <div class="dict-row">
            <div>
              <code>${VbeeAPI.escapeHtml(d.source_term)}</code> → <strong>${VbeeAPI.escapeHtml(d.replacement)}</strong>
              ${d.is_regex ? `<span class="badge badge-pending">Regex</span>` : ""}
              ${d.case_sensitive ? `<span class="badge badge-pending">Phân biệt hoa/thường</span>` : ""}
            </div>
            <button class="btn btn-danger-outline btn-xs" data-ddel="${d.id}" data-dsrc="${VbeeAPI.escapeHtml(d.source_term)}">Xóa</button>
          </div>`
        )
        .join("");

      root.querySelectorAll("[data-ddel]").forEach((b) =>
        b.addEventListener("click", async () => {
          const ans = await CustomModal.confirmDelete({
            title: "Xóa mục từ điển phát âm",
            targetLabel: b.dataset.dsrc,
          });
          if (!ans.confirmed) return;
          await VbeeAPI.del(`/api/dictionary/${b.dataset.ddel}`);
          Toast.success("Đã xóa mục từ điển");
          loadDictionary();
        })
      );
    } catch {
      // ignore
    }
  }
})();
