// 回复设置：逐条编辑群里看到的文案。每条可有多个预设，发送时随机选一条；与玩法设置共用一份草稿。
import { post } from "../core/api.js";
import { onDraft, scopePicker } from "../core/context.js";
import { button, debounce, h, loadFailed, loading, put, sectionHead, select } from "../core/dom.js";
import { at, config, draftPayload, isLocal, isModified, loadConfig, onConfig, onEdit, resetValue, scoped, setInvalid, setValue, undo, value } from "../core/config.js";
import { configField } from "../core/form.js";
import { busyButton, toast } from "../core/motion.js";
import { confirmAction } from "../core/plans.js";

const MAX_VARIANTS = 20;
const MAX_LENGTH = 1000;
const SAMPLE = {
  name: "示例角色", names: "示例角色", subject_name: "示例角色", actor_name: "小明", owner_name: "小红", sender_name: "小明", recipient_name: "小红",
  target_name: "示例群友", group_name: "示例群", 群名: "示例群", reset_at: "明天 00:00", days: "7", accept_keyword: "接受赠送", invite_id: "A1B2", invite_ids: "A1B2",
  role: "老婆", action: "抢夺", feature: "抢夺", hint: "", pity_bonus: "", reason: "这是你自己", candidates: "长离、今汐", remaining_seconds: "42", limit: "20", count: "3", pages: "2", page: "1",
  title: "老婆列表", lines: "1. 小明：示例角色", details: "小明与小红的关系", owner_id: "10001", forward_score: "12", reverse_score: "8", score: "12", active_days: "5", messages: "86", successes: "2", times: "4",
};
const OPTION_META = {
  enabled: { kind: "bool", label: "发送这条回复" },
  quote: { kind: "enum", label: "引用触发消息", options: [["default", "跟随默认"], ["on", "引用"], ["off", "不引用"]] },
  llm: { kind: "bool", label: "由 AI 生成文案", hint: "生成失败、超时或达到上限时改发上面的预设" },
  llm_prompt: { kind: "text", label: "给 AI 的补充要求", max_length: 500 },
};
const PARTS = ["text", "alternatives", ...Object.keys(OPTION_META)];

const state = { selected: "", variant: 0, query: "", category: "", modified: false, folded: false, checked: new Set(), bulk: false };
let host;
let list;
let editor;
let preview;
let tools;
let workspace;
let textarea;

const entries = () => ["results", "errors", "notifications", "titles"].flatMap((section) => Object.entries(config.schema.messages[section]).map(([key, meta]) => ({ path: `messages.${section}.${key}`, section, ...meta })));
const isTitle = (path) => path.startsWith("messages.titles.");
const leaves = (path) => (isTitle(path) ? [path] : PARTS.map((part) => `${path}.${part}`).filter((leaf) => value(leaf) !== undefined));
const textPath = (path) => (isTitle(path) ? path : `${path}.text`);
const drafted = (path) => config.invalid.get(path)?.raw ?? value(path);
const texts = (path) => (isTitle(path) ? [drafted(path)] : [drafted(`${path}.text`), ...drafted(`${path}.alternatives`)]);
const sent = (path) => isTitle(path) || value(`${path}.enabled`);

/** 按服务端给出的变量规则拆分模板；写错时抛出说明。 */
export function templateParts(text, fields) {
  if (Array.from(text).length > MAX_LENGTH) throw new Error(`最多 ${MAX_LENGTH} 个字。`);
  if (!text.trim()) return [];
  // 内部图片标记与控制字符会破坏消息拼接。
  if (text.includes("image") || /[\x00-\x09\x0b-\x1f]/.test(text)) throw new Error("含有不能使用的控制字符。");
  const parts = [];
  const used = new Set();
  let position = 0;
  for (const match of text.matchAll(/{{|}}|{([^{}]*)}|[{}]/g)) {
    if (match.index > position) parts.push({ text: text.slice(position, match.index) });
    if (match[0] === "{{" || match[0] === "}}") parts.push({ text: match[0][0] });
    else if (match[1] !== undefined && fields.allowed.includes(match[1])) { used.add(match[1]); parts.push({ variable: match[1] }); }
    else throw new Error(match[1] === undefined ? "大括号没有成对。要显示大括号本身，请写成 {{ 或 }}。" : `没有 {${match[1]}} 这个变量。`);
    position = match.index + match[0].length;
  }
  if (position < text.length) parts.push({ text: text.slice(position) });
  const missing = fields.required.filter((name) => !used.has(name));
  if (missing.length && !(fields.image && used.has("image"))) throw new Error(`必须包含 ${missing.map((name) => `{${name}}`).join("、")}。`);
  return parts;
}

// ── 目录 ──
const customized = (path) => leaves(path).some((leaf) => JSON.stringify(value(leaf)) !== JSON.stringify(at(config.schema.message_defaults, leaf.slice(9))));

function visible() {
  const query = state.query.toLowerCase();
  // 搜索、选了分类或只看改过的时，不再收起少见的条目，避免找不到。
  const all = state.folded || query || state.category || state.modified;
  return entries().filter((item) => (all || !item.folded || item.path === state.selected)
    && (!state.category || item.category === state.category) && (!state.modified || customized(item.path))
    && (!query || `${item.label} ${item.category} ${texts(item.path).join(" ")}`.toLowerCase().includes(query)))
    .sort((left, right) => config.schema.messages.categories.indexOf(left.category) - config.schema.messages.categories.indexOf(right.category));
}

function renderList() {
  const items = visible();
  let category = "";
  const rows = items.flatMap((item) => {
    const usage = config.view.message_usage?.[item.path];
    const notes = [!sent(item.path) && "已关闭", customized(item.path) && "已改", usage && `近 7 天约 ${usage} 次`].filter(Boolean).join(" · ");
    const row = h("div", { class: "template-row" },
      state.bulk && !isTitle(item.path) && h("input", { type: "checkbox", checked: state.checked.has(item.path), "aria-label": `选择${item.label}`, onchange: (event) => { if (event.target.checked) state.checked.add(item.path); else state.checked.delete(item.path); renderTools(); } }),
      h("button", { class: `template-item${leaves(item.path).some(isModified) ? " modified" : ""}`, "aria-pressed": String(item.path === state.selected), onclick: () => choose(item.path) }, h("strong", {}, item.label), notes && h("small", {}, notes)));
    if (item.category === category) return [row];
    category = item.category;
    return [h("h4", { class: "template-category" }, category), row];
  });
  const hidden = entries().length - items.length;
  put(list, ...rows, rows.length ? "" : h("p", { class: "muted" }, "没有匹配的回复。"), h("p", { class: "hint" }, `显示 ${items.length} 条${hidden ? `，另有 ${hidden} 条未显示` : ""}`));
}

function renderTools() {
  if (!state.bulk) { put(tools, button("批量调整", () => { state.bulk = true; renderTools(); renderList(); }, { class: "link-btn" })); return; }
  const apply = (leaf, next) => () => {
    for (const path of state.checked) if (value(`${path}.${leaf}`) !== undefined) setValue(`${path}.${leaf}`, next);
    toast(`已改 ${state.checked.size} 条的草稿，保存后生效。`);
    renderEditor();
  };
  const none = !state.checked.size;
  const act = (text, work) => button(text, work, { disabled: none });
  put(tools, h("div", { class: "reply-bulk" }, h("p", { class: "hint" }, `已选 ${state.checked.size} 条`),
    h("div", { class: "actions" }, button("全选显示的", () => { for (const item of visible()) if (!isTitle(item.path)) state.checked.add(item.path); renderTools(); renderList(); }), act("开启", apply("enabled", true)), act("关闭", apply("enabled", false)),
      act("引用", apply("quote", "on")), act("不引用", apply("quote", "off")), act("引用跟随默认", apply("quote", "default")),
      button("完成", () => { state.bulk = false; state.checked.clear(); renderTools(); renderList(); }))));
}

// ── 编辑 ──
function choose(path) {
  state.selected = path;
  state.variant = 0;
  workspace.dataset.directory = "false";
  renderList();
  renderEditor();
}

function writeText(path, index, text) {
  const target = index ? `${path}.alternatives` : textPath(path);
  const next = index ? drafted(target).map((item, position) => (position === index - 1 ? text : item)) : text;
  try {
    for (const item of index ? next : [text]) templateParts(item, config.schema.template_fields[path]);
    setValue(target, next);
  } catch (error) { setInvalid(target, next, error.message); }
}

function setAlternatives(path, next) {
  setValue(`${path}.alternatives`, next);
  renderEditor();
}

function variantTabs(path, all) {
  const remove = state.variant > 0 && h("button", { class: "variant-tab variant-remove", "aria-label": `删除第 ${state.variant + 1} 条预设`, onclick: () => { const index = state.variant; state.variant -= 1; setAlternatives(path, drafted(`${path}.alternatives`).filter((_, position) => position !== index - 1)); } }, "×");
  return h("div", { class: "variant-tabs", role: "group", "aria-label": "多条预设" }, remove, all.length > 1 && all.map((_, index) => h("button", { class: "variant-tab", "aria-pressed": String(index === state.variant), "aria-label": `第 ${index + 1} 条预设`, onclick: () => { state.variant = index; renderEditor(); } }, index + 1)),
    h("button", { class: "variant-tab", disabled: all.length > MAX_VARIANTS, title: "再加一条预设，发送时随机选一条", "aria-label": "添加预设", onclick: () => { state.variant = all.length; setAlternatives(path, [...drafted(`${path}.alternatives`), ""]); textarea.focus(); } }, "+"));
}

function renderEditor() {
  const path = state.selected;
  const meta = entries().find((item) => item.path === path);
  if (!meta) return;
  const fields = config.schema.template_fields[path];
  const all = texts(path);
  state.variant = Math.min(state.variant, all.length - 1);
  textarea = h("textarea", { value: all[state.variant], rows: 6, "aria-label": `${meta.label}的文案`, oninput: () => { writeText(path, state.variant, textarea.value); renderPreview(); } });
  const insert = (name) => () => {
    textarea.setRangeText(`{${name}}`, textarea.selectionStart, textarea.selectionEnd, "end");
    textarea.focus();
    textarea.dispatchEvent(new Event("input"));
  };
  const variables = (fields?.allowed || []).map((name) => h("button", { class: "variable-button", title: `插入 {${name}}`, onclick: insert(name) }, `${fields.descriptions?.[name] || name}${fields.required.includes(name) ? "（必填）" : ""}`));
  const options = isTitle(path) ? [] : Object.keys(OPTION_META).filter((part) => value(`${path}.${part}`) !== undefined).map((part) => configField(`${path}.${part}`, { metaOverride: OPTION_META[part] }));
  const parts = leaves(path);
  const local = scoped() && parts.some(isLocal);
  const reset = () => { for (const leaf of leaves(path)) resetValue(leaf); state.variant = 0; renderEditor(); };
  put(editor, 
    h("div", { class: "card-title" }, h("div", {}, h("h3", {}, meta.label), meta.scene && h("p", {}, meta.scene)), !isTitle(path) && variantTabs(path, all), button("全部回复", () => { workspace.dataset.directory = "true"; }, { class: "btn btn-ghost btn-sm reply-directory-toggle" })),
    textarea, h("p", { class: "config-error", role: "alert", data: { error: "" } }), h("p", { class: "hint", data: { count: "" } }),
    variables.length > 0 && h("div", {}, h("h4", {}, "插入变量"), h("div", { class: "variable-buttons" }, variables)),
    options.length > 0 && h("div", { class: "config-rows reply-options" }, options),
    parts.some((leaf) => leaf.endsWith(".llm")) && tryBox(path),
    h("div", { class: "field-source" }, h("span", {}, scoped() ? (local ? "这条回复有本群单独设置。" : "这条回复跟随全局。") : customized(path) ? "与默认文案不同。" : "正在使用默认文案。"),
      parts.some(isModified) && button("撤销改动", () => { for (const leaf of leaves(path)) undo(leaf); state.variant = 0; renderEditor(); }, { class: "link-btn" }),
      (scoped() ? local : customized(path)) && button(scoped() ? "整条改为跟随全局" : "恢复默认文案", reset, { class: "link-btn" })));
  renderPreview();
}

function tryBox(path) {
  const result = h("p", { class: "hint", role: "status" }, "用草稿和示例人物生成，结果只显示在这里，不会发到群里。");
  const run = button("试生成一条", async () => {
    if (config.invalid.size) { toast("还有填写错误的项，请先改正。", "bad"); return; }
    if (!await confirmAction("会实际调用一次模型，可能产生费用。", { title: "试生成一条", confirmLabel: "生成" })) return;
    try { result.textContent = `生成结果：${(await busyButton(run, "生成中…", () => post("config/llm-preview", { key: path.split(".").at(-1), ...draftPayload() }))).text}`; }
    catch (error) { result.textContent = error.message || "生成失败，群里会改发预设文案。"; }
  });
  return h("div", { class: "llm-preview" }, run, result);
}

// ── 预览 ──
function renderPreview() {
  const path = state.selected;
  const all = texts(path);
  const text = all[state.variant];
  const bubble = h("div", { class: "chat-bubble" });
  let problem = "";
  try {
    const parts = templateParts(text, config.schema.template_fields[path] || { allowed: [], required: [] });
    if (!sent(path)) bubble.append("这条回复已关闭，不会发送。");
    else if (!text.trim()) bubble.append(isTitle(path) ? "留空时不显示这个标题。" : all.some((item) => item.trim()) ? "这一条留空，不参与随机。" : "留空时不会发送消息。");
    else {
      const quote = value(`${path}.quote`);
      if (quote === "on" || (quote === "default" && value("render.quote_default"))) bubble.append(h("blockquote", {}, "小明：今日老婆"));
      for (const part of parts) bubble.append(part.variable === "image" ? h("div", { class: "preview-image" }, "角色图片") : part.text ?? SAMPLE[part.variable] ?? `示例${part.variable}`);
    }
  } catch (error) { problem = error.message; bubble.append("改正文案后显示预览。"); }
  put(preview, h("h3", {}, "预览"), h("p", { class: "hint" }, leaves(path).some(isModified) ? "按未保存的草稿显示。" : "按已保存的文案显示。"),
    h("div", { class: "chat-preview" }, h("div", { class: "chat-user" }, "小明发来一条指令"), bubble),
    h("p", { class: "side-note" }, "人物与角色是示例。", value(`${path}.llm`) ? "开启 AI 后，实际文案由模型改写。" : ""));
  const error = editor.querySelector("[data-error]");
  error.textContent = problem;
  error.hidden = !problem;
  textarea.setAttribute("aria-invalid", String(Boolean(problem)));
  editor.querySelector("[data-count]").textContent = `${Array.from(text).length} / ${MAX_LENGTH} 字${all.length > 1 ? ` · 共 ${all.length} 条预设，发送时随机选一条` : ""}`;
}

function render() {
  const all = entries();
  if (!all.some((item) => item.path === state.selected)) state.selected = all[0].path;
  renderTools();
  renderList();
  renderEditor();
}

async function open() {
  if (!config.view) put(list, loading());
  try { if (await loadConfig()) render(); }
  catch (error) { put(list, loadFailed(error, open)); }
}

export default {
  async mount(element) {
    host = element;
    list = h("div", { class: "template-list" });
    tools = h("div");
    editor = h("section", { class: "card card-pad reply-editor" });
    preview = h("div", { class: "card side-card" });
    const search = h("input", { type: "search", placeholder: "名称或文案", "aria-label": "搜索回复", oninput: debounce(() => { state.query = search.value.trim(); renderList(); }, 150) });
    const category = select([["", "全部分类"]], "", (next) => { state.category = next; renderList(); }, { "aria-label": "按分类筛选" });
    const toggle = (key, text) => h("label", {}, h("input", { type: "checkbox", onchange: (event) => { state[key] = event.target.checked; renderList(); } }), text);
    const directory = h("section", { class: "card template-directory" }, search, category, h("div", { class: "template-filters" }, toggle("modified", "只看改过的"), toggle("folded", "显示少见的")), tools, list,
      button("返回编辑", () => { workspace.dataset.directory = "false"; }, { class: "btn btn-ghost btn-sm reply-directory-back" }));
    const controls = h("fieldset", { class: "control-group reply-edit-area" }, editor);
    workspace = h("div", { class: "replies-workspace" }, directory, controls);
    host.append(...sectionHead("回复设置", scopePicker("全局默认配置")), h("div", { class: "layout" }, h("div", { class: "main" }, workspace), h("aside", { class: "side" }, preview)));
    onConfig(() => { if (!host.hidden && config.view) render(); });
    let frame = 0;
    onEdit(() => {
      if (host.hidden) return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        for (const row of editor.querySelectorAll(".config-field")) row.refresh();
        renderList();
        renderPreview();
      });
    });
    onDraft(() => { controls.disabled = Boolean(config.locked); });
    await loadConfig();
    for (const name of config.schema.messages.categories) category.add(new Option(name, name));
  },
  async show(params) {
    await open();
    if (params?.path) choose(params.path);
  },
  scopeChanged: open,
  refresh: async () => { await loadConfig(true); render(); },
};
