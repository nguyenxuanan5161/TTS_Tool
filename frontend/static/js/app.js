(() => {
  const state = {
    activeView: "single",
    voices: [],
    presets: [],
    settings: null,
    authStatus: null,
    authProfiles: [],
    authQuotaSummary: null,
    authFetchedAt: 0,
    authFilter: "all",
    authSearch: "",
    authSort: "default",
    selectedProfileIds: new Set(),
    drawerMode: "edit",
    drawerProfileId: null,
    activeAccessExpMs: null,
    activeRefreshExpMs: null,
    notifiedRefreshAlertIds: new Set(),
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

    // Single real-time token countdown source (1s) synced across topbar, overview strip & profile table
    setInterval(() => {
      updateAllTokenCountdowns();
    }, 1000);

    // Periodic refresh_token <= 12h check (every 60s)
    setInterval(() => {
      checkRefreshTokenAlerts(false);
    }, 60000);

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
  function computeExpMs(info, fetchedAt) {
    if (!info) return null;
    if (typeof info.exp === "number" && info.exp > 0) return info.exp * 1000;
    if (typeof info.remaining_seconds === "number") return fetchedAt + info.remaining_seconds * 1000;
    return null;
  }

  function formatShortDuration(sec) {
    if (sec === null || sec === undefined) return "—";
    const s = Math.floor(Number(sec));
    if (s <= 0) return "Hết hạn";
    const days = Math.floor(s / 86400);
    const hrs = Math.floor((s % 86400) / 3600);
    const mins = Math.floor((s % 3600) / 60);
    const remS = s % 60;
    if (days >= 1) return `${days}d ${hrs}h`;
    if (hrs >= 1) return `${hrs}h ${String(mins).padStart(2, "0")}m`;
    return `${mins}m ${String(remS).padStart(2, "0")}s`;
  }

  function classifyTokenLevel(sec, kind) {
    if (sec === null || sec === undefined) return "muted";
    if (sec <= 0) return "err";
    const warnThreshold = kind === "refresh" ? 86400 * 3 : 3600; // 3 days for refresh, 1 hour for access
    if (sec <= warnThreshold) return "warn";
    return "ok";
  }

  function updateAllTokenCountdowns() {
    const now = Date.now();
    // 1. Topbar + Overview Active Access Token
    const accRem = state.activeAccessExpMs !== null ? Math.max(0, Math.floor((state.activeAccessExpMs - now) / 1000)) : null;
    const refRem = state.activeRefreshExpMs !== null ? Math.max(0, Math.floor((state.activeRefreshExpMs - now) / 1000)) : null;

    const topEl = document.getElementById("headerTokenCountdown");
    if (topEl) topEl.textContent = VbeeAPI.formatCountdown(accRem);

    const ovAcc = document.getElementById("ovActiveAccessTimer");
    if (ovAcc) ovAcc.textContent = VbeeAPI.formatCountdown(accRem);

    const ovRef = document.getElementById("ovActiveRefreshTimer");
    if (ovRef) {
      if (refRem !== null) ovRef.textContent = formatShortDuration(refRem);
      else ovRef.textContent = state.authStatus?.has_refresh_token ? "Opaque" : "Chưa có";
    }

    // 2. Every live pill in the profile table
    document.querySelectorAll("[data-exp-ms]").forEach((el) => {
      const expMs = Number(el.dataset.expMs);
      if (!Number.isFinite(expMs)) return;
      const kind = el.dataset.expKind || "access";
      const rem = Math.max(0, Math.floor((expMs - now) / 1000));
      el.textContent = formatShortDuration(rem);
      el.className = `token-pill ${classifyTokenLevel(rem, kind)}`;
    });
  }

  function decodeJwtPayload(token) {
    try {
      const raw = String(token || "").replace(/^Bearer\s+/i, "").trim();
      const parts = raw.split(".");
      if (parts.length < 2) return null;
      let b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
      while (b64.length % 4) b64 += "=";
      const jsonStr = decodeURIComponent(
        atob(b64)
          .split("")
          .map((c) => "%" + ("00" + c.charCodeAt(0).toString(16)).slice(-2))
          .join("")
      );
      return JSON.parse(jsonStr);
    } catch {
      return null;
    }
  }

  function normalizeClientToken(raw) {
    let t = String(raw || "").trim();
    if (/^bearer\s+/i.test(t)) t = t.replace(/^bearer\s+/i, "").trim();
    if (/^aivoice_refresh_token=/i.test(t)) {
      t = t.split("=", 2)[1].split(";", 1)[0].trim();
    }
    return t;
  }

  function suggestNameFromToken(token) {
    const claims = decodeJwtPayload(normalizeClientToken(token));
    if (!claims) return "";
    const email = claims.email || claims.preferred_username || claims.username || "";
    if (!email) return "";
    return email.includes("@") ? email.split("@")[0] : email;
  }

  function inspectTokenClient(raw, kind) {
    const t = normalizeClientToken(raw);
    if (!t) return { present: false, label: "Chưa nhập", level: "muted" };
    const claims = decodeJwtPayload(t);
    if (!claims) {
      if (kind === "access") return { present: true, label: "JWT không hợp lệ", level: "err" };
      return { present: true, label: "Opaque (đã nhận)", level: "muted" };
    }
    if (typeof claims.exp === "number") {
      const rem = Math.floor(claims.exp - Date.now() / 1000);
      return {
        present: true,
        label: rem <= 0 ? "Hết hạn" : formatShortDuration(rem),
        level: classifyTokenLevel(rem, kind),
        email: claims.email || claims.preferred_username || claims.username || "",
      };
    }
    return { present: true, label: "Hợp lệ", level: "ok" };
  }

  function updateDrawerTokenPreview() {
    const box = document.getElementById("drawerTokenPreview");
    if (!box) return;
    const accRaw = document.getElementById("authAccessToken").value;
    const refRaw = document.getElementById("authRefreshToken").value;
    if (!accRaw.trim() && !refRaw.trim()) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    const acc = inspectTokenClient(accRaw, "access");
    const ref = inspectTokenClient(refRaw, "refresh");
    const emailNote = acc.email || ref.email || "";
    box.hidden = false;
    box.innerHTML = `
      <span>Access: <span class="token-pill ${acc.level}">${VbeeAPI.escapeHtml(acc.label)}</span></span>
      <span>Refresh: <span class="token-pill ${ref.level}">${VbeeAPI.escapeHtml(ref.label)}</span></span>
      ${emailNote ? `<span class="muted">JWT: <strong>${VbeeAPI.escapeHtml(emailNote)}</strong></span>` : ""}
    `;
  }

  function parseQuickJsonToDrawer(rawText, silent = false) {
    const text = (rawText || "").trim();
    if (!text) return false;
    try {
      const obj = JSON.parse(text);
      let src = obj;
      if (obj && Array.isArray(obj.accounts) && obj.accounts.length === 1) src = obj.accounts[0];
      else if (obj && Array.isArray(obj.profiles) && obj.profiles.length === 1) src = obj.profiles[0];
      else if (Array.isArray(obj) && obj.length === 1) src = obj[0];
      if (src && typeof src.result === "object" && src.result) src = src.result;

      const acc = normalizeClientToken(src?.access_token || src?.accessToken || "");
      const ref = normalizeClientToken(src?.refresh_token || src?.refreshToken || "");
      if (!acc && !ref) {
        if (!silent) Toast.warning("JSON không chứa trường access_token hoặc refresh_token.");
        return false;
      }
      if (acc) document.getElementById("authAccessToken").value = acc;
      if (ref) document.getElementById("authRefreshToken").value = ref;

      const nameEl = document.getElementById("authProfileName");
      const explicitName = String(src?.name || src?.label || src?.profile_name || "").trim();
      if (!nameEl.value.trim() || state.drawerMode === "create") {
        const suggested = explicitName || suggestNameFromToken(acc || ref) || (src?.email ? String(src.email).split("@")[0] : "");
        if (suggested && !nameEl.value.trim()) nameEl.value = suggested;
      }
      updateDrawerTokenPreview();
      Toast.success("Đã bóc tách token từ JSON thành công!");
      return true;
    } catch {
      if (!silent) Toast.error("Nội dung dán vào không phải JSON hợp lệ.");
      return false;
    }
  }

  function openAuthDrawer(mode, profile = null) {
    state.drawerMode = mode;
    state.drawerProfileId = profile ? profile.id : null;
    const isCreate = mode === "create";

    document.getElementById("authDrawerTitle").textContent = isCreate
      ? "+ Thêm Profile tài khoản mới"
      : `Cập nhật Profile: ${profile?.name || ""}`;
    document.getElementById("btnSaveTokens").textContent = isCreate ? "Tạo & Lưu Token" : "Lưu Token";

    document.getElementById("authQuickJson").value = "";
    document.getElementById("authProfileName").value = isCreate ? "" : (profile?.name || "");
    document.getElementById("authQuotaLimit").value = isCreate ? 3000 : (profile?.quota_limit ?? 3000);
    document.getElementById("authQuotaRemaining").value = isCreate ? 3000 : (profile?.quota_remaining ?? 3000);
    document.getElementById("authProfileEnabled").checked = isCreate ? true : (profile?.enabled !== false);
    document.getElementById("authAccessToken").value = "";
    document.getElementById("authRefreshToken").value = "";
    const defaultRefreshPayload = { clientId: "aivoice-web-application" };
    const existingPayload = !isCreate && profile?.refresh_payload && Object.keys(profile.refresh_payload).length > 0
      ? profile.refresh_payload
      : defaultRefreshPayload;
    document.getElementById("authRefreshPayload").value = JSON.stringify(existingPayload, null, 2);
    updateDrawerTokenPreview();

    document.getElementById("authDrawerBackdrop").hidden = false;
    document.getElementById(isCreate ? "authQuickJson" : "authProfileName").focus();
  }

  function closeAuthDrawer() {
    document.getElementById("authDrawerBackdrop").hidden = true;
    state.drawerProfileId = null;
  }

  let activeMenuProfileId = null;
  let menuOpenedAt = 0;

  function closeAllActionMenus() {
    const menu = document.getElementById("authFloatingMenu");
    if (menu) {
      menu.hidden = true;
      menu.innerHTML = "";
    }
    activeMenuProfileId = null;
  }

  function closeActionMenusOnScroll() {
    if (Date.now() - menuOpenedAt < 180) return;
    closeAllActionMenus();
  }

  function openAuthActionMenu(anchorBtn, profile, totalProfiles) {
    const menu = document.getElementById("authFloatingMenu");
    if (!menu) return;

    if (!menu.hidden && activeMenuProfileId === profile.id) {
      closeAllActionMenus();
      return;
    }

    activeMenuProfileId = profile.id;
    menuOpenedAt = Date.now();
    menu.innerHTML = `
      ${!profile.is_active ? `<button type="button" class="action-menu-item" data-mact="activate">✓ Chọn làm chính</button>` : ""}
      <button type="button" class="action-menu-item" data-mact="test">⚡ Test Token</button>
      <button type="button" class="action-menu-item" data-mact="refresh">🔄 Làm mới Token</button>
      <button type="button" class="action-menu-item" data-mact="edit">✎ Sửa thông tin</button>
      ${totalProfiles > 1 ? `<div class="action-menu-divider"></div><button type="button" class="action-menu-item danger" data-mact="delete">🗑 Xóa Profile</button>` : ""}
    `;

    // Show off-screen briefly to measure exact height/width
    menu.style.visibility = "hidden";
    menu.hidden = false;
    const rect = anchorBtn.getBoundingClientRect();
    const menuRect = menu.getBoundingClientRect();
    const margin = 8;

    let left = rect.right - menuRect.width;
    if (left < margin) left = margin;
    if (left + menuRect.width > window.innerWidth - margin) {
      left = Math.max(margin, window.innerWidth - menuRect.width - margin);
    }

    // Flip upward if not enough room below button
    let top = rect.bottom + 4;
    if (top + menuRect.height > window.innerHeight - margin) {
      top = Math.max(margin, rect.top - menuRect.height - 4);
    }

    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
    menu.style.visibility = "visible";

    menu.querySelectorAll("[data-mact]").forEach((item) => {
      item.addEventListener("click", async () => {
        const action = item.dataset.mact;
        closeAllActionMenus();
        if (action === "activate") {
          try {
            const r = await VbeeAPI.post(`/api/auth/profiles/${profile.id}/activate`);
            Toast.success(r.message);
            refreshAuth();
          } catch (err) {
            Toast.error(err.message);
          }
        } else if (action === "test") {
          try {
            const r = await VbeeAPI.post("/api/auth/test", { profile_id: profile.id });
            Toast.success(r.data?.message || "Kết nối thành công");
          } catch (err) {
            CustomModal.alertBox({
              type: "warning",
              title: "Kiểm tra kết nối thất bại",
              message: err.message,
              technicalDetail: err.payload || "",
            });
          } finally {
            refreshAuth();
          }
        } else if (action === "refresh") {
          try {
            const r = await VbeeAPI.post("/api/auth/refresh", { profile_id: profile.id });
            Toast.success(r.message);
          } catch (err) {
            CustomModal.alertBox({
              type: "error",
              title: "Làm mới token thất bại",
              message: err.message,
            });
          } finally {
            refreshAuth();
          }
        } else if (action === "edit") {
          openAuthDrawer("edit", profile);
        } else if (action === "delete") {
          const ans = await CustomModal.confirmDelete({
            title: "Xóa Profile tài khoản",
            targetLabel: profile.name,
            description: "Token của profile này sẽ bị xóa khỏi data/tokens.json.",
          });
          if (!ans.confirmed) return;
          try {
            await VbeeAPI.del(`/api/auth/profiles/${profile.id}`);
            state.selectedProfileIds.delete(profile.id);
            Toast.success("Đã xóa profile");
            refreshAuth();
          } catch (err) {
            Toast.error(err.message);
          }
        }
      });
    });
  }

  function initAuthView() {
    // Close floating menu & notification panel on outside click, Escape, scroll, or resize
    document.addEventListener("click", (e) => {
      if (!e.target.closest("#authFloatingMenu") && !e.target.closest("[data-pmenu]")) {
        closeAllActionMenus();
      }
      const notifPanel = document.getElementById("notifPanel");
      if (notifPanel && !notifPanel.hidden && !e.target.closest("#notifBellWrap")) {
        notifPanel.hidden = true;
      }
    });
    const bellBtn = document.getElementById("btnNotifBell");
    if (bellBtn) {
      bellBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const panel = document.getElementById("notifPanel");
        if (panel) panel.hidden = !panel.hidden;
      });
    }
    window.addEventListener("resize", closeAllActionMenus);
    const tableWrap = document.querySelector(".auth-table-wrap");
    if (tableWrap) tableWrap.addEventListener("scroll", closeActionMenusOnScroll, { passive: true });
    const contentArea = document.getElementById("contentArea");
    if (contentArea) contentArea.addEventListener("scroll", closeActionMenusOnScroll, { passive: true });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeAllActionMenus();
        if (!document.getElementById("authDrawerBackdrop").hidden) closeAuthDrawer();
        if (!document.getElementById("authImportBackdrop").hidden) closeBulkImportModal();
        const notifPanel = document.getElementById("notifPanel");
        if (notifPanel && !notifPanel.hidden) notifPanel.hidden = true;
      }
    });

    // Header bulk actions: Test All & Refresh All
    document.getElementById("btnTestAllTokens").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Đang kiểm tra...";
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/test-all", {});
        const d = res.data || {};
        if (d.failed > 0) Toast.warning(res.message);
        else Toast.success(res.message);
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
        refreshAuth();
      }
    });

    document.getElementById("btnRefreshAllTokens").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Đang làm mới...";
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/refresh-all", {});
        const d = res.data || {};
        if (d.failed > 0) Toast.warning(res.message);
        else Toast.success(res.message);
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
        refreshAuth();
      }
    });

    // Toolbar: Sync quotas & New Profile
    document.getElementById("btnResetAllQuotas").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Đang đồng bộ...";
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/sync-quotas", {});
        const d = res.data || {};
        if (d.failed > 0) Toast.warning(res.message);
        else Toast.success(res.message);
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = origText;
      }
    });

    document.getElementById("btnNewProfile").addEventListener("click", () => {
      openAuthDrawer("create");
    });

    // Search, Sort & Filter Chips
    document.getElementById("authSearchInput").addEventListener("input", (e) => {
      state.authSearch = (e.target.value || "").trim().toLowerCase();
      renderAuthTable();
    });
    document.getElementById("authSortSelect").addEventListener("change", (e) => {
      state.authSort = e.target.value || "default";
      renderAuthTable();
    });
    document.querySelectorAll("#authFilterChips .filter-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.authFilter = chip.dataset.afilter || "all";
        document.querySelectorAll("#authFilterChips .filter-chip").forEach((c) => c.classList.toggle("active", c === chip));
        renderAuthTable();
      });
    });

    // Select All & Bulk Selection Actions
    document.getElementById("authSelectAll").addEventListener("change", (e) => {
      const checked = e.target.checked;
      getFilteredProfiles().forEach((p) => {
        if (checked) state.selectedProfileIds.add(p.id);
        else state.selectedProfileIds.delete(p.id);
      });
      renderAuthTable();
    });

    document.getElementById("btnBulkClear").addEventListener("click", () => {
      state.selectedProfileIds.clear();
      renderAuthTable();
    });

    document.getElementById("btnBulkEnable").addEventListener("click", async () => {
      const ids = Array.from(state.selectedProfileIds);
      if (!ids.length) return;
      try {
        const r = await VbeeAPI.post("/api/auth/profiles/bulk-enabled", { profile_ids: ids, enabled: true });
        Toast.success(r.message);
        state.selectedProfileIds.clear();
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      }
    });

    document.getElementById("btnBulkDisable").addEventListener("click", async () => {
      const ids = Array.from(state.selectedProfileIds);
      if (!ids.length) return;
      try {
        const r = await VbeeAPI.post("/api/auth/profiles/bulk-enabled", { profile_ids: ids, enabled: false });
        Toast.success(r.message);
        state.selectedProfileIds.clear();
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      }
    });

    document.getElementById("btnBulkDelete").addEventListener("click", async () => {
      const ids = Array.from(state.selectedProfileIds);
      if (!ids.length) return;
      const ans = await CustomModal.confirmDelete({
        title: "Xóa hàng loạt Profile tài khoản",
        targetLabel: `${ids.length} tài khoản đã chọn`,
        description: "Các token của những tài khoản này sẽ bị xóa khỏi data/tokens.json (hệ thống luôn giữ lại ít nhất 1 profile).",
      });
      if (!ans.confirmed) return;
      try {
        const r = await VbeeAPI.post("/api/auth/profiles/bulk-delete", { profile_ids: ids });
        Toast.success(r.message);
        state.selectedProfileIds.clear();
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      }
    });

    // Drawer controls
    document.getElementById("btnCloseAuthDrawer").addEventListener("click", closeAuthDrawer);
    document.getElementById("btnCancelAuthDrawer").addEventListener("click", closeAuthDrawer);
    document.getElementById("authDrawerBackdrop").addEventListener("click", (e) => {
      if (e.target.id === "authDrawerBackdrop") closeAuthDrawer();
    });

    // Quick JSON paste
    const quickJsonEl = document.getElementById("authQuickJson");
    document.getElementById("btnParseQuickJson").addEventListener("click", () => {
      parseQuickJsonToDrawer(quickJsonEl.value, false);
    });
    quickJsonEl.addEventListener("paste", () => {
      setTimeout(() => parseQuickJsonToDrawer(quickJsonEl.value, true), 30);
    });

    // Clipboard Paste buttons for Access & Refresh tokens
    async function pasteToInput(inputId, autoSuggestName) {
      try {
        const txt = await navigator.clipboard.readText();
        if (!txt || !txt.trim()) return Toast.info("Clipboard đang trống.");
        document.getElementById(inputId).value = txt.trim();
        if (autoSuggestName) {
          const nameEl = document.getElementById("authProfileName");
          if (!nameEl.value.trim()) {
            const suggested = suggestNameFromToken(txt);
            if (suggested) nameEl.value = suggested;
          }
        }
        updateDrawerTokenPreview();
        Toast.success("Đã dán từ clipboard.");
      } catch {
        Toast.warning("Trình duyệt không cho đọc clipboard — hãy nhấn Ctrl+V trực tiếp vào ô.");
      }
    }
    document.getElementById("btnPasteAccess").addEventListener("click", () => pasteToInput("authAccessToken", true));
    document.getElementById("btnPasteRefresh").addEventListener("click", () => pasteToInput("authRefreshToken", true));

    // Live token preview & auto-suggest profile name when editing token fields
    document.getElementById("authAccessToken").addEventListener("input", (e) => {
      const nameEl = document.getElementById("authProfileName");
      if (!nameEl.value.trim()) {
        const suggested = suggestNameFromToken(e.target.value);
        if (suggested) nameEl.value = suggested;
      }
      updateDrawerTokenPreview();
    });
    document.getElementById("authRefreshToken").addEventListener("input", () => {
      updateDrawerTokenPreview();
    });

    initBulkImportModal();

    // Save button (Create or Update)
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

      const btn = document.getElementById("btnSaveTokens");
      btn.disabled = true;
      try {
        if (state.drawerMode === "create") {
          const finalName = name || suggestNameFromToken(access || refresh);
          if (!finalName) {
            Toast.error("Vui lòng nhập Tên Profile.");
            return;
          }
          const res = await VbeeAPI.post("/api/auth/profiles", {
            name: finalName,
            access_token: access,
            refresh_token: refresh,
            refresh_payload,
            quota_limit,
            quota_remaining,
            enabled,
          });
          Toast.success(res.message || `Đã tạo profile "${finalName}"`);
        } else {
          const body = {
            profile_id: state.drawerProfileId,
            name,
            refresh_payload,
            quota_limit,
            quota_remaining,
            enabled,
          };
          if (access) body.access_token = access;
          if (refresh) body.refresh_token = refresh;
          const res = await VbeeAPI.post("/api/auth/token", body);
          Toast.success(res.message);
        }
        closeAuthDrawer();
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    });
  }

  // --- Bulk Import Modal (Flow B) ---
  const importState = {
    rawPayload: null,
    previewItems: [],
    selectedIndices: new Set(),
    affectedIds: [],
  };

  function setImportStep(step) {
    document.getElementById("importStepInput").hidden = step !== "input";
    document.getElementById("importStepPreview").hidden = step !== "preview";
    document.getElementById("importStepResult").hidden = step !== "result";
    document.getElementById("btnImportBack").hidden = step !== "preview";
    document.getElementById("btnImportPreview").hidden = step !== "input";
    document.getElementById("btnImportCommit").hidden = step !== "preview";
    document.getElementById("btnImportCancel").textContent = step === "result" ? "Đóng" : "Hủy";
  }

  function openBulkImportModal() {
    importState.rawPayload = null;
    importState.previewItems = [];
    importState.selectedIndices.clear();
    importState.affectedIds = [];
    document.getElementById("importJsonTextarea").value = "";
    document.getElementById("importFileInput").value = "";
    document.getElementById("importFileMeta").textContent = "Hỗ trợ gói JSON xuất từ công cụ local (tối đa 2 MB, không lưu mật khẩu).";
    document.getElementById("importConflictMode").value = "update_tokens_only";
    setImportStep("input");
    document.getElementById("authImportBackdrop").hidden = false;
  }

  function closeBulkImportModal() {
    document.getElementById("authImportBackdrop").hidden = true;
    importState.rawPayload = null;
    importState.previewItems = [];
    importState.selectedIndices.clear();
    importState.affectedIds = [];
    document.getElementById("importJsonTextarea").value = "";
  }

  function updateImportCommitButton() {
    const count = importState.selectedIndices.size;
    const btn = document.getElementById("btnImportCommit");
    btn.textContent = `Xác nhận lưu (${count} tài khoản)`;
    btn.disabled = count === 0;
    const selectable = importState.previewItems.filter((x) => x.selectable);
    const selAll = document.getElementById("importSelectAll");
    selAll.checked = selectable.length > 0 && selectable.every((x) => importState.selectedIndices.has(x.index));
    selAll.indeterminate = count > 0 && !selAll.checked;
  }

  function renderImportPreviewTable(counts, items) {
    const countsEl = document.getElementById("importPreviewCounts");
    countsEl.innerHTML = `
      <span class="badge badge-completed">Thêm mới: ${counts.create || 0}</span>
      <span class="badge badge-pending">Cập nhật: ${counts.update || 0}</span>
      <span class="badge badge-paused">Cảnh báo: ${counts.warning || 0}</span>
      <span class="badge badge-failed">Lỗi định dạng: ${counts.error || 0}</span>
      <span class="muted small">Tổng: <strong>${counts.total || 0}</strong> mục</span>
    `;

    const tbody = document.getElementById("importPreviewTbody");
    tbody.innerHTML = items
      .map((item) => {
        const checked = importState.selectedIndices.has(item.index) ? "checked" : "";
        const disabled = item.selectable ? "" : "disabled";
        let catBadge = "";
        if (item.category === "create") catBadge = `<span class="badge badge-completed">Thêm mới</span>`;
        else if (item.category === "update") catBadge = `<span class="badge badge-pending">Cập nhật</span>`;
        else if (item.category === "warning") {
          const sub = item.action === "update" ? "Cập nhật" : "Thêm mới";
          catBadge = `<span class="badge badge-paused">Cảnh báo</span><div class="muted small" style="margin-top:2px">(${sub})</div>`;
        } else {
          catBadge = `<span class="badge badge-failed">Lỗi định dạng</span>`;
        }

        const accInfo = item.access_info || {};
        const refInfo = item.refresh_info || {};
        let accPill = `<span class="token-pill muted">Trống</span>`;
        if (accInfo.present) {
          if (!accInfo.is_jwt) accPill = `<span class="token-pill err">JWT lỗi</span>`;
          else if (accInfo.expired) accPill = `<span class="token-pill err">Hết hạn</span>`;
          else accPill = `<span class="token-pill ${classifyTokenLevel(accInfo.remaining_seconds, "access")}">${formatShortDuration(accInfo.remaining_seconds)}</span>`;
        }

        let refPill = `<span class="token-pill warn">Thiếu RT</span>`;
        if (refInfo.present) {
          if (refInfo.is_jwt) {
            refPill = refInfo.expired
              ? `<span class="token-pill err">Hết hạn</span>`
              : `<span class="token-pill ${classifyTokenLevel(refInfo.remaining_seconds, "refresh")}">${formatShortDuration(refInfo.remaining_seconds)}</span>`;
          } else {
            refPill = `<span class="token-pill muted">Opaque</span>`;
          }
        }

        const notes = [];
        if (item.error) notes.push(`<div class="import-warn-item err">✕ ${VbeeAPI.escapeHtml(item.error)}</div>`);
        (item.warnings || []).forEach((w) => {
          const isSevere = /hết hạn|không đúng định dạng|Lệch email/i.test(w);
          notes.push(`<div class="import-warn-item ${isSevere ? "err" : ""}">⚠ ${VbeeAPI.escapeHtml(w)}</div>`);
        });
        if (item.matched_profile_name) {
          notes.push(`<div class="muted small">Khớp profile: <strong>${VbeeAPI.escapeHtml(item.matched_profile_name)}</strong></div>`);
        }

        const showSubEmail = item.email && item.email.toLowerCase() !== (item.name || "").toLowerCase();
        return `
          <tr>
            <td><input type="checkbox" class="import-row-cb" data-iidx="${item.index}" ${checked} ${disabled} /></td>
            <td>
              <div><strong>${VbeeAPI.escapeHtml(item.name || "—")}</strong></div>
              ${showSubEmail ? `<div class="muted small">${VbeeAPI.escapeHtml(item.email)}</div>` : ""}
              ${item.access_token_masked ? `<div class="muted small font-mono">${VbeeAPI.escapeHtml(item.access_token_masked)}</div>` : ""}
            </td>
            <td>${catBadge}</td>
            <td>${accPill}</td>
            <td>${refPill}</td>
            <td><div class="import-warn-list">${notes.join("") || '<span class="muted small">Hợp lệ</span>'}</div></td>
          </tr>
        `;
      })
      .join("");

    tbody.querySelectorAll(".import-row-cb").forEach((cb) => {
      cb.addEventListener("change", () => {
        const idx = Number(cb.dataset.iidx);
        if (cb.checked) importState.selectedIndices.add(idx);
        else importState.selectedIndices.delete(idx);
        updateImportCommitButton();
      });
    });

    updateImportCommitButton();
  }

  function initBulkImportModal() {
    document.getElementById("btnBulkImport").addEventListener("click", openBulkImportModal);
    document.getElementById("btnCloseImportModal").addEventListener("click", closeBulkImportModal);
    document.getElementById("btnImportCancel").addEventListener("click", closeBulkImportModal);
    document.getElementById("authImportBackdrop").addEventListener("click", (e) => {
      if (e.target.id === "authImportBackdrop") closeBulkImportModal();
    });
    document.getElementById("btnImportBack").addEventListener("click", () => setImportStep("input"));

    const fileInput = document.getElementById("importFileInput");
    const dropzone = document.getElementById("importFileDrop");
    const textarea = document.getElementById("importJsonTextarea");

    function handleJsonFile(file) {
      if (!file) return;
      if (file.size > 2 * 1024 * 1024) {
        Toast.error("File vượt quá giới hạn tối đa 2 MB.");
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        textarea.value = String(reader.result || "");
        document.getElementById("importFileMeta").textContent = `Đã nạp file: ${file.name} (${VbeeAPI.formatBytes(file.size)})`;
        Toast.success(`Đã đọc file ${file.name}. Bấm "Kiểm tra & Xem trước" để đối chiếu.`);
      };
      reader.onerror = () => Toast.error("Không thể đọc file đã chọn.");
      reader.readAsText(file, "utf-8");
    }

    document.getElementById("btnChooseImportFile").addEventListener("click", (e) => {
      e.stopPropagation();
      fileInput.click();
    });
    dropzone.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => handleJsonFile(fileInput.files?.[0]));
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      handleJsonFile(e.dataTransfer?.files?.[0]);
    });

    document.getElementById("btnPasteImportJson").addEventListener("click", async () => {
      try {
        const txt = await navigator.clipboard.readText();
        if (!txt || !txt.trim()) return Toast.info("Clipboard đang trống.");
        textarea.value = txt.trim();
        Toast.success("Đã dán JSON từ clipboard.");
      } catch {
        Toast.warning("Trình duyệt không cho đọc clipboard — hãy nhấn Ctrl+V trực tiếp vào ô.");
      }
    });

    document.getElementById("importSelectAll").addEventListener("change", (e) => {
      const checked = e.target.checked;
      importState.previewItems.forEach((item) => {
        if (!item.selectable) return;
        if (checked) importState.selectedIndices.add(item.index);
        else importState.selectedIndices.delete(item.index);
      });
      document.querySelectorAll(".import-row-cb").forEach((cb) => {
        if (!cb.disabled) cb.checked = checked;
      });
      updateImportCommitButton();
    });

    document.getElementById("btnImportPreview").addEventListener("click", async (e) => {
      const rawText = textarea.value.trim();
      if (!rawText) return Toast.warning("Vui lòng chọn file .json hoặc dán nội dung JSON trước.");
      if (new Blob([rawText]).size > 2 * 1024 * 1024) {
        return Toast.error("Nội dung JSON vượt quá giới hạn tối đa 2 MB.");
      }
      let parsed;
      try {
        parsed = JSON.parse(rawText);
      } catch {
        return Toast.error("Nội dung không phải JSON hợp lệ. Vui lòng kiểm tra lại.");
      }

      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/import/preview", { payload: parsed });
        const data = res.data || {};
        importState.rawPayload = parsed;
        importState.previewItems = data.items || [];
        importState.selectedIndices = new Set(
          importState.previewItems.filter((x) => x.selectable && x.default_selected).map((x) => x.index)
        );
        renderImportPreviewTable(data.counts || {}, importState.previewItems);
        setImportStep("preview");
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("btnImportCommit").addEventListener("click", async (e) => {
      const selected = Array.from(importState.selectedIndices).sort((a, b) => a - b);
      if (!selected.length || !importState.rawPayload) return;

      const conflictMode = document.getElementById("importConflictMode").value || "update_tokens_only";
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/import/commit", {
          payload: importState.rawPayload,
          conflict_mode: conflictMode,
          selected_indices: selected,
        });
        const s = res.summary || {};
        importState.affectedIds = res.affected_profile_ids || [];
        importState.rawPayload = null;

        document.getElementById("importResultSummary").innerHTML = `
          <div><strong>Lưu dữ liệu hoàn tất (ghi atomic thành công)!</strong></div>
          <div class="import-summary-bar">
            <span class="badge badge-completed">Thêm mới: ${s.created || 0}</span>
            <span class="badge badge-pending">Cập nhật: ${s.updated || 0}</span>
            <span class="badge badge-paused">Bỏ qua: ${s.skipped || 0}</span>
            <span class="badge badge-failed">Lỗi: ${s.errors || 0}</span>
          </div>
          <div class="muted small">Bạn có thể chạy kiểm tra kết nối hoặc đồng bộ hạn mức ngay cho ${importState.affectedIds.length} tài khoản vừa nạp.</div>
        `;
        document.getElementById("btnImportPostTest").disabled = importState.affectedIds.length === 0;
        document.getElementById("btnImportPostSync").disabled = importState.affectedIds.length === 0;
        setImportStep("result");
        Toast.success(res.message);
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("btnImportPostTest").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Đang kiểm tra...";
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/test-all", { profile_ids: importState.affectedIds });
        Toast.success(res.message);
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
      }
    });

    document.getElementById("btnImportPostSync").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const orig = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Đang đồng bộ...";
      try {
        const res = await VbeeAPI.post("/api/auth/profiles/sync-quotas", { profile_ids: importState.affectedIds });
        Toast.success(res.message);
        refreshAuth();
      } catch (err) {
        Toast.error(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = orig;
      }
    });
  }

  function isProfileExpiring(p) {
    const now = Date.now();
    const accExp = computeExpMs(p.access_info, state.authFetchedAt);
    const refExp = computeExpMs(p.refresh_info, state.authFetchedAt);
    const accRem = accExp !== null ? (accExp - now) / 1000 : null;
    const refRem = refExp !== null ? (refExp - now) / 1000 : null;
    return (
      p.connection_state === "expiring_soon" ||
      p.connection_state === "needs_refresh" ||
      (accRem !== null && accRem > 0 && accRem <= 3600) ||
      (refRem !== null && refRem > 0 && refRem <= 86400 * 3)
    );
  }

  function isProfileError(p) {
    return ["error", "expired", "unconfigured"].includes(p.connection_state) || p.last_test_ok === false;
  }

  function matchAuthFilter(p, filter) {
    if (filter === "has_quota") return !p.quota_exhausted && Number(p.quota_remaining || 0) > 0;
    if (filter === "no_quota") return p.quota_exhausted || Number(p.quota_remaining || 0) <= 0;
    if (filter === "expiring") return isProfileExpiring(p);
    if (filter === "error") return isProfileError(p);
    if (filter === "disabled") return p.enabled === false;
    return true;
  }

  function getFilteredProfiles() {
    const q = state.authSearch;
    let rows = (state.authProfiles || []).filter((p) => {
      if (!matchAuthFilter(p, state.authFilter)) return false;
      if (q) {
        const hay = `${p.name || ""} ${p.email || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const sort = state.authSort;
    if (sort === "quota_desc") {
      rows = [...rows].sort((a, b) => Number(b.quota_remaining || 0) - Number(a.quota_remaining || 0));
    } else if (sort === "quota_asc") {
      rows = [...rows].sort((a, b) => Number(a.quota_remaining || 0) - Number(b.quota_remaining || 0));
    } else if (sort === "access_asc") {
      rows = [...rows].sort((a, b) => {
        const ea = computeExpMs(a.access_info, state.authFetchedAt) ?? Infinity;
        const eb = computeExpMs(b.access_info, state.authFetchedAt) ?? Infinity;
        return ea - eb;
      });
    } else if (sort === "refresh_asc") {
      rows = [...rows].sort((a, b) => {
        const ea = computeExpMs(a.refresh_info, state.authFetchedAt) ?? Infinity;
        const eb = computeExpMs(b.refresh_info, state.authFetchedAt) ?? Infinity;
        return ea - eb;
      });
    }
    return rows;
  }

  function updateFilterCounts() {
    const all = state.authProfiles || [];
    const filters = ["all", "has_quota", "no_quota", "expiring", "error", "disabled"];
    filters.forEach((f) => {
      const el = document.querySelector(`[data-acount="${f}"]`);
      if (el) el.textContent = all.filter((p) => matchAuthFilter(p, f)).length;
    });
  }

  function renderAuthTable() {
    updateFilterCounts();
    const tbody = document.getElementById("authProfileTbody");
    if (!tbody) return;

    const validIds = new Set((state.authProfiles || []).map((p) => p.id));
    for (const id of Array.from(state.selectedProfileIds)) {
      if (!validIds.has(id)) state.selectedProfileIds.delete(id);
    }

    const rows = getFilteredProfiles();
    const totalProfiles = (state.authProfiles || []).length;

    // Update Bulk bar & select-all checkbox
    const selCount = state.selectedProfileIds.size;
    const bulkBar = document.getElementById("authBulkBar");
    bulkBar.hidden = selCount === 0;
    document.getElementById("authSelectedCount").textContent = selCount;
    const selectAllEl = document.getElementById("authSelectAll");
    selectAllEl.checked = rows.length > 0 && rows.every((p) => state.selectedProfileIds.has(p.id));
    selectAllEl.indeterminate = selCount > 0 && !selectAllEl.checked;

    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-state">Không có tài khoản nào khớp bộ lọc hiện tại.</td></tr>`;
      return;
    }

    const now = Date.now();
    tbody.innerHTML = rows
      .map((p) => {
        const checked = state.selectedProfileIds.has(p.id) ? "checked" : "";
        const email = (p.email || p.access_info?.claims?.email || "").trim();
        const showEmailSub = email && email.toLowerCase() !== (p.name || "").trim().toLowerCase();

        const rem = Number(p.quota_remaining || 0);
        const lim = Math.max(1, Number(p.quota_limit || 3000));
        const pct = Math.min(100, Math.round((rem / lim) * 100));
        const fillCls = rem <= 0 ? "empty" : pct <= 15 ? "low" : "";

        const accExpMs = computeExpMs(p.access_info, state.authFetchedAt);
        const refExpMs = computeExpMs(p.refresh_info, state.authFetchedAt);

        let accHtml = `<span class="token-pill muted">Chưa có</span>`;
        if (accExpMs !== null) {
          const accRem = Math.max(0, Math.floor((accExpMs - now) / 1000));
          accHtml = `<span class="token-pill ${classifyTokenLevel(accRem, "access")}" data-exp-ms="${accExpMs}" data-exp-kind="access">${formatShortDuration(accRem)}</span>`;
        } else if (p.has_access_token) {
          accHtml = `<span class="token-pill muted">Không rõ</span>`;
        }

        let refHtml = `<span class="token-pill muted">Chưa có</span>`;
        if (refExpMs !== null) {
          const refRem = Math.max(0, Math.floor((refExpMs - now) / 1000));
          refHtml = `<span class="token-pill ${classifyTokenLevel(refRem, "refresh")}" data-exp-ms="${refExpMs}" data-exp-kind="refresh">${formatShortDuration(refRem)}</span>`;
        } else if (p.has_refresh_token) {
          refHtml = `<span class="token-pill muted">Opaque</span>`;
        }

        const errBadge = isProfileError(p) ? `<span class="badge badge-failed" title="${VbeeAPI.escapeHtml(p.connection_label || "")}">Lỗi</span>` : "";

        return `
          <tr class="${p.is_active ? "active-row" : ""} ${p.enabled === false ? "disabled-row" : ""}">
            <td><input type="checkbox" class="auth-row-cb" data-pid="${p.id}" ${checked} aria-label="Chọn ${VbeeAPI.escapeHtml(p.name)}" /></td>
            <td>
              <div class="auth-prof-cell">
                <div class="auth-prof-title">
                  <strong>${VbeeAPI.escapeHtml(p.name)}</strong>
                  ${p.is_active ? `<span class="badge badge-completed">Đang chọn</span>` : ""}
                  ${errBadge}
                </div>
                ${showEmailSub ? `<div class="auth-prof-sub">${VbeeAPI.escapeHtml(email)}</div>` : ""}
              </div>
            </td>
            <td>
              <div class="auth-quota-cell">
                <div><strong>${rem.toLocaleString()}</strong> <span class="muted">/ ${Number(p.quota_limit || 3000).toLocaleString()}</span></div>
                <div class="auth-quota-bar"><div class="auth-quota-fill ${fillCls}" style="width:${pct}%"></div></div>
              </div>
            </td>
            <td>${accHtml}</td>
            <td>${refHtml}</td>
            <td style="text-align:center">
              <label class="switch" title="${p.enabled !== false ? "Đang bật trong nhóm Best-Fit" : "Đang tắt khỏi nhóm Best-Fit"}">
                <input type="checkbox" class="auth-toggle-enabled" data-pid="${p.id}" ${p.enabled !== false ? "checked" : ""} />
                <span class="switch-slider"></span>
              </label>
            </td>
            <td style="text-align:right">
              <div class="auth-row-actions">
                <button class="btn btn-secondary btn-xs" data-psync="${p.id}" title="Đồng bộ hạn mức từ Vbee API (/api/v1/me)">↻</button>
                <button class="btn btn-secondary btn-xs" data-pmenu="${p.id}" title="Thao tác khác">⋯</button>
              </div>
            </td>
          </tr>
        `;
      })
      .join("");

    // Bind row events
    tbody.querySelectorAll(".auth-row-cb").forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) state.selectedProfileIds.add(cb.dataset.pid);
        else state.selectedProfileIds.delete(cb.dataset.pid);
        renderAuthTable();
      });
    });

    tbody.querySelectorAll(".auth-toggle-enabled").forEach((sw) => {
      sw.addEventListener("change", async () => {
        const pid = sw.dataset.pid;
        const enabled = sw.checked;
        sw.disabled = true;
        try {
          await VbeeAPI.put(`/api/auth/profiles/${pid}/quota`, { enabled });
          Toast.success(enabled ? "Đã bật Best-Fit cho tài khoản" : "Đã tắt Best-Fit cho tài khoản");
          refreshAuth();
        } catch (err) {
          sw.checked = !enabled;
          Toast.error(err.message);
        } finally {
          sw.disabled = false;
        }
      });
    });

    tbody.querySelectorAll("[data-psync]").forEach((b) => {
      b.addEventListener("click", async () => {
        const orig = b.textContent;
        b.disabled = true;
        b.textContent = "…";
        try {
          const r = await VbeeAPI.post(`/api/auth/profiles/${b.dataset.psync}/sync-quota`, {});
          Toast.success(r.message);
          refreshAuth();
        } catch (err) {
          Toast.error(err.message);
        } finally {
          b.disabled = false;
          b.textContent = orig;
        }
      });
    });

    tbody.querySelectorAll("[data-pmenu]").forEach((b) => {
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        const prof = (state.authProfiles || []).find((x) => x.id === b.dataset.pmenu);
        if (prof) openAuthActionMenu(b, prof, totalProfiles);
      });
    });
  }

  async function refreshAuth() {
    try {
      const [stRes, profRes] = await Promise.all([VbeeAPI.get("/api/auth/status"), VbeeAPI.get("/api/auth/profiles")]);
      const fetchedAt = Date.now();
      const st = stRes.data;
      state.authStatus = st;
      state.authProfiles = profRes.data || [];
      state.authQuotaSummary = profRes.quota_summary || {};
      state.authFetchedAt = fetchedAt;
      state.activeAccessExpMs = computeExpMs(st.access_info, fetchedAt);
      state.activeRefreshExpMs = computeExpMs(st.refresh_info, fetchedAt);

      // Update Header
      const dot = document.getElementById("headerConnDot");
      dot.className = "status-dot";
      if (st.connection_state === "connected") dot.classList.add("connected");
      else if (["expiring_soon", "needs_refresh"].includes(st.connection_state)) dot.classList.add("warning");
      else dot.classList.add("danger");
      document.getElementById("headerConnText").textContent = `${st.profile_name}: ${st.connection_label}`;

      // Update Compact Overview Strip
      const qSum = state.authQuotaSummary;
      const ovTotal = document.getElementById("ovTotalQuota");
      if (ovTotal) ovTotal.textContent = `${Number(qSum.total_remaining || 0).toLocaleString()} / ${Number(qSum.total_limit || 0).toLocaleString()}`;
      const ovElig = document.getElementById("ovEligible");
      if (ovElig) ovElig.textContent = `${qSum.eligible_profiles || 0} / ${qSum.total_profiles || 0}`;
      const ovMax = document.getElementById("ovMaxSingle");
      if (ovMax) ovMax.textContent = `${Number(qSum.max_single_remaining || 0).toLocaleString()} ký tự`;

      const ovName = document.getElementById("ovActiveName");
      if (ovName) ovName.textContent = st.profile_name || "—";
      const ovState = document.getElementById("ovActiveState");
      if (ovState) {
        ovState.textContent = st.connection_label || "—";
        ovState.className = `badge ${st.connection_state === "connected" ? "badge-completed" : (["expiring_soon", "needs_refresh"].includes(st.connection_state) ? "badge-paused" : "badge-failed")}`;
      }

      renderAuthTable();
      updateAllTokenCountdowns();
      checkRefreshTokenAlerts(true);
    } catch {
      // ignore
    }
  }

  const REFRESH_URGENT_SECONDS = 12 * 3600; // 12 hours

  function checkRefreshTokenAlerts(showFloatingToast = true) {
    const now = Date.now();
    const urgent = [];
    for (const p of state.authProfiles || []) {
      const refExpMs = computeExpMs(p.refresh_info, state.authFetchedAt);
      if (refExpMs === null) continue;
      const remSec = Math.floor((refExpMs - now) / 1000);
      if (remSec <= REFRESH_URGENT_SECONDS) {
        urgent.push({ profile: p, refExpMs, remSec, expired: remSec <= 0 });
      }
    }

    const bellBtn = document.getElementById("btnNotifBell");
    const badge = document.getElementById("notifBellBadge");
    const critCount = document.getElementById("notifCriticalCount");
    const listEl = document.getElementById("notifList");
    if (!bellBtn || !badge || !listEl) return;

    bellBtn.classList.toggle("has-critical", urgent.length > 0);
    badge.hidden = urgent.length === 0;
    badge.textContent = String(urgent.length);
    if (critCount) {
      critCount.hidden = urgent.length === 0;
      critCount.textContent = `${urgent.length} khẩn cấp`;
    }

    if (!urgent.length) {
      listEl.innerHTML = `<div class="notif-empty">Không có cảnh báo nào — tất cả Refresh Token đều còn trên 12 giờ.</div>`;
      return;
    }

    // Sort most urgent first
    urgent.sort((a, b) => a.remSec - b.remSec);

    listEl.innerHTML = urgent
      .map(({ profile: p, refExpMs, remSec, expired }) => {
        const tag = expired ? "ĐÃ HẾT HẠN" : "CÒN DƯỚI 12 GIỜ";
        const email = p.email || p.access_info?.claims?.email || "";
        const subEmail = email && email.toLowerCase() !== (p.name || "").toLowerCase() ? ` (${email})` : "";
        return `
          <div class="notif-item critical">
            <div class="notif-item-top">
              <span class="notif-item-tag">⚠ ${tag}</span>
              <span class="token-pill err" data-exp-ms="${refExpMs}" data-exp-kind="refresh">${formatShortDuration(remSec)}</span>
            </div>
            <div class="notif-item-title">Refresh Token: ${VbeeAPI.escapeHtml(p.name)}${VbeeAPI.escapeHtml(subEmail)}</div>
            <div class="notif-item-desc">${
              expired
                ? "Refresh Token đã hết hạn — hệ thống không thể tự gia hạn Access Token nữa. Hãy lấy token mới ngay!"
                : "Refresh Token sắp hết hạn (dưới 12 tiếng). Hãy lấy cặp token mới để tránh gián đoạn tự động gia hạn!"
            }</div>
            <div class="notif-item-foot">
              <span class="muted small">Ưu tiên cao</span>
              <button type="button" class="btn btn-danger-outline btn-xs" data-notif-fix="${p.id}">Cập nhật ngay</button>
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll("[data-notif-fix]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.getElementById("notifPanel").hidden = true;
        switchView("auth");
        const prof = (state.authProfiles || []).find((x) => x.id === btn.dataset.notifFix);
        if (prof) openAuthDrawer("edit", prof);
      });
    });

    // Floating prominent red toast for newly detected urgent profiles (deduplicated per session)
    if (showFloatingToast) {
      urgent.forEach(({ profile: p, remSec, expired }) => {
        const key = `${p.id}:${expired ? "exp" : "soon"}`;
        if (state.notifiedRefreshAlertIds.has(key)) return;
        state.notifiedRefreshAlertIds.add(key);
        const msg = expired
          ? `Refresh Token của "${p.name}" ĐÃ HẾT HẠN! Vào Quản lý Token cập nhật ngay.`
          : `Refresh Token của "${p.name}" chỉ còn ${formatShortDuration(remSec)} (dưới 12 giờ)! Hãy lấy token mới ngay.`;
        Toast.show(msg, {
          type: "error",
          title: "⚠ KHẨN CẤP: Refresh Token sắp hết hạn",
          duration: 9500,
        });
      });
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
