window.ConsoleDock = (() => {
  const dock = () => document.getElementById("consoleDock");
  let activeTab = "app";
  let paused = false;
  let autoScroll = true;
  let eventSource = null;

  const store = {
    app: [],
    http: [],
    queue: [],
    auth: [],
  };
  let selectedHttpId = null;
  const cmdHistory = [];
  let cmdHistIdx = -1;

  function init() {
    bindUI();
    loadSnapshot().then(connectSSE);
  }

  function bindUI() {
    document.getElementById("btnToggleConsole").addEventListener("click", () => toggleCollapse());
    document.getElementById("btnConsoleCollapse").addEventListener("click", () => toggleCollapse());
    document.getElementById("btnConsoleMaximize").addEventListener("click", () => {
      const d = dock();
      d.classList.remove("collapsed");
      d.classList.toggle("maximized");
    });

    document.getElementById("btnConsolePause").addEventListener("click", (e) => {
      paused = !paused;
      e.currentTarget.textContent = paused ? "▶" : "⏸";
      Toast.info(paused ? "Đã tạm dừng luồng log trực tiếp" : "Đã tiếp tục luồng log trực tiếp");
    });

    document.getElementById("btnConsoleClear").addEventListener("click", () => {
      if (activeTab === "diag") {
        document.getElementById("cDiagOutput").innerHTML = "";
      } else if (store[activeTab]) {
        store[activeTab] = [];
        renderTab(activeTab);
      }
    });

    document.getElementById("btnConsoleCopy").addEventListener("click", async () => {
      let text = "";
      if (activeTab === "app") {
        text = store.app.map((e) => `[${e.timestamp}] [${e.level}] [${e.tag || e.module}] ${e.message}`).join("\n");
      } else if (activeTab === "http") {
        text = JSON.stringify(store.http, null, 2);
      } else if (activeTab === "queue") {
        text = store.queue.map((e) => `[${e.timestamp}] [${e.action}] ${e.message}`).join("\n");
      } else if (activeTab === "auth") {
        text = store.auth.map((e) => `[${e.timestamp}] [${e.level}] ${e.message}`).join("\n");
      } else {
        text = document.getElementById("cDiagOutput").innerText;
      }
      try {
        await navigator.clipboard.writeText(text);
        Toast.success("Đã sao chép nội dung Console vào clipboard");
      } catch {
        Toast.warning("Không thể truy cập clipboard trên trình duyệt này");
      }
    });

    document.querySelectorAll(".console-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTab = btn.dataset.ctab;
        document.querySelectorAll(".console-tab").forEach((b) => b.classList.toggle("active", b === btn));
        document.querySelectorAll(".console-pane").forEach((p) => p.classList.toggle("active", p.id === `cpane-${activeTab}`));
        const d = dock();
        if (d.classList.contains("collapsed")) d.classList.remove("collapsed");
        renderTab(activeTab);
      });
    });

    // Filters on App Console
    ["cAppLevel", "cAppModule", "cAppKeyword"].forEach((id) => {
      document.getElementById(id).addEventListener("input", () => renderApp());
      document.getElementById(id).addEventListener("change", () => renderApp());
    });

    // Auto-pause scroll when user scrolls up
    const appStream = document.getElementById("cAppStream");
    appStream.addEventListener("scroll", () => {
      const atBottom = appStream.scrollHeight - appStream.scrollTop - appStream.clientHeight < 28;
      autoScroll = atBottom;
      document.getElementById("cScrollHint").textContent = autoScroll ? "Tự cuộn: Bật" : "Tự cuộn: Tạm dừng (kéo xuống đáy để bật)";
    });

    // Resizer drag
    const resizer = document.getElementById("consoleResizer");
    let dragging = false;
    resizer.addEventListener("mousedown", (e) => {
      dragging = true;
      document.body.style.userSelect = "none";
      e.preventDefault();
    });
    window.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      const d = dock();
      d.classList.remove("collapsed", "maximized");
      const newHeight = Math.max(140, Math.min(window.innerHeight - 120, window.innerHeight - e.clientY));
      d.style.height = `${newHeight}px`;
    });
    window.addEventListener("mouseup", () => {
      if (dragging) {
        dragging = false;
        document.body.style.userSelect = "";
      }
    });

    // Quick Diagnostics CLI
    document.querySelectorAll(".chip-btn[data-diag]").forEach((btn) => {
      btn.addEventListener("click", () => runDiagCommand(btn.dataset.diag));
    });
    const diagForm = document.getElementById("cDiagForm");
    const diagInput = document.getElementById("cDiagInput");
    diagForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const cmd = diagInput.value.trim();
      if (!cmd) return;
      cmdHistory.unshift(cmd);
      cmdHistIdx = -1;
      diagInput.value = "";
      runDiagCommand(cmd);
    });
    diagInput.addEventListener("keydown", (e) => {
      if (e.key === "ArrowUp" && cmdHistory.length) {
        e.preventDefault();
        cmdHistIdx = Math.min(cmdHistory.length - 1, cmdHistIdx + 1);
        diagInput.value = cmdHistory[cmdHistIdx];
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        cmdHistIdx = Math.max(-1, cmdHistIdx - 1);
        diagInput.value = cmdHistIdx >= 0 ? cmdHistory[cmdHistIdx] : "";
      }
    });
  }

  function toggleCollapse(forceOpen) {
    const d = dock();
    if (forceOpen === true) d.classList.remove("collapsed");
    else d.classList.toggle("collapsed");
    if (!d.classList.contains("collapsed")) {
      document.getElementById("consoleErrDot").hidden = true;
      renderTab(activeTab);
    }
  }

  async function loadSnapshot() {
    try {
      const res = await VbeeAPI.get("/api/console/snapshot");
      const ch = res.data.channels || {};
      store.app = ch.app || [];
      store.http = ch.http || [];
      store.queue = ch.queue || [];
      store.auth = ch.auth || [];
      renderMonitorSummary(res.data.monitor);
      renderTab(activeTab);
    } catch {
      // ignore initial snapshot error
    }
  }

  function connectSSE() {
    if (eventSource) eventSource.close();
    eventSource = new EventSource("/api/console/stream");
    ["app", "http", "queue", "auth"].forEach((channel) => {
      eventSource.addEventListener(channel, (evt) => {
        if (paused) return;
        try {
          const data = JSON.parse(evt.data);
          pushEvent(channel, data);
        } catch {
          // ignore malformed event
        }
      });
    });
  }

  function pushEvent(channel, data) {
    const arr = store[channel];
    if (!arr) return;
    arr.push(data);
    if (arr.length > 500) arr.shift();

    if (channel === "app" && data.level === "ERROR" && dock().classList.contains("collapsed")) {
      document.getElementById("consoleErrDot").hidden = false;
    }
    if (channel === "queue" && data.stats) {
      renderMonitorSummary(data.stats);
    }
    if (!dock().classList.contains("collapsed") && activeTab === channel) {
      renderTab(channel);
    }
  }

  function renderTab(tab) {
    if (tab === "app") renderApp();
    else if (tab === "http") renderHttp();
    else if (tab === "queue") renderQueue();
    else if (tab === "auth") renderAuth();
  }

  function renderApp() {
    const el = document.getElementById("cAppStream");
    const lvl = document.getElementById("cAppLevel").value;
    const mod = document.getElementById("cAppModule").value.trim().toLowerCase();
    const kw = document.getElementById("cAppKeyword").value.trim().toLowerCase();

    const filtered = store.app.filter((e) => {
      if (lvl && e.level !== lvl) return false;
      if (mod && !(e.tag || e.module || "").toLowerCase().includes(mod)) return false;
      if (kw && !(`${e.message} ${e.tag || ""}`).toLowerCase().includes(kw)) return false;
      return true;
    });

    el.innerHTML = filtered
      .map(
        (e) =>
          `<div class="c-line c-lvl-${VbeeAPI.escapeHtml(e.level)}">[${VbeeAPI.escapeHtml(e.timestamp)}] [${VbeeAPI.escapeHtml(e.level)}] [${VbeeAPI.escapeHtml(e.tag || e.module)}] ${VbeeAPI.escapeHtml(e.message)}</div>`
      )
      .join("");
    if (autoScroll) el.scrollTop = el.scrollHeight;
  }

  function renderHttp() {
    const listEl = document.getElementById("cHttpList");
    const items = [...store.http].reverse();
    listEl.innerHTML = items
      .map((e) => {
        const sc = e.status_code || "ERR";
        const cls = e.status_code && e.status_code < 400 ? "badge-completed" : "badge-failed";
        const shortUrl = String(e.endpoint || "").replace(/^https?:\/\/[^/]+/, "");
        return `
          <div class="http-row ${selectedHttpId === e.id ? "active" : ""}" data-hid="${e.id}">
            <span class="badge ${cls}">${VbeeAPI.escapeHtml(sc)}</span>
            <strong>${VbeeAPI.escapeHtml(e.method)}</strong>
            <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${VbeeAPI.escapeHtml(shortUrl)}</span>
            <span class="muted">${VbeeAPI.escapeHtml(e.duration_ms)}ms</span>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll(".http-row").forEach((row) => {
      row.addEventListener("click", () => {
        selectedHttpId = Number(row.dataset.hid);
        renderHttp();
      });
    });

    const selected = store.http.find((x) => x.id === selectedHttpId) || items[0];
    const detailEl = document.getElementById("cHttpDetail");
    if (!selected) {
      detailEl.innerHTML = `<div class="muted small">Chưa có lời gọi API nào được ghi nhận.</div>`;
      return;
    }
    detailEl.innerHTML = `
      <div><strong>${VbeeAPI.escapeHtml(selected.method)}</strong> ${VbeeAPI.escapeHtml(selected.endpoint)}</div>
      <div class="muted small" style="margin-bottom:8px">Thời điểm: ${VbeeAPI.escapeHtml(selected.timestamp)} • HTTP ${VbeeAPI.escapeHtml(selected.status_code ?? "ERR")} • ${VbeeAPI.escapeHtml(selected.duration_ms)} ms</div>
      ${selected.error ? `<div class="queue-item-err">${VbeeAPI.escapeHtml(selected.error)}</div>` : ""}
      <div><strong>Request Payload:</strong></div>
      <pre>${VbeeAPI.escapeHtml(JSON.stringify(selected.request_payload ?? {}, null, 2))}</pre>
      <div><strong>Response (đã che thông tin nhạy cảm):</strong></div>
      <pre>${VbeeAPI.escapeHtml(JSON.stringify(selected.response_body ?? {}, null, 2))}</pre>
    `;
  }

  function renderMonitorSummary(mon) {
    if (!mon) return;
    const c = mon.counters || {};
    document.getElementById("cQueueSummary").innerHTML = `
      <span>Worker: <strong>${VbeeAPI.escapeHtml(mon.worker_state)}</strong></span>
      <span>Active Job: <strong>${VbeeAPI.escapeHtml(mon.active_job_id || "Không")}</strong></span>
      <span>Poll hiện tại: <strong>${VbeeAPI.escapeHtml(mon.active_poll_count || 0)}</strong></span>
      <span>Tổng Poll: <strong>${VbeeAPI.escapeHtml(c.polls || 0)}</strong></span>
      <span>Xong: <strong class="text-primary">${VbeeAPI.escapeHtml(c.completed || 0)}</strong></span>
      <span>Lỗi: <strong class="text-danger">${VbeeAPI.escapeHtml(c.failed || 0)}</strong></span>
      <span>Retry: <strong>${VbeeAPI.escapeHtml(c.retries || 0)}</strong></span>
    `;
  }

  function renderQueue() {
    const el = document.getElementById("cQueueStream");
    el.innerHTML = store.queue
      .map(
        (e) =>
          `<div class="c-line">[${VbeeAPI.escapeHtml(e.timestamp)}] [<strong>${VbeeAPI.escapeHtml(e.action)}</strong>] ${e.job_id ? `(${VbeeAPI.escapeHtml(e.job_id)}) ` : ""}${VbeeAPI.escapeHtml(e.message)}</div>`
      )
      .join("");
    el.scrollTop = el.scrollHeight;
  }

  function renderAuth() {
    const el = document.getElementById("cAuthStream");
    el.innerHTML = store.auth
      .map(
        (e) =>
          `<div class="c-line c-lvl-${VbeeAPI.escapeHtml(e.level)}">[${VbeeAPI.escapeHtml(e.timestamp)}] [${VbeeAPI.escapeHtml(e.event_type)}] ${VbeeAPI.escapeHtml(e.message)}</div>`
      )
      .join("");
    el.scrollTop = el.scrollHeight;
  }

  async function runDiagCommand(command) {
    const out = document.getElementById("cDiagOutput");
    const cmdLine = document.createElement("div");
    cmdLine.className = "c-line c-lvl-INFO";
    cmdLine.textContent = `> ${command}`;
    out.appendChild(cmdLine);

    try {
      const res = await VbeeAPI.post("/api/console/exec", { command });
      const resLine = document.createElement("pre");
      resLine.className = "c-line";
      resLine.style.margin = "2px 0 8px";
      resLine.textContent = res.data.output;
      out.appendChild(resLine);
    } catch (err) {
      const errLine = document.createElement("div");
      errLine.className = "c-line c-lvl-ERROR";
      errLine.textContent = `Lỗi: ${err.message}`;
      out.appendChild(errLine);
    }
    out.scrollTop = out.scrollHeight;
  }

  return { init, toggleCollapse };
})();
