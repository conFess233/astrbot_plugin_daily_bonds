// 全页共用的作用群与草稿守卫。切群前先处理草稿；切换后各模块作废自己的预览与在途请求。
import { createLatest, get, STALE } from "./api.js";
import { button, debounce, groupName, h, loadFailed, loading, put } from "./dom.js";
import { askDraft } from "./plans.js";

export const scope = { current: null };
const listeners = new Set();
export const onScope = (listener) => listeners.add(listener);
export const scopeId = () => scope.current?.id ?? null;

// ── 草稿守卫 ──
// 草稿：{ name, count(), save(): Promise<bool>, discard(), busy }；界面随 changed() 更新。
const drafts = new Map();
const draftListeners = new Set();
export function registerDraft(key, draft) { drafts.set(key, draft); changed(); }
export const onDraft = (listener) => draftListeners.add(listener);
export function changed() { for (const listener of draftListeners) listener(); }
export const draft = (key) => drafts.get(key);

/** 处理指定草稿；返回是否可以继续。 */
export async function guard(keys, next) {
  for (const key of keys) {
    const item = drafts.get(key);
    if (!item?.count()) continue;
    const answer = await askDraft(item.name, next);
    if (!answer) return false;
    if (answer === "discard") item.discard();
    else if (!await item.save()) return false;
  }
  return true;
}

window.addEventListener("beforeunload", (event) => {
  if ([...drafts.values()].some((item) => item.count())) event.preventDefault();
});

export async function setScope(next) {
  if ((next?.id ?? null) === scopeId()) return true;
  if (!await guard(["config"], "切换群")) return false;
  scope.current = next;
  for (const listener of listeners) listener(next);
  return true;
}

/** 恢复或导入数据库后：旧群编号不再可靠，放弃全部草稿并回到“未选群”。 */
export function resetScope() {
  for (const item of drafts.values()) item.discard();
  scope.current = null;
  for (const listener of listeners) listener(null);
}

/** 群改名或配置变化后刷新当前群的显示信息。 */
export async function refreshScope() {
  if (!scope.current) return;
  const id = scope.current.id;
  const { items } = await get("scopes", { scope_id: id, limit: 1 });
  if (scopeId() === id && items[0]) Object.assign(scope.current, items[0]);
}

// ── 群选择器：服务端搜索，群再多也能找到 ──
/** emptyLabel 为空时必须选择具体的群。 */
export function scopePicker(emptyLabel) {
  const latest = createLatest();
  const list = h("div", { class: "picker-list", role: "listbox", "aria-label": "群" });
  const search = h("input", { type: "search", placeholder: "搜索群名、群号或机器人号", "aria-label": "搜索群" });
  const note = h("p", { class: "hint" });
  const panel = h("div", { class: "picker", popover: "auto" }, search, list, note);
  const trigger = h("button", { class: "scope-trigger", "aria-haspopup": "listbox", "aria-expanded": false });
  let openedAt = 0;
  const root = h("div", { class: "scope-picker" }, trigger, panel);
  const paint = () => put(trigger, 
    h("span", { class: "scope-name" }, scope.current ? groupName(scope.current) : emptyLabel || "选择群"),
    scope.current && h("small", {}, `机器人 ${scope.current.self_id}`), h("span", { class: "caret", "aria-hidden": "true" }, "▾"));
  const choose = async (item) => { panel.hidePopover(); await setScope(item); trigger.focus(); };
  const row = (item, title, sub) => h("button", { class: "picker-item", role: "option", "aria-selected": (item?.id ?? null) === scopeId(), onclick: () => choose(item) }, h("strong", {}, title), h("small", {}, sub));
  const load = async () => {
    const query = search.value.trim();
    put(list, loading());
    try {
      const page = await latest(get("scopes", { q: query, limit: 50 }));
      if (page === STALE) return;
      put(list, ...(emptyLabel && !query ? [row(null, emptyLabel, emptyLabel.includes("配置") ? "没有单独设置的群都使用它" : "合计所有群")] : []),
        ...page.items.map((item) => row(item, groupName(item), `机器人 ${item.self_id}`)));
      note.textContent = page.total > page.items.length ? `共 ${page.total} 个群，继续输入可缩小范围。` : page.total ? "" : query ? "没有匹配的群。" : "还没有群。机器人在群里收到第一条消息后会出现在这里。";
    } catch (error) { if (error) put(list, loadFailed(error, load)); }
  };
  const input = debounce(load, 200);
  search.addEventListener("input", () => { latest.cancel(); input(); });
  panel.addEventListener("keydown", (event) => {
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    const items = [search, ...list.querySelectorAll("button.picker-item")];
    const index = items.indexOf(document.activeElement) + (event.key === "ArrowDown" ? 1 : -1);
    items[(index + items.length) % items.length].focus();
  });
  trigger.addEventListener("click", () => {
    if (panel.matches(":popover-open")) { panel.hidePopover(); return; }
    const box = trigger.getBoundingClientRect();
    const width = Math.min(340, innerWidth - 24);
    Object.assign(panel.style, { width: `${width}px`, left: `${Math.max(12, Math.min(box.left, innerWidth - width - 12))}px`, top: `${box.bottom + 6}px`, maxHeight: `${Math.max(220, innerHeight - box.bottom - 24)}px` });
    openedAt = box.top;
    panel.showPopover();
    search.value = "";
    search.focus();
    load();
  });
  panel.addEventListener("toggle", (event) => trigger.setAttribute("aria-expanded", String(event.newState === "open")));
  // 页面滚动时列表不再贴着按钮，直接收起。
  window.addEventListener("scroll", () => {
    if (panel.matches(":popover-open") && Math.abs(trigger.getBoundingClientRect().top - openedAt) > 4) panel.hidePopover();
  }, true);
  listeners.add(paint);
  root.paint = paint;
  paint();
  return root;
}

/** 需要先选群的模块在没有选群时显示的内容。 */
export function needScope(text) {
  return h("div", { class: "card card-pad empty-state" }, h("h3", {}, "先选择一个群"), h("p", { class: "muted" }, text),
    button("选择群", () => document.querySelector(".panel:not([hidden]) .scope-trigger")?.click(), { class: "btn btn-primary" }));
}
