(() => {
  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatShort(sec) {
    if (sec === null || sec === undefined) return "—";
    const s = Math.floor(Number(sec));
    if (s <= 0) return "Hết hạn";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d >= 1) return `${d}d ${h}h`;
    if (h >= 1) return `${h}h ${String(m).padStart(2, "0")}m`;
    return `${m}m`;
  }

  function showToast(msg, type = "info") {
    const c = document.getElementById("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    c.appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  function confirmModal({ title, bodyHtml, confirmLabel = "Xác nhận", danger = false }) {
    return new Promise((resolve) => {
      const backdrop = document.getElementById("modalBackdrop");
      document.getElementById("modalTitle").textContent = title;
      document.getElementById("modalBody").innerHTML = bodyHtml;
      const btnOk = document.getElementById("modalConfirm");
      btnOk.textContent = confirmLabel;
      btnOk.className = danger ? "btn btn-danger-outline btn-sm" : "btn btn-primary btn-sm";
      backdrop.hidden = false;

      function done(val) {
        backdrop.hidden = true;
        btnOk.removeEventListener("click", onOk);
        document.getElementById("modalCancel").removeEventListener("click", onCancel);
        document.getElementById("modalClose").removeEventListener("click", onCancel);
        document.removeEventListener("keydown", onKey);
        resolve(val);
      }
      const onOk = () => done(true);
      const onCancel = () => done(false);
      const onKey = (e) => {
        if (e.key === "Escape") done(false);
      };
      btnOk.addEventListener("click", onOk);
      document.getElementById("modalCancel").addEventListener("click", onCancel);
      document.getElementById("modalClose").addEventListener("click", onCancel);
      document.addEventListener("keydown", onKey);
    });
  }

  async function api(url, opts = {}) {
    const cfg = { ...opts };
    cfg.headers = { ...(opts.headers || {}) };
    if (cfg.body && typeof cfg.body === "object") {
      cfg.headers["Content-Type"] = "application/json";
      cfg.body = JSON.stringify(cfg.body);
    }
    const res = await fetch(url, cfg);
    const data = await res.json();
    if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  let latestState = null;

  function renderState(st) {
    latestState = st;
    const c = st.counts || {};
    document.getElementById("summaryPills").innerHTML = `
      <span class="badge badge-muted">Tổng: ${c.total || 0}</span>
      <span class="badge badge-ok">Đủ AT &amp; RT: ${c.done_full || 0}</span>
      <span class="badge badge-warn">Chỉ có AT: ${c.done_at_only || 0}</span>
      <span class="badge badge-err">Lỗi/Lệch: ${(c.failed || 0) + (c.mismatch || 0)}</span>
    `;

    const includeAtOnly = document.getElementById("chkIncludeAtOnly").checked;
    const exportable = (c.done_full || 0) + (includeAtOnly ? (c.done_at_only || 0) : 0);
    document.getElementById("btnCopyBatch").disabled = exportable === 0;
    document.getElementById("btnDownloadBatch").disabled = exportable === 0;
    document.getElementById("btnStartHarvest").disabled = st.running || (c.total || 0) === 0;

    // Active banner
    const banner = document.getElementById("activeBanner");
    if (st.running) {
      const activeAcc = (st.accounts || []).find((a) => a.id === st.active_id);
      banner.hidden = false;
      document.getElementById("activeBannerText").textContent = activeAcc
        ? `[${activeAcc.email}] ${activeAcc.status_detail}`
        : "Đang chạy phiên thu thập bán tự động...";
    } else {
      banner.hidden = true;
    }

    // Table
    const tbody = document.getElementById("accTbody");
    const rows = st.accounts || [];
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-state">Chưa nạp tài khoản nào. Hãy nhập danh sách bên trái và bấm <strong>Nạp danh sách</strong>.</td></tr>`;
    } else {
      tbody.innerHTML = rows
        .map((a, idx) => {
          let stBadge = `<span class="badge badge-muted">Chờ</span>`;
          if (a.status === "running") stBadge = `<span class="badge badge-run">Đang thu thập...</span>`;
          else if (a.status === "done_full") stBadge = `<span class="badge badge-ok">Đủ cả AT &amp; RT</span>`;
          else if (a.status === "done_at_only") stBadge = `<span class="badge badge-warn">Chỉ có AT</span>`;
          else if (a.status === "mismatch") stBadge = `<span class="badge badge-err">Lệch email</span>`;
          else if (a.status === "failed") stBadge = `<span class="badge badge-err">Lỗi</span>`;
          else if (a.status === "skipped") stBadge = `<span class="badge badge-muted">Bỏ qua</span>`;

          const atInfo = a.access_info || {};
          const rtInfo = a.refresh_info || {};
          const atHtml = a.has_access_token
            ? `<span class="token-pill ${atInfo.expired ? "err" : "ok"}" title="${esc(a.access_token_masked)}">${formatShort(atInfo.remaining_seconds)}</span>`
            : `<span class="muted">—</span>`;
          const rtHtml = a.has_refresh_token
            ? `<span class="token-pill ${rtInfo.is_jwt ? (rtInfo.expired ? "err" : "ok") : "warn"}" title="${esc(a.refresh_token_masked)}">${rtInfo.is_jwt ? formatShort(rtInfo.remaining_seconds) : "Opaque"}</span>`
            : `<span class="muted">—</span>`;

          return `
            <tr class="${a.status === "running" ? "row-running" : ""}">
              <td>${idx + 1}</td>
              <td>
                <div><strong>${esc(a.email)}</strong></div>
                <div class="muted small">${esc(a.status_detail || "")}</div>
              </td>
              <td>${stBadge}</td>
              <td>${atHtml}</td>
              <td>${rtHtml}</td>
              <td style="text-align:right">
                ${a.has_access_token ? `<button class="btn btn-secondary btn-xs" data-copy1="${a.id}" data-email="${esc(a.email)}" title="Sao chép JSON 1 tài khoản">📋 Copy</button>` : ""}
                ${!st.running ? `<button class="btn btn-secondary btn-xs" data-retry1="${a.id}" title="Thu thập lại tài khoản này">↻</button>` : ""}
              </td>
            </tr>
          `;
        })
        .join("");

      tbody.querySelectorAll("[data-copy1]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const ok = await confirmModal({
            title: "Sao chép JSON 1 tài khoản",
            bodyHtml: `<p>Sao chép gói JSON chứa token của <strong>${esc(btn.dataset.email)}</strong> vào clipboard (không chứa mật khẩu) để dán vào <strong>ahntts.io.vn → Quản lý Token</strong>?</p>`,
            confirmLabel: "Sao chép vào clipboard",
          });
          if (!ok) return;
          try {
            const res = await api(`/api/export/single/${btn.dataset.copy1}`, { method: "POST" });
            await navigator.clipboard.writeText(JSON.stringify(res.data, null, 2));
            showToast(`Đã sao chép JSON của ${btn.dataset.email}`, "ok");
          } catch (err) {
            showToast(err.message, "err");
          }
        });
      });

      tbody.querySelectorAll("[data-retry1]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          try {
            const ch = document.getElementById("browserSelect").value;
            await api("/api/session/start", { method: "POST", body: { account_ids: [btn.dataset.retry1], browser_channel: ch } });
            refreshState();
          } catch (err) {
            showToast(err.message, "err");
          }
        });
      });
    }

    // Logs
    const logEl = document.getElementById("logStream");
    logEl.innerHTML = (st.logs || [])
      .map((l) => `<div class="log-line log-${esc(l.level)}">[${esc(l.time)}] [${esc(l.level)}] ${esc(l.message)}</div>`)
      .join("");
    logEl.scrollTop = logEl.scrollHeight;
  }

  async function refreshState() {
    try {
      const res = await api("/api/state");
      renderState(res.data);
    } catch {
      // ignore transient poll error
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const fileInput = document.getElementById("accFileInput");
    document.getElementById("btnChooseAccFile").addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", () => {
      const f = fileInput.files?.[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => {
        document.getElementById("accTextarea").value = String(reader.result || "");
        document.getElementById("accFileMeta").textContent = `Đã đọc file: ${f.name}`;
      };
      reader.readAsText(f, "utf-8");
    });

    document.getElementById("btnLoadAccounts").addEventListener("click", async () => {
      const text = document.getElementById("accTextarea").value.trim();
      if (!text) return showToast("Vui lòng nhập hoặc chọn file danh sách tài khoản.", "warn");
      try {
        const res = await api("/api/accounts/load", { method: "POST", body: { text, append: false } });
        showToast(res.message, "ok");
        document.getElementById("accTextarea").value = ""; // clear raw passwords from textarea immediately
        refreshState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("btnStartHarvest").addEventListener("click", async () => {
      try {
        const ch = document.getElementById("browserSelect").value;
        const res = await api("/api/session/start", { method: "POST", body: { browser_channel: ch } });
        showToast(res.message, "ok");
        refreshState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("btnBannerSkip").addEventListener("click", () => api("/api/session/skip", { method: "POST" }).then(refreshState));
    document.getElementById("btnBannerStop").addEventListener("click", () => api("/api/session/stop", { method: "POST" }).then(refreshState));
    document.getElementById("chkIncludeAtOnly").addEventListener("change", () => latestState && renderState(latestState));

    document.getElementById("btnCopyBatch").addEventListener("click", async () => {
      const includeAtOnly = document.getElementById("chkIncludeAtOnly").checked;
      const ok = await confirmModal({
        title: "Sao chép nguyên lô JSON",
        bodyHtml: `<p>Gói JSON chứa token nhạy cảm (đã loại bỏ hoàn toàn mật khẩu). ${
          includeAtOnly ? "<br/><strong style='color:#b45309'>Lưu ý:</strong> Bạn đang bật kèm các dòng <em>Chỉ có AT</em> (không tự gia hạn được)." : ""
        }</p><p>Xác nhận sao chép vào clipboard để dán vào <strong>ahntts.io.vn → Nhập hàng loạt</strong>?</p>`,
        confirmLabel: "Sao chép nguyên lô",
      });
      if (!ok) return;
      try {
        const res = await api("/api/export/batch", { method: "POST", body: { include_at_only: includeAtOnly } });
        await navigator.clipboard.writeText(JSON.stringify(res.data, null, 2));
        showToast(`Đã sao chép lô JSON gồm ${res.data.accounts.length} tài khoản!`, "ok");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("btnDownloadBatch").addEventListener("click", async () => {
      const includeAtOnly = document.getElementById("chkIncludeAtOnly").checked;
      const ok = await confirmModal({
        title: "Tải file JSON xuất token",
        bodyHtml: `<p>File <code>.json</code> chứa token truy cập (không có mật khẩu) để bạn chọn tải lên tại <strong>ahntts.io.vn → Nhập hàng loạt</strong>.</p><p class="muted small">Hãy xóa file sau khi nạp xong để đảm bảo an toàn.</p>`,
        confirmLabel: "Tải file .json",
      });
      if (!ok) return;
      window.location.href = `/api/export/download?include_at_only=${includeAtOnly ? "1" : "0"}`;
      showToast("Đang tải file JSON về máy...", "ok");
    });

    document.getElementById("btnWipeSession").addEventListener("click", async () => {
      const ok = await confirmModal({
        title: "Xóa sạch phiên & file tạm local",
        bodyHtml: `<p>Toàn bộ mật khẩu, token đang lưu trong RAM, nhật ký và file tạm local sẽ bị xóa sạch ngay lập tức.</p>`,
        confirmLabel: "Xóa sạch ngay",
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await api("/api/session/wipe", { method: "POST" });
        document.getElementById("accTextarea").value = "";
        showToast(res.message, "ok");
        refreshState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    refreshState();
    setInterval(refreshState, 1200);
  });
})();
