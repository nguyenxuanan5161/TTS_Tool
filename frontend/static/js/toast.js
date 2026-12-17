window.Toast = (() => {
  const container = () => document.getElementById("toastContainer");
  const activeMap = new Map();

  function show(message, { type = "info", title = "", duration = 3800 } = {}) {
    const root = container();
    if (!root) return;

    const dedupKey = `${type}:${title}:${message}`;
    if (activeMap.has(dedupKey)) {
      const existing = activeMap.get(dedupKey);
      existing.count += 1;
      const badge = existing.el.querySelector(".toast-count");
      if (badge) badge.textContent = `(x${existing.count})`;
      clearTimeout(existing.timer);
      existing.timer = setTimeout(() => remove(dedupKey), duration);
      return;
    }

    const defaultTitles = {
      info: "Thông tin",
      success: "Thành công",
      warning: "Cảnh báo",
      error: "Lỗi",
    };

    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.innerHTML = `
      <div class="toast-title">
        <span>${VbeeAPI.escapeHtml(title || defaultTitles[type] || "Thông báo")} <span class="toast-count muted small"></span></span>
        <button class="icon-btn" style="width:20px;height:20px;font-size:12px" aria-label="Đóng">✕</button>
      </div>
      <div class="toast-msg">${VbeeAPI.escapeHtml(message)}</div>
      <div class="toast-bar" style="animation-duration:${duration}ms"></div>
    `;

    el.querySelector("button").addEventListener("click", () => remove(dedupKey));
    root.appendChild(el);

    const timer = setTimeout(() => remove(dedupKey), duration);
    activeMap.set(dedupKey, { el, timer, count: 1 });
  }

  function remove(key) {
    const item = activeMap.get(key);
    if (!item) return;
    clearTimeout(item.timer);
    item.el.remove();
    activeMap.delete(key);
  }

  return {
    show,
    info: (msg, title) => show(msg, { type: "info", title }),
    success: (msg, title) => show(msg, { type: "success", title }),
    warning: (msg, title) => show(msg, { type: "warning", title }),
    error: (msg, title) => show(msg, { type: "error", title, duration: 5200 }),
  };
})();
