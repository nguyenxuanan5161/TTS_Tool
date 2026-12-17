window.CustomModal = (() => {
  const backdrop = () => document.getElementById("customModalBackdrop");
  const iconEl = () => document.getElementById("customModalIcon");
  const titleEl = () => document.getElementById("customModalTitle");
  const bodyEl = () => document.getElementById("customModalBody");
  const techWrap = () => document.getElementById("customModalTechWrap");
  const techToggle = () => document.getElementById("customModalTechToggle");
  const techPre = () => document.getElementById("customModalTechPre");
  const extraEl = () => document.getElementById("customModalExtra");
  const footerEl = () => document.getElementById("customModalFooter");
  const closeBtn = () => document.getElementById("customModalClose");

  let activeResolve = null;
  let lastFocused = null;
  let keyListener = null;

  const ICONS = {
    info: "ℹ",
    success: "✓",
    warning: "!",
    error: "✕",
    danger: "🗑",
  };

  function close(result) {
    const bd = backdrop();
    if (!bd || bd.hidden) return;
    bd.hidden = true;
    if (keyListener) {
      document.removeEventListener("keydown", keyListener);
      keyListener = null;
    }
    if (lastFocused && typeof lastFocused.focus === "function") {
      lastFocused.focus();
    }
    const resolver = activeResolve;
    activeResolve = null;
    if (resolver) resolver(result);
  }

  function open({
    type = "info",
    title = "Thông báo",
    message = "",
    htmlMessage = "",
    technicalDetail = "",
    extraHtml = "",
    buttons = [],
    closeResult = null,
  }) {
    return new Promise((resolve) => {
      if (activeResolve) close(null);
      activeResolve = resolve;
      lastFocused = document.activeElement;

      const bd = backdrop();
      const ic = iconEl();
      ic.className = `modal-icon ${type}`;
      ic.textContent = ICONS[type] || "ℹ";
      titleEl().textContent = title;

      if (htmlMessage) {
        bodyEl().innerHTML = htmlMessage;
      } else {
        bodyEl().textContent = message;
      }

      if (technicalDetail) {
        techWrap().hidden = false;
        techPre().textContent = typeof technicalDetail === "string" ? technicalDetail : JSON.stringify(technicalDetail, null, 2);
        techPre().hidden = true;
        techToggle().textContent = "Xem chi tiết kỹ thuật ▾";
        techToggle().onclick = () => {
          const isHidden = techPre().hidden;
          techPre().hidden = !isHidden;
          techToggle().textContent = isHidden ? "Ẩn chi tiết kỹ thuật ▴" : "Xem chi tiết kỹ thuật ▾";
        };
      } else {
        techWrap().hidden = true;
      }

      if (extraHtml) {
        extraEl().hidden = false;
        extraEl().innerHTML = extraHtml;
      } else {
        extraEl().hidden = true;
        extraEl().innerHTML = "";
      }

      const ft = footerEl();
      ft.innerHTML = "";
      buttons.forEach((btnCfg) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = `btn ${btnCfg.className || "btn-secondary"}`;
        b.textContent = btnCfg.label;
        b.onclick = () => {
          const val = typeof btnCfg.onClick === "function" ? btnCfg.onClick(bd) : btnCfg.value;
          if (val !== false) close(val);
        };
        ft.appendChild(b);
      });

      closeBtn().onclick = () => close(closeResult);
      bd.onclick = (e) => {
        if (e.target === bd) close(closeResult);
      };

      bd.hidden = false;

      // Focus trap & Esc
      const focusables = () =>
        Array.from(bd.querySelectorAll("button, input, textarea, select, [tabindex]:not([tabindex='-1'])")).filter(
          (el) => !el.disabled && el.offsetParent !== null
        );
      const firstInput = bd.querySelector("input[type='text'], textarea");
      if (firstInput) firstInput.focus();
      else {
        const f = focusables();
        if (f.length) f[f.length - 1].focus();
      }

      keyListener = (e) => {
        if (e.key === "Escape") {
          e.preventDefault();
          close(closeResult);
        } else if (e.key === "Tab") {
          const f = focusables();
          if (!f.length) return;
          const first = f[0];
          const last = f[f.length - 1];
          if (e.shiftKey && document.activeElement === first) {
            e.preventDefault();
            last.focus();
          } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault();
            first.focus();
          }
        }
      };
      document.addEventListener("keydown", keyListener);
    });
  }

  function alertBox({ type = "info", title = "Thông báo", message = "", htmlMessage = "", technicalDetail = "" }) {
    return open({
      type,
      title,
      message,
      htmlMessage,
      technicalDetail,
      buttons: [{ label: "Đã hiểu", className: "btn-primary", value: true }],
      closeResult: true,
    });
  }

  function confirmDelete({
    title = "Xác nhận xóa",
    targetLabel = "",
    description = "",
    showDeleteFilesCheckbox = false,
    defaultDeleteFiles = true,
    confirmLabel = "Xóa ngay",
  }) {
    const safeTarget = VbeeAPI.escapeHtml(targetLabel);
    const safeDesc = VbeeAPI.escapeHtml(description);
    const htmlMessage = `
      <p style="margin:0 0 8px">Bạn có chắc chắn muốn xóa <strong>${safeTarget}</strong>?</p>
      ${safeDesc ? `<p class="muted small" style="margin:0">${safeDesc}</p>` : ""}
    `;
    const extraHtml = showDeleteFilesCheckbox
      ? `<label class="checkbox-row" style="margin:0;padding:8px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;">
           <input type="checkbox" id="modalDeleteDiskFiles" ${defaultDeleteFiles ? "checked" : ""} />
           <span>Xóa luôn file âm thanh trên ổ đĩa</span>
         </label>`
      : "";

    return open({
      type: "danger",
      title,
      htmlMessage,
      extraHtml,
      closeResult: { confirmed: false, deleteFiles: false },
      buttons: [
        { label: "Hủy", className: "btn-secondary", value: { confirmed: false, deleteFiles: false } },
        {
          label: confirmLabel,
          className: "btn-danger",
          onClick: (bd) => {
            const cb = bd.querySelector("#modalDeleteDiskFiles");
            return { confirmed: true, deleteFiles: cb ? cb.checked : false };
          },
        },
      ],
    });
  }

  function promptInput({ title = "Nhập thông tin", label = "", placeholder = "", defaultValue = "", confirmLabel = "Lưu" }) {
    const extraHtml = `
      <div class="form-group" style="margin:0">
        <label for="modalPromptInput">${VbeeAPI.escapeHtml(label)}</label>
        <input type="text" id="modalPromptInput" class="input" placeholder="${VbeeAPI.escapeHtml(placeholder)}" value="${VbeeAPI.escapeHtml(defaultValue)}" />
      </div>
    `;
    return open({
      type: "info",
      title,
      extraHtml,
      closeResult: null,
      buttons: [
        { label: "Hủy", className: "btn-secondary", value: null },
        {
          label: confirmLabel,
          className: "btn-primary",
          onClick: (bd) => {
            const inp = bd.querySelector("#modalPromptInput");
            const v = (inp ? inp.value : "").trim();
            if (!v) {
              if (inp) inp.focus();
              return false;
            }
            return v;
          },
        },
      ],
    });
  }

  return { open, alertBox, confirmDelete, promptInput };
})();
