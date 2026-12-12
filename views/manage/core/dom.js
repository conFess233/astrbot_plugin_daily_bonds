// 建节点与格式化的小工具。服务端文本只以文本节点写入，不拼 HTML。
import { icon } from "./icons.js";

/**
 * h("button", { class: "btn", onclick: fn, data: { id: 1 } }, "文字", child, [more])
 * 布尔属性按真假增删；`icon` 在开头插入线性图标；子项为 null/false 时跳过。
 */
export function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  if (tag === "button") node.type = "button";
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null) continue;
    if (key === "class") node.className = value;
    else if (key === "data") Object.assign(node.dataset, value);
    else if (key === "icon") node.insertAdjacentHTML("afterbegin", icon(value));
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && !key.includes("-") && !["list", "form", "popover"].includes(key)) node[key] = value;
    else if (typeof value === "boolean" && !key.startsWith("aria-")) node.toggleAttribute(key, value);
    else node.setAttribute(key, String(value));
  }
  node.append(...nodes(children));
  return node;
}

const nodes = (children) => children.flat(Infinity).filter((child) => child !== null && child !== undefined && child !== false && child !== "").map((child) => (child instanceof Node ? child : document.createTextNode(String(child))));

/** 替换全部内容；与 h() 一样接受嵌套数组并跳过空值。 */
export const put = (host, ...children) => host.replaceChildren(...nodes(children));

export const button = (label, onclick, props = {}) => h("button", { class: "btn btn-ghost btn-sm", onclick, ...props }, label);
export const chip = (text, tone = "plain") => h("span", { class: `chip ${tone}` }, text);
export const option = (value, text, selected = false) => new Option(text, value, selected, selected);
export const muted = (text) => h("p", { class: "muted" }, text);

export function field(label, control, hint) {
  return h("label", { class: "field" }, h("span", {}, label), control, hint && h("small", {}, hint));
}

export function select(options, value, onchange, props = {}) {
  const node = h("select", { onchange: () => onchange?.(node.value), ...props }, options.map(([key, text]) => option(key, text, key === value)));
  return node;
}

/** 分段切换：items 为 [值, 名称]；返回元素，`.value` 取当前项。 */
export function segmented(items, value, onchange, label = "") {
  const node = h("div", { class: "segmented", role: "group", "aria-label": label || null });
  const render = () => node.replaceChildren(...items.map(([key, text]) => h("button", {
    "aria-pressed": key === value,
    onclick: () => { if (key === value) return; value = key; render(); node.querySelector('[aria-pressed="true"]').focus(); onchange(key); },
  }, text)));
  Object.defineProperty(node, "value", { get: () => value, set: (next) => { value = next; render(); } });
  render();
  return node;
}

export function sectionHead(title, ...actions) {
  return [h("div", { class: "section-head" }, h("h2", {}, title), h("div", { class: "head-actions" }, actions)), h("div", { class: "ruler", "aria-hidden": "true" })];
}

export function card(title, note, body, actions) {
  return h("section", { class: "card card-pad" },
    h("div", { class: "card-title" }, h("div", {}, h("h3", {}, title), note && h("p", {}, note)), actions && h("div", { class: "actions" }, actions)), body);
}

/** columns：[{ label, cell(row) → 文本或节点, optional }]。 */
export function table(columns, rows) {
  return h("table", { class: "data-table" },
    h("thead", {}, h("tr", {}, columns.map((column) => h("th", { scope: "col" }, column.label)))),
    h("tbody", {}, rows.map((row) => h("tr", {}, columns.map((column) => h("td", {}, column.cell(row) ?? "—"))))));
}

/** 分页条：offset 与 total 来自服务端，onmove(offset)。 */
export function pager({ offset, limit, total }, onmove) {
  const end = Math.min(offset + limit, total);
  return h("div", { class: "table-foot" },
    h("span", {}, total ? `${offset + 1}–${end} / 共 ${total} 条` : "共 0 条"),
    total > limit && h("div", { class: "pager" },
      button("上一页", () => onmove(Math.max(0, offset - limit)), { disabled: offset === 0 }),
      button("下一页", () => onmove(offset + limit), { disabled: end >= total })));
}

export function loading(text = "正在读取…") {
  return h("div", { class: "loading-block", role: "status" }, h("span", { class: "sk" }), h("span", { class: "sk" }), h("span", { class: "sr-only" }, text));
}

/** 读取失败：说明原因并提供重试，不影响页面其余部分。 */
export function loadFailed(error, retry) {
  return h("div", { class: "notice load-failed", role: "alert" }, h("p", {}, error.message || "读取失败。"), retry && button("重试", retry));
}

export function debounce(work, wait = 250) {
  let timer;
  return (...args) => { clearTimeout(timer); timer = setTimeout(() => work(...args), wait); };
}

const dateTime = new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
const fullTime = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium", hour12: false });
export const time = (seconds) => (seconds ? h("time", { dateTime: new Date(seconds * 1000).toISOString(), title: fullTime.format(seconds * 1000) }, dateTime.format(seconds * 1000)) : "—");
export const timeText = (seconds) => fullTime.format(seconds * 1000);

export function bytes(value) {
  const units = ["字节", "KiB", "MiB", "GiB"];
  let index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
  return `${index ? value.toFixed(1) : value} ${units[index]}`;
}

export const groupName = (scope) => (scope.group_name ? `${scope.group_name}（${scope.group_id}）` : `群 ${scope.group_id}`);
export const person = (name, id) => (name && name !== id ? `${name}（${id}）` : id);
