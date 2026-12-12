// 入口：导航、模块按需加载、快捷按钮与保存胶囊。业务都在 modules/ 下。
import { bridge } from "./core/api.js";
import { draft, guard, onDraft, onScope, refreshScope, resetScope } from "./core/context.js";
import { h, loadFailed, loading, put } from "./core/dom.js";
import { applyIcons } from "./core/icons.js";
import { busyButton, islandPill, toast } from "./core/motion.js";
import { confirmAction } from "./core/plans.js";
import { invalidateConfig } from "./core/config.js";

// 模块：mount(host) 只执行一次；show(params) 每次打开时调用；scopeChanged() 在切群后、可见时调用。
const LOADERS = {
  dashboard: () => import("./modules/dashboard.js"),
  groups: () => import("./modules/groups.js"),
  members: () => import("./modules/members.js"),
  catalog: () => import("./modules/catalog.js"),
  rules: () => import("./modules/rules.js"),
  replies: () => import("./modules/replies.js"),
  system: () => import("./modules/system.js"),
};
const $ = (selector) => document.querySelector(selector);
const nav = $(".island");
applyIcons();
const placePill = islandPill(nav);
const opened = new Map();
let active = "";
let opening = 0;
const positions = {};

export async function openModule(name, params) {
  if (active === "catalog" && name !== "catalog" && !await guard(["character"], "离开角色管理")) return;
  const sequence = ++opening;
  positions[active] = window.scrollY;
  const repeat = active === name;
  active = name;
  for (const item of nav.querySelectorAll("button")) {
    if (item.dataset.module === name) item.setAttribute("aria-current", "page"); else item.removeAttribute("aria-current");
  }
  // 窄屏导航可横向滚动，把当前项带到中间。
  const current = nav.querySelector("[aria-current]");
  nav.scrollTo({ left: current.offsetLeft - (nav.clientWidth - current.offsetWidth) / 2, behavior: "smooth" });
  placePill();
  let entry = opened.get(name);
  if (!entry) {
    entry = { host: h("section", { class: "panel", "aria-label": nav.querySelector(`[data-module="${name}"]`).title }), module: null, stale: "" };
    opened.set(name, entry);
    $("#modules").append(entry.host);
  }
  for (const [key, item] of opened) item.host.hidden = key !== name;
  updatePill();
  if (!entry.module) {
    put(entry.host, loading("正在打开…"));
    try {
      const module = (await LOADERS[name]()).default;
      if (!entry.module) { entry.host.textContent = ""; await module.mount(entry.host, { openModule, rebuild }); entry.module = module; applyIcons(entry.host); }
    } catch (error) {
      put(entry.host, loadFailed(error, () => openModule(name, params)));
      return;
    }
  }
  if (sequence !== opening) return;
  if (!repeat) window.scrollTo(0, params ? 0 : positions[name] || 0);
  const { stale } = entry;
  entry.stale = "";
  try {
    if (stale === "data") await entry.module.refresh?.();
    await entry.module.show?.(params, { scopeStale: Boolean(stale) });
  }
  catch (error) { toast(error.message || "读取失败。", "bad"); }
}

nav.addEventListener("click", (event) => {
  const name = event.target.closest("[data-module]")?.dataset.module;
  if (name && name !== active) openModule(name);
});

// 切群：可见模块立即刷新，其余模块下次打开时再刷新，不为看不见的页面发请求。
onScope(() => {
  for (const [name, entry] of opened) {
    if (!entry.module) continue;
    if (name === active) Promise.resolve(entry.module.scopeChanged?.()).catch((error) => toast(error.message || "读取失败。", "bad"));
    else entry.stale ||= "scope";
  }
});

// 整库替换后：所有模块重新读取数据，当前模块立即刷新。
async function rebuild() {
  resetScope();
  invalidateConfig();
  for (const entry of opened.values()) entry.stale = "data";
  opened.get(active).stale = "";
  await opened.get(active).module.refresh?.();
}

async function refresh() {
  if (!await guard(["character", "config"], "刷新")) return;
  const entry = opened.get(active);
  await busyButton($("#refresh"), "", async () => {
    try { await refreshScope(); await entry?.module?.refresh?.(); connected(true); }
    catch (error) { connected(false); toast(error.message || "刷新失败。", "bad"); }
  });
}
$("#refresh").addEventListener("click", refresh);

function connected(ok) {
  $("#connection-dot").className = `dot${ok ? "" : " bad"}`;
  $("#connection-text").textContent = ok ? "已连接" : "连接失败，可点右上角刷新重试";
}

// ── 右下快捷按钮与保存胶囊 ──
const fab = $("#fab");
const menu = $("#fab-menu");
const pill = $("#save-bar");
const ACTIONS = [
  ["refresh", "刷新当前页面", "", refresh],
  ["search", "查找设置", "/", () => openModule("rules", { search: true })],
  ["image", "批量导入角色图", "", () => openModule("catalog", { batch: true })],
  ["backup", "创建完整备份", "", () => openModule("system", { backup: true })],
];
menu.append(...ACTIONS.map(([name, text, key, run], index) => {
  const item = h("button", { role: "menuitem", icon: name, onclick: () => { closeMenu(false); run(); } }, text, key && h("kbd", {}, key));
  item.style.setProperty("--k", ACTIONS.length - index);
  return item;
}));
menu.inert = true;
const menuOpen = () => menu.classList.contains("on");
function closeMenu(focus = true) {
  if (!menuOpen()) return;
  menu.classList.remove("on");
  menu.inert = true;
  fab.setAttribute("aria-expanded", "false");
  if (focus && !fab.hidden) fab.focus();
}
fab.addEventListener("click", () => {
  if (menuOpen()) { closeMenu(); return; }
  menu.classList.add("on");
  menu.inert = false;
  fab.setAttribute("aria-expanded", "true");
  menu.firstElementChild.focus();
});
menu.addEventListener("keydown", (event) => {
  if (event.key === "Escape") { event.preventDefault(); closeMenu(); return; }
  if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
  event.preventDefault();
  const items = [...menu.children];
  items[(items.indexOf(document.activeElement) + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus();
});
document.addEventListener("click", (event) => { if (!event.target.closest(".fab-wrap")) closeMenu(false); });
document.addEventListener("keydown", (event) => {
  if (event.key !== "/" || event.target.closest("input, textarea, select, [contenteditable]") || document.querySelector("dialog[open]")) return;
  event.preventDefault();
  openModule("rules", { search: true });
});

// 角色模块优先显示角色草稿；配置草稿在任何模块都保留并显示。
function currentDraft() {
  const character = draft("character");
  if (active === "catalog" && character?.count()) return character;
  const config = draft("config");
  return config?.count() || config?.locked ? config : null;
}
let pillTimer;
let frame = 0;
function updatePill() {
  cancelAnimationFrame(frame);
  frame = requestAnimationFrame(() => {
    const item = currentDraft();
    const visible = Boolean(item);
    if (item) {
      const failed = item.locked?.includes("失败");
      $("#draft-count").textContent = item.locked || `${item.count()} 项未保存`;
      $("#draft-discard").hidden = Boolean(item.locked);
      $("#draft-save").hidden = Boolean(item.locked) && !failed;
      $("#draft-save").textContent = failed ? "重新读取" : "保存";
      $("#draft-save").title = item.name;
    }
    if (visible === pill.classList.contains("on") && pill.hidden === !visible) return;
    clearTimeout(pillTimer);
    if (visible) { closeMenu(false); fab.hidden = true; pill.hidden = false; requestAnimationFrame(() => pill.classList.add("on")); }
    else { pill.classList.remove("on"); pillTimer = setTimeout(() => { pill.hidden = true; fab.hidden = false; }, 320); }
  });
}
onDraft(updatePill);
$("#draft-save").addEventListener("click", async () => {
  const item = currentDraft();
  if (!item) return;
  if (item.locked) { await item.retry(); return; }
  $("#draft-save").disabled = true;
  try { await item.save(); } finally { $("#draft-save").disabled = false; }
});
$("#draft-discard").addEventListener("click", async () => {
  const item = currentDraft();
  if (item && await confirmAction(`放弃${item.name}的 ${item.count()} 项改动？`, { title: "放弃改动", confirmLabel: "放弃", danger: true })) item.discard();
});

await bridge.ready();
await openModule("dashboard");
connected(!document.querySelector("#modules .load-failed"));
