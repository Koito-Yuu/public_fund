import { escapeHtml } from "./utils.js";

/* 全站自定义下拉：渐进增强原生 select.select，保留原生值同步与 change 事件 */

const ENHANCED = new WeakSet();
const VALUE_DESC = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value");

const portal = document.createElement("div");
portal.className = "picker-menu";
portal.setAttribute("role", "listbox");
portal.id = "pickerMenuPortal";
document.body.appendChild(portal);
portal.addEventListener("mousedown", (event) => event.preventDefault());

let activeInstance = null;

portal.addEventListener("click", (event) => {
  if (!activeInstance) return;
  const option = event.target.closest?.(".picker-option");
  if (!option) return;
  activeInstance.choose(Number(option.dataset.index));
});

portal.addEventListener("pointermove", (event) => {
  if (!activeInstance) return;
  const option = event.target.closest?.(".picker-option");
  if (!option) return;
  const index = Number(option.dataset.index);
  if (Number.isFinite(index)) activeInstance.highlight(index, false);
});

document.addEventListener(
  "pointerdown",
  (event) => {
    if (!activeInstance) return;
    if (activeInstance.wrapper.contains(event.target) || portal.contains(event.target)) return;
    activeInstance.close();
  },
  true
);

function enhance(select) {
  if (ENHANCED.has(select)) return;
  ENHANCED.add(select);

  const extraClasses = String(select.className || "")
    .split(/\s+/)
    .filter((name) => name && name !== "select")
    .join(" ");
  const ariaLabel = select.getAttribute("aria-label");

  const wrapper = document.createElement("span");
  wrapper.className = "picker";
  select.parentNode.insertBefore(wrapper, select);
  wrapper.appendChild(select);
  select.className = "picker-native";
  select.tabIndex = -1;
  select.setAttribute("aria-hidden", "true");

  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = `select picker-trigger${extraClasses ? ` ${extraClasses}` : ""}`;
  trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-expanded", "false");
  if (ariaLabel) trigger.setAttribute("aria-label", ariaLabel);
  trigger.innerHTML = `<span class="picker-value"></span><svg class="picker-chevron" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  wrapper.appendChild(trigger);

  const valueNode = trigger.querySelector(".picker-value");
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d");
  let activeIndex = -1;
  let isOpen = false;

  const options = () => Array.from(select.options);

  const measure = () => {
    if (!ctx) return;
    const cs = getComputedStyle(trigger);
    if (!cs.fontSize) return;
    ctx.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    let max = 0;
    for (const opt of select.options) {
      const text = (opt.textContent || "").trim();
      if (text) max = Math.max(max, ctx.measureText(text).width);
    }
    const extra = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0) + 22;
    wrapper.style.setProperty("--picker-min-w", `${Math.ceil(max + extra)}px`);
  };

  const renderMenu = () => {
    portal.innerHTML = options()
      .map((opt, index) => {
        const label = (opt.textContent || "").trim();
        return `<button type="button" class="picker-option${index === activeIndex ? " is-active" : ""}" role="option" data-index="${index}" aria-selected="${index === select.selectedIndex}" ${opt.disabled ? "disabled" : ""}>
          <span class="picker-option-label">${escapeHtml(label)}</span>
          <svg class="picker-check" viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.6 4.4 4.4L19 7.6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </button>`;
      })
      .join("");
  };

  const ensureVisible = () => {
    const node = portal.querySelector(".picker-option.is-active");
    if (!node) return;
    const top = node.offsetTop;
    const bottom = top + node.offsetHeight;
    if (top < portal.scrollTop) portal.scrollTop = Math.max(0, top - 8);
    else if (bottom > portal.scrollTop + portal.clientHeight) portal.scrollTop = bottom - portal.clientHeight + 8;
  };

  const position = () => {
    const rect = trigger.getBoundingClientRect();
    const margin = 10;
    const viewW = window.innerWidth;
    const viewH = window.innerHeight;
    portal.style.visibility = "hidden";
    portal.style.maxHeight = `${Math.min(360, viewH - margin * 2)}px`;
    portal.style.minWidth = `${Math.min(Math.max(Math.round(rect.width), 148), viewW - margin * 2)}px`;
    portal.style.maxWidth = `${Math.min(360, viewW - margin * 2)}px`;
    portal.style.left = `${margin}px`;
    portal.style.top = `${margin}px`;
    void portal.offsetWidth;
    const naturalH = portal.offsetHeight;
    const spaceBelow = viewH - rect.bottom - margin - 6;
    const spaceAbove = rect.top - margin - 6;
    const placeAbove = spaceBelow < naturalH && spaceAbove > spaceBelow;
    const available = Math.max(100, Math.min(360, placeAbove ? spaceAbove : spaceBelow));
    portal.style.maxHeight = `${available}px`;
    void portal.offsetWidth;
    const finalH = portal.offsetHeight;
    const finalW = portal.offsetWidth;
    const rawTop = placeAbove ? rect.top - 6 - finalH : rect.bottom + 6;
    const top = Math.max(margin, Math.min(viewH - margin - finalH, rawTop));
    let left = rect.left;
    if (left + finalW > viewW - margin) left = Math.max(margin, viewW - margin - finalW);
    left = Math.max(margin, left);
    portal.style.left = `${Math.round(left)}px`;
    portal.style.top = `${Math.round(top)}px`;
    portal.style.transformOrigin = `${Math.round(Math.max(14, Math.min(finalW - 14, rect.left + rect.width / 2 - left)))}px ${placeAbove ? "bottom" : "top"}`;
    portal.style.visibility = "visible";
  };

  const onViewportChange = (event) => {
    if (event?.type === "scroll" && portal.contains(event.target)) return;
    if (!isOpen) return;
    const rect = trigger.getBoundingClientRect();
    if (rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth) {
      close();
      return;
    }
    position();
  };

  const highlight = (index, scroll = true) => {
    const list = options();
    if (!list.length) return;
    const next = Math.max(0, Math.min(list.length - 1, index));
    if (next === activeIndex) return;
    activeIndex = next;
    portal.querySelectorAll(".picker-option").forEach((node, i) => {
      node.classList.toggle("is-active", i === activeIndex);
    });
    if (scroll) ensureVisible();
  };

  const close = () => {
    if (!isOpen) return;
    isOpen = false;
    wrapper.classList.remove("open");
    trigger.setAttribute("aria-expanded", "false");
    portal.classList.remove("open");
    portal.style.visibility = "";
    window.removeEventListener("scroll", onViewportChange, true);
    window.removeEventListener("resize", onViewportChange);
    if (activeInstance === instance) activeInstance = null;
  };

  const choose = (index) => {
    const opt = options()[index];
    if (!opt || opt.disabled) return;
    if (select.selectedIndex !== index) {
      select.selectedIndex = index;
      sync();
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }
    close();
    trigger.focus();
  };

  const open = (preferIndex = select.selectedIndex) => {
    if (activeInstance && activeInstance !== instance) activeInstance.close();
    const list = options();
    if (!list.length) return;
    activeInstance = instance;
    isOpen = true;
    activeIndex = Math.max(0, Math.min(list.length - 1, preferIndex));
    wrapper.classList.add("open");
    trigger.setAttribute("aria-expanded", "true");
    portal.classList.remove("open");
    renderMenu();
    position();
    void portal.offsetWidth;
    portal.classList.add("open");
    ensureVisible();
    window.addEventListener("scroll", onViewportChange, true);
    window.addEventListener("resize", onViewportChange);
  };

  function sync() {
    const opt = select.options[select.selectedIndex];
    const label = opt ? (opt.textContent || "").trim() : "";
    valueNode.textContent = label;
    trigger.title = label;
    trigger.classList.toggle("is-placeholder", !select.value);
    measure();
    if (isOpen) {
      activeIndex = Math.max(0, select.selectedIndex);
      renderMenu();
    }
  }

  const instance = {
    wrapper,
    trigger,
    close,
    choose,
    highlight,
  };

  trigger.addEventListener("click", () => {
    if (isOpen) close();
    else open();
  });

  // 点击 label 文案（如“行业”“基准”）时打开自定义面板，避免触发隐藏的原生 select
  const hostLabel = select.closest("label");
  if (hostLabel) {
    hostLabel.addEventListener("click", (event) => {
      if (wrapper.contains(event.target)) return;
      event.preventDefault();
      trigger.focus();
      if (!isOpen) open();
    });
  }

  trigger.addEventListener("keydown", (event) => {
    const { key } = event;
    if (key === "ArrowDown" || key === "ArrowUp") {
      event.preventDefault();
      if (!isOpen) {
        open(key === "ArrowUp" ? options().length - 1 : select.selectedIndex);
      } else {
        highlight(activeIndex + (key === "ArrowDown" ? 1 : -1));
      }
    } else if (key === "Enter" || key === " ") {
      event.preventDefault();
      if (isOpen) choose(activeIndex);
      else open();
    } else if (key === "Escape" && isOpen) {
      event.preventDefault();
      close();
    } else if (key === "Home" && isOpen) {
      event.preventDefault();
      highlight(0);
    } else if (key === "End" && isOpen) {
      event.preventDefault();
      highlight(options().length - 1);
    } else if (key === "Tab" && isOpen) {
      close();
    }
  });

  select.addEventListener("change", sync);
  new MutationObserver(sync).observe(select, { childList: true, subtree: true, characterData: true });

  if (VALUE_DESC) {
    Object.defineProperty(select, "value", {
      configurable: true,
      get() {
        return VALUE_DESC.get.call(select);
      },
      set(next) {
        VALUE_DESC.set.call(select, next);
        sync();
      },
    });
  }

  sync();
}

function scan() {
  document.querySelectorAll("select.select").forEach((select) => enhance(select));
}

let scanScheduled = false;
function queueScan() {
  if (scanScheduled) return;
  scanScheduled = true;
  queueMicrotask(() => {
    scanScheduled = false;
    scan();
  });
}

const domObserver = new MutationObserver((mutations) => {
  if (activeInstance && !activeInstance.wrapper.isConnected) activeInstance.close();
  for (const mutation of mutations) {
    for (const node of mutation.addedNodes) {
      if (node.nodeType !== 1) continue;
      if (node.matches?.("select.select") || node.querySelector?.("select.select")) {
        queueScan();
        return;
      }
    }
  }
});

if (document.body) {
  domObserver.observe(document.body, { childList: true, subtree: true });
  queueScan();
} else {
  document.addEventListener("DOMContentLoaded", () => {
    domObserver.observe(document.body, { childList: true, subtree: true });
    queueScan();
  });
}
