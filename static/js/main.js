import { api } from "./api.js";
import "./picker.js";
import { disposeCharts, resizeCharts } from "./charts.js";
import { addRecent, getLastQuarter, setLastQuarter } from "./store.js";
import { $, $$, debounce, escapeHtml, parseHashQuery, svgIcon } from "./utils.js";
import { render as marketView } from "./views/market.js";
import { render as screenerView } from "./views/screener.js";
import { render as fundsView } from "./views/funds.js";
import { render as fundView } from "./views/fund.js";
import { render as managersView } from "./views/managers.js";
import { render as portfolioView } from "./views/portfolio.js";
import { render as stocksView } from "./views/stocks.js";
import { render as aboutView } from "./views/about.js";

export const appState = { meta: null };

const routes = [
  { test: /^\/?$/, view: marketView, nav: "market", crumb: "市场全景", title: "市场全景" },
  { test: /^\/market$/, view: marketView, nav: "market", crumb: "市场全景", title: "市场全景" },
  { test: /^\/screener$/, view: screenerView, nav: "screener", crumb: "基金筛选", title: "基金筛选" },
  { test: /^\/funds$/, view: fundsView, nav: "funds", crumb: "基金档案", title: "基金档案" },
  { test: /^\/fund\/\d{6}$/, view: fundView, nav: "funds", crumb: "基金档案 / 基金详情", title: "基金详情" },
  { test: /^\/fund(?:\/.*)?$/, view: fundView, nav: "funds", crumb: "基金档案 / 基金详情", title: "基金详情" },
  { test: /^\/managers$/, view: managersView, nav: "managers", crumb: "基金经理", title: "基金经理" },
  { test: /^\/portfolio$/, view: portfolioView, nav: "portfolio", crumb: "组合工坊", title: "组合工坊" },
  { test: /^\/stocks$/, view: stocksView, nav: "stocks", crumb: "重仓股透视", title: "重仓股透视" },
  { test: /^\/about$/, view: aboutView, nav: "about", crumb: "数据与方法", title: "数据与方法" },
];

let renderToken = 0;
let revealObserver = null;
let scrollTicking = false;

const prefersReduced = () =>
  Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

function cleanupReveal() {
  if (revealObserver) {
    revealObserver.disconnect();
    revealObserver = null;
  }
}

/* 滚动入场：IntersectionObserver 触发，透明度 0→1 + 上移 24px + 模糊 8px→0，逐层 stagger 65ms */
function observeReveal(root) {
  const targets = Array.from(
    root.querySelectorAll(".card, .kpi-card, .page-head, .callout")
  ).filter((el) => !el.closest(".modal-card") && !el.classList.contains("reveal"));
  if (!targets.length) return;
  if (prefersReduced()) {
    targets.forEach((el) => el.classList.add("reveal", "is-revealed"));
    return;
  }
  targets.forEach((el) => {
    const siblings = el.parentElement
      ? Array.from(el.parentElement.children).filter((child) => targets.includes(child))
      : [el];
    const order = Math.max(0, siblings.indexOf(el));
    el.classList.add("reveal");
    el.style.setProperty("--reveal-delay", `${Math.min(order, 6) * 65}ms`);
  });
  if (!revealObserver) {
    revealObserver = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (!entry.isIntersecting) return;
          entry.target.classList.add("is-revealed");
          revealObserver?.unobserve(entry.target);
        });
      },
      { rootMargin: "0px 0px -8% 0px", threshold: 0.01 }
    );
  }
  targets.forEach((el) => revealObserver.observe(el));
}

/* KPI 数字 count-up：easeOutExpo，1200ms，保留原千分位/小数/后缀格式 */
function animateCounter(el) {
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  const node = walker.nextNode();
  if (!node) return;
  const raw = node.nodeValue || "";
  const match = raw.match(/^(\s*[+-]?)(\d[\d,]*(?:\.\d+)?)(\s*[^\d\s]*.*)$/s);
  if (!match) return;
  const [, prefix, numStr, suffix] = match;
  const target = Number(numStr.replace(/,/g, ""));
  if (!Number.isFinite(target) || target === 0) return;
  const decimals = (numStr.split(".")[1] || "").length;
  const useComma = numStr.includes(",");
  const format = (value) => {
    const fixed = decimals ? value.toFixed(decimals) : String(Math.round(value));
    return useComma
      ? Number(fixed).toLocaleString("en-US", {
          minimumFractionDigits: decimals,
          maximumFractionDigits: decimals,
        })
      : fixed;
  };
  const started = performance.now();
  const duration = 1200;
  const tick = (now) => {
    if (!node.isConnected) return;
    const progress = Math.min((now - started) / duration, 1);
    const eased = progress === 1 ? 1 : 1 - Math.pow(2, -10 * progress);
    node.nodeValue = `${prefix}${format(target * eased)}${suffix}`;
    if (progress < 1) requestAnimationFrame(tick);
  };
  node.nodeValue = `${prefix}${format(0)}${suffix}`;
  requestAnimationFrame(tick);
}

function decorateView(view) {
  if (!view) return;
  observeReveal(view);
  if (prefersReduced()) return;
  view.querySelectorAll(".kpi-value").forEach((el) => animateCounter(el));
}

function updateScrollUI() {
  scrollTicking = false;
  const doc = document.documentElement;
  const max = doc.scrollHeight - window.innerHeight;
  const progress = max > 0 ? Math.min(Math.max(window.scrollY / max, 0), 1) : 0;
  const bar = $("#scrollProgress");
  if (bar) bar.style.transform = `scaleX(${progress})`;
  const topbar = $(".topbar");
  if (topbar) topbar.classList.toggle("scrolled", window.scrollY > 8);
  const aurora = $("#aurora");
  if (aurora && !prefersReduced()) {
    aurora.style.transform = `translate3d(0, ${Math.round(-window.scrollY * 0.035)}px, 0)`;
  }
}

function setupScrollUI() {
  window.addEventListener(
    "scroll",
    () => {
      if (scrollTicking) return;
      scrollTicking = true;
      requestAnimationFrame(updateScrollUI);
    },
    { passive: true }
  );
  window.addEventListener("resize", updateScrollUI);
  updateScrollUI();
}

function currentRoute() {
  const raw = location.hash.replace(/^#/, "") || "/market";
  const [path] = raw.split("?");
  const route = routes.find((item) => item.test.test(path));
  return { route: route || routes[1], path, params: parseHashQuery(location.hash) };
}

function setActiveNav(nav) {
  $$("#nav a, .nav a[data-nav]").forEach((link) => {
    link.classList.toggle("active", link.dataset.nav === nav);
  });
}

let closeSearch = () => {};

export async function navigate(hash) {
  if (location.hash === hash) {
    await renderRoute();
  } else {
    location.hash = hash;
  }
}

async function renderRoute() {
  const token = ++renderToken;
  const { route, params } = currentRoute();
  disposeCharts();
  cleanupReveal();
  closeSearch();
  setActiveNav(route.nav);
  $("#crumb").textContent = route.crumb;
  document.title = `${route.title} · FundScope`;
  const previous = $("#view");
  const view = previous ? previous.cloneNode(false) : document.createElement("main");
  view.id = "view";
  if (previous) previous.replaceWith(view);
  else $("#view-root")?.appendChild(view);
  window.scrollTo({ top: 0, behavior: "instant" });
  try {
    await route.view(view, params, appState);
  } catch (error) {
    if (token !== renderToken) return;
    view.innerHTML = `<div class="card"><div class="card-body"><div class="error-box">${escapeHtml(error.message || "页面加载失败")}</div></div></div>`;
  }
  if (token !== renderToken) return;
  if (instantRender) {
    // 主题切换时由 View Transition 负责整体过渡，卡片直接呈现，避免重复入场与数字重播
    view?.querySelectorAll(".card, .kpi-card, .page-head, .callout").forEach((el) => {
      el.classList.add("reveal", "is-revealed");
    });
  } else {
    decorateView(view);
  }
  setActiveNav(route.nav);
  resizeCharts();
}

/* ------------------------------------------------------------- search --- */
function setupSearch() {
  const input = $("#globalSearch");
  const panel = $("#searchPanel");
  let results = null;
  let activeIndex = -1;
  let searchRequest = 0;

  closeSearch = () => {
    searchRequest += 1;
    results = null;
    input.value = "";
    panel.classList.remove("open");
    input.blur();
  };

  const renderPanel = () => {
    if (!results) return;
    const { funds = [], stocks = [] } = results;
    if (!funds.length && !stocks.length) {
      panel.innerHTML = '<div class="search-empty">没有找到匹配的基金或重仓股</div>';
      panel.classList.add("open");
      return;
    }
    let html = "";
    if (funds.length) {
      html += '<div class="search-group">基金</div>';
      funds.forEach((fund, index) => {
        html += `<div class="search-item" data-kind="fund" data-code="${fund.code}" data-index="${index}">
          <div class="si-main"><div class="si-name">${escapeHtml(fund.name)}</div>
          <div class="si-meta">${escapeHtml(fund.code)} · ${escapeHtml(fund.type || "基金")}${fund.r1y !== null && fund.r1y !== undefined ? ` · 近1年 ${fund.r1y > 0 ? "+" : ""}${fund.r1y}%` : ""}</div></div>
          <span class="si-tag">基金</span>
        </div>`;
      });
    }
    if (stocks.length) {
      html += '<div class="search-group">重仓股</div>';
      stocks.forEach((stock, index) => {
        html += `<div class="search-item" data-kind="stock" data-code="${stock.code}" data-index="${index}">
          <div class="si-main"><div class="si-name">${escapeHtml(stock.name)}</div>
          <div class="si-meta">${escapeHtml(stock.code)} · ${escapeHtml(stock.industry || "—")} · ${stock.fund_count ?? "—"} 只基金持有</div></div>
          <span class="si-tag">股票</span>
        </div>`;
      });
    }
    panel.innerHTML = html;
    panel.classList.add("open");
    activeIndex = -1;
  };

  const doSearch = debounce(async () => {
    const query = input.value.trim();
    const current = ++searchRequest;
    if (!query) {
      panel.classList.remove("open");
      results = null;
      return;
    }
    panel.innerHTML = '<div class="search-empty">搜索中…</div>';
    panel.classList.add("open");
    try {
      const data = await api.search(query);
      if (current !== searchRequest || input.value.trim() !== query || !panel.isConnected) return;
      results = data;
      renderPanel();
    } catch (error) {
      if (current !== searchRequest || input.value.trim() !== query || !panel.isConnected) return;
      panel.innerHTML = `<div class="search-empty">${escapeHtml(error.message)}</div>`;
    }
  }, 260);

  input.addEventListener("input", doSearch);
  input.addEventListener("focus", () => {
    if (results && input.value.trim()) panel.classList.add("open");
  });

  panel.addEventListener("mousedown", (event) => {
    const item = event.target.closest(".search-item");
    if (!item) return;
    event.preventDefault();
    const code = item.dataset.code;
    if (item.dataset.kind === "fund") {
      const fund = results.funds.find((f) => f.code === code);
      addRecent(fund);
      navigate(`#/fund/${code}`);
    } else {
      const stock = results.stocks.find((s) => s.code === code);
      navigate(`#/stocks?code=${code}${stock?.quarter ? `&quarter=${stock.quarter}` : ""}`);
    }
    input.value = "";
    results = null;
    panel.classList.remove("open");
  });

  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeSearch();
      return;
    }
    if (!results) return;
    const items = $$(".search-item", panel);
    if (!items.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      activeIndex = event.key === "ArrowDown"
        ? Math.min(items.length - 1, activeIndex + 1)
        : Math.max(0, activeIndex - 1);
      items.forEach((item, index) => item.classList.toggle("active", index === activeIndex));
    }
    if (event.key === "Enter") {
      event.preventDefault();
      (items[activeIndex >= 0 ? activeIndex : 0]).dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    }
  });

  document.addEventListener("click", (event) => {
    if (!event.target.closest(".global-search")) panel.classList.remove("open");
  });
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || "");
  const kbd = $("#searchKbd");
  if (kbd) kbd.textContent = isMac ? "⌘K" : "Ctrl K";
  document.addEventListener("keydown", (event) => {
    const inField = ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "");
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      input.focus();
      input.select();
      if (results && input.value.trim()) panel.classList.add("open");
      return;
    }
    if (event.key === "/" && !inField) {
      event.preventDefault();
      input.focus();
    }
  });
}

/* ---------------------------------------------------------------- boot --- */
async function loadMeta() {
  try {
    const meta = await api.meta();
    appState.meta = meta;
    const updated = meta.updated_at || "—";
    $("#sideQuarter").textContent = `${meta.latest_label} · ${meta.fund_total.toLocaleString("en-US")} 只基金`;
    $("#sideCount").textContent = `最近更新 ${updated}`;
    $("#quarterPill").textContent = `${meta.latest_label} · 持仓`;
    $("#updatedAt").textContent = updated === "—" ? "" : `上次抓取 ${updated.slice(5)}`;
    if (!getLastQuarter()) setLastQuarter(meta.latest_quarter);
    return meta;
  } catch (error) {
    $("#sideQuarter").textContent = "数据服务未就绪";
    $("#sideCount").textContent = "请先运行 scripts/warmup.py";
    return null;
  }
}

function setupSidebar() {
  const shell = $("#sidebar");
  const backdrop = $("#mobileBackdrop");
  const menuBtn = $("#menuBtn");
  const setOpen = (open) => {
    shell.classList.toggle("open", open);
    backdrop.classList.toggle("show", open);
    menuBtn.setAttribute("aria-expanded", String(open));
    document.body.style.overflow = open ? "hidden" : "";
  };
  menuBtn.setAttribute("aria-expanded", "false");
  menuBtn.setAttribute("aria-controls", "sidebar");
  menuBtn.addEventListener("click", () => setOpen(!shell.classList.contains("open")));
  backdrop.addEventListener("click", () => setOpen(false));
  $$("#nav a, .nav a[data-nav], .sidebar .brand").forEach((link) => {
    link.addEventListener("click", () => setOpen(false));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && shell.classList.contains("open")) setOpen(false);
  });
  window.addEventListener("resize", () => {
    if (window.innerWidth > 900 && shell.classList.contains("open")) setOpen(false);
  });
}

function setupQuarterPill() {
  $("#quarterPill").addEventListener("click", () => navigate("#/market"));
}

function currentTheme() {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

function updateThemeButton() {
  const button = $("#themeBtn");
  if (!button) return;
  const theme = currentTheme();
  button.innerHTML = `<svg class="icon"><use href="#i-${theme === "light" ? "moon" : "sun"}"/></svg>`;
  button.title = theme === "light" ? "切换深色模式" : "切换浅色模式";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "light" ? "#f3f6fa" : "#080a0f");
}

let instantRender = false;
let themeTarget = null;
let themeSeq = 0;

function setupTheme() {
  updateThemeButton();
  $("#themeBtn")?.addEventListener("click", async () => {
    const root = document.documentElement;
    const button = $("#themeBtn");
    const from = themeTarget || currentTheme();
    const next = from === "light" ? "dark" : "light";
    const seq = ++themeSeq;
    themeTarget = next;
    const scrollY = window.scrollY;

    // 圆形揭示以主题按钮为圆心：记录圆心与覆盖视口所需半径
    if (button) {
      const rect = button.getBoundingClientRect();
      const x = rect.left + rect.width / 2;
      const y = rect.top + rect.height / 2;
      const radius = Math.ceil(
        Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y))
      );
      root.style.setProperty("--theme-x", `${Math.round(x)}px`);
      root.style.setProperty("--theme-y", `${Math.round(y)}px`);
      root.style.setProperty("--theme-r", `${radius}px`);
    }

    const apply = async () => {
      instantRender = true;
      try {
        root.dataset.theme = next;
        try {
          localStorage.setItem("fundscope.theme", next);
        } catch (error) { /* ignore */ }
        updateThemeButton();
        await renderRoute();
      } finally {
        if (seq === themeSeq) {
          instantRender = false;
          themeTarget = null;
        }
        window.scrollTo({ top: scrollY, behavior: "instant" });
      }
    };
    if (prefersReduced()) {
      await apply();
      return;
    }
    if (typeof document.startViewTransition === "function") {
      root.classList.add("theme-switching");
      const transition = document.startViewTransition(apply);
      transition.finished
        .finally(() => {
          if (seq === themeSeq) root.classList.remove("theme-switching");
        })
        .catch(() => {});
    } else {
      root.classList.add("theme-fade");
      await apply();
      window.setTimeout(() => root.classList.remove("theme-fade"), 380);
    }
  });
}

async function boot() {
  document.documentElement.classList.add("js-reveal");
  setupSidebar();
  setupSearch();
  setupQuarterPill();
  setupTheme();
  setupScrollUI();
  window.addEventListener("hashchange", renderRoute);
  window.addEventListener("resize", resizeCharts);
  await loadMeta();
  updateThemeButton();
  if (!location.hash) location.hash = "#/market";
  await renderRoute();
}

boot();
