// 玩法设置：按声明渲染配置项。默认只显示常用项；可按分组、关键字、是否单独设置或修改过筛选。
import { get, post } from "../core/api.js";
import { onDraft, scope, scopePicker } from "../core/context.js";
import { button, card, debounce, h, loadFailed, loading, put, sectionHead, select } from "../core/dom.js";
import { baseValue, config, draftPayload, isGlobalOnly, isLocal, isModified, label, loadConfig, modifiedPaths, onConfig, onEdit, savedValue, scoped, setValue, shown, value } from "../core/config.js";
import { configField, fieldRows, pickers, syncFields } from "../core/form.js";
import { busyButton, flash, toast } from "../core/motion.js";

const MODES = ["wife", "husband", "member"];
// 三种玩法并排比较的行；只有群友有强娶，单独成组。
const MODE_GROUPS = [
  ["开关与名额", ["enabled", "pool_ids", "capacity"]],
  ["指定角色", ["designated_limit", "designated_unique"]],
  ["抢夺", ["steal_enabled", "steal_probability", "steal_attempt_limit", "steal_cooldown_seconds", "stolen_limit", "steal_intimacy_bonus", "steal_probability_max"]],
  ["赠送", ["gift_enabled", "gift_mode", "gift_timeout_seconds"]],
  ["离婚与踹群友", ["divorce_enabled", "divorce_limit"]],
];
const FORCE = ["force_limit", "force_probability", "force_intimacy_bonus", "force_probability_max", "force_pity_step"].map((key) => `modes.member.${key}`);
const COMMON_MODE = ["enabled", "pool_ids", "capacity", "steal_enabled", "steal_probability", "steal_attempt_limit", "steal_cooldown_seconds", "designated_limit"];
const COMMON = ["modes.member.force_limit", "modes.member.force_probability", "reset.time", "commands.cooldown_seconds", "render.mode"];
// 这些项在别处有专门的编辑方式，不在这里重复列出。
const ELSEWHERE = /^(schema_version$|access\.groups\.|batch_import\.|commands\.keywords$|messages(\.|$))/;

let openModule;
let body;
let side;
let host;
let tabs;
let search;
let filter;
let tab = "common";
let mobileMode = "wife";
let llmOptions = null;

const listed = () => [...config.fields.keys()].filter((path) => !ELSEWHERE.test(path) && (!scoped() || !isGlobalOnly(path)));
const sectionTabs = () => [["common", "常用"], ...Object.entries(config.schema.sections).filter(([key]) => key !== "messages" && !(key === "system" && scoped()))];

// ── 三种玩法并排 ──
function matrix(keys) {
  const rows = keys.map((key) => {
    const paths = MODES.map((mode) => `modes.${mode}.${key}`).filter((path) => config.fields.has(path));
    const meta = config.fields.get(paths[0]);
    const align = button("三列改为相同", () => {
      const source = value(paths[0]);
      for (const path of paths.slice(1)) setValue(path, structuredClone(source));
    }, { class: "link-btn", title: "用第一列的值覆盖其他列" });
    const row = h("tr", { data: { key } }, h("th", { scope: "row" }, meta.label, meta.hint && h("small", {}, meta.hint), key !== "pool_ids" && align),
      MODES.map((mode) => { const path = `modes.${mode}.${key}`; return h("td", { data: { mode } }, config.fields.has(path) ? configField(path, { compact: true }) : h("span", { class: "matrix-none" }, "不适用")); }));
    row.sync = () => {
      const cells = [...row.querySelectorAll(".config-field")];
      row.hidden = cells.length > 0 && cells.every((cell) => cell.hidden);
      align.hidden = paths.every((path) => JSON.stringify(value(path)) === JSON.stringify(value(paths[0])));
    };
    return row;
  });
  return h("div", { class: "matrix-scroll" }, h("table", { class: "setting-matrix" },
    h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "设置"), MODES.map((mode) => h("th", { scope: "col", data: { mode } }, config.schema.modes[mode])))), h("tbody", {}, rows)));
}

function modeSwitcher() {
  const node = h("div", { class: "segmented mode-switcher", role: "group", "aria-label": "玩法" });
  const paint = () => {
    body.dataset.mode = mobileMode;
    put(node, ...MODES.map((mode) => h("button", { "aria-pressed": String(mode === mobileMode), onclick: () => { mobileMode = mode; paint(); } }, config.schema.modes[mode])));
  };
  paint();
  return node;
}

function modeSections() {
  return [modeSwitcher(), ...MODE_GROUPS.map(([title, keys]) => {
    const usual = keys.filter((key) => !config.fields.get(`modes.member.${key}`)?.advanced && !config.fields.get(`modes.wife.${key}`)?.advanced);
    const more = keys.filter((key) => !usual.includes(key));
    return card(title, null, h("div", { data: { fieldGroup: "" } }, matrix(usual),
      more.length > 0 && h("details", { class: "config-sub", open: more.some((key) => MODES.some((mode) => isModified(`modes.${mode}.${key}`))) }, h("summary", {}, `更多设置（${more.length} 项）`), matrix(more))));
  }), card("强娶群友", null, fieldRows(FORCE))];
}

// ── 其他分组 ──
function sectionCards(section) {
  if (section === "modes") return modeSections();
  const paths = listed().filter((path) => config.fields.get(path).section === section);
  const title = config.schema.sections[section];
  if (section === "commands") {
    return [card("使用方式", null, fieldRows(paths)), card("指令关键词", "每行一个，留空不行；与其他指令重复时会提示",
      h("div", { class: "config-rows" }, Object.entries(config.schema.actions).map(([action, name]) => configField(`commands.keywords.${action}`, { name, metaOverride: { kind: "text_list", label: name } }))))];
  }
  if (section === "display") {
    const render = paths.filter((path) => path.startsWith("render."));
    return [card("回复形式", null, fieldRows(render)), previewCard(), card("列表与排行", null, fieldRows(paths.filter((path) => !render.includes(path))))];
  }
  if (section === "stats") {
    return [card("亲密度与活跃度", null, fieldRows(paths.filter((path) => path.startsWith("statistics.")))), card("抽群友的概率", null, fieldRows(paths.filter((path) => path.startsWith("weights."))))];
  }
  if (section === "ai") return aiCards(paths);
  if (section === "basic") return [card(title, null, fieldRows(paths)), h("p", { class: "hint" }, "群准入名单在“群”模块里管理。", button("前往", () => openModule("groups"), { class: "link-btn" }))];
  return [card(title, "只能在全局配置里修改", fieldRows(paths))];
}

function aiCards(paths) {
  const group = (prefix) => paths.filter((path) => path.startsWith(prefix));
  const prompt = llmOptions?.reply_system_prompt;
  return [
    llmOptions && !llmOptions.available && h("p", { class: "notice" }, "还没有连接到 AstrBot 的模型服务，现在只能修改设置。"),
    card("模型与人格", "AI 文案与好感度评估共用", fieldRows(group("llm."))),
    card("AI 文案", "在“回复”模块里逐条开启，生成失败时改发预设文案", [fieldRows(group("llm_replies.")),
      prompt && h("details", { class: "config-sub" }, h("summary", {}, "查看内置的文案提示词"), h("pre", { class: "query-result" }, prompt), button("填入后修改", () => setValue("llm_replies.system_prompt", prompt)))]),
    card("聊天中查询", "用户直接向机器人提问时，由聊天模型查询后回答", fieldRows(group("llm_tool."))),
    card("AI 好感度评估", "由模型判断群聊里两人的态度，少量增减亲密度", fieldRows(group("sentiment."))),
  ].filter(Boolean);
}

/** 用当前草稿渲染一次“姻缘帮助”，对比卡片与纯文本。 */
function previewCard() {
  const output = h("div", { class: "render-preview-grid", "aria-live": "polite" });
  const run = button("生成预览", async () => {
    const draft = modifiedPaths().length > 0;
    try {
      const result = await busyButton(run, "渲染中…", () => post("config/render-preview", draftPayload()));
      put(output, h("p", { class: "hint full" }, draft ? "按未保存的草稿渲染。" : "按已保存的配置渲染。"),
        h("figure", {}, h("figcaption", {}, "卡片"), result.image ? h("img", { src: result.image, alt: "姻缘帮助卡片" }) : h("p", { class: "muted" }, result.image_error)),
        h("figure", {}, h("figcaption", {}, "纯文本"), h("pre", { class: "query-result" }, result.text)));
    } catch (error) { put(output, h("p", { class: "notice full", role: "alert" }, error.message)); }
  });
  return card("预览", "以“姻缘帮助”为例", output, run);
}

function commonCards() {
  return [modeSwitcher(), card("玩法", "其余设置在“玩法”分组里", h("div", { data: { fieldGroup: "" } }, matrix(COMMON_MODE))), card("强娶、重置与冷却", null, fieldRows(COMMON))];
}

/** 搜索与筛选结果：按分组平铺，名称带上玩法以便区分。 */
function flatCards(paths) {
  if (!paths.length) return [h("p", { class: "muted empty-line" }, search.value.trim() ? "没有匹配的设置。" : filter.value === "local" ? "这个群没有单独设置。" : "没有未保存的改动。")];
  return Object.entries(config.schema.sections).map(([key, title]) => {
    const items = paths.filter((path) => sectionOf(path) === key);
    return items.length ? card(title, null, h("div", { class: "config-rows" }, items.map((path) => (path.startsWith("commands.keywords.")
      ? configField(path, { name: label(path), metaOverride: { kind: "text_list", label: label(path) } }) : configField(path, { name: label(path) }))))) : "";
  });
}
const sectionOf = (path) => (path.startsWith("commands.keywords.") ? "commands" : config.fields.get(path).section);
const allPaths = () => [...listed(), ...Object.keys(config.schema.actions).map((action) => `commands.keywords.${action}`)];

function matches(words) {
  return allPaths().filter((path) => {
    const meta = config.fields.get(path);
    const text = `${label(path)} ${meta?.hint || ""} ${config.schema.sections[sectionOf(path)]} ${path.startsWith("commands.keywords.") ? value(path).join(" ") : ""}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
}

function render() {
  const words = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const mode = filter.value;
  const flat = words.length > 0 || mode !== "all";
  if (!sectionTabs().some(([key]) => key === tab)) tab = "common";
  tabs.hidden = flat;
  put(tabs, ...sectionTabs().map(([key, name]) => {
    const dirty = modifiedPaths().some((path) => !path.startsWith("messages.") && sectionOf(path) === key);
    return h("button", { role: "tab", class: dirty ? "modified" : "", "aria-selected": String(key === tab), data: { tab: key }, onclick: () => { tab = key; render(); } }, name);
  }));
  let cards;
  if (flat) {
    const paths = words.length ? matches(words) : allPaths();
    cards = flatCards(paths.filter((path) => mode === "all" || (mode === "local" ? isLocal(path) : isModified(path))));
  } else if (tab === "common") cards = commonCards();
  else cards = sectionCards(tab);
  // 模型与人格列表来自宿主，第一次用到时才读取。
  if (!llmOptions && (tab === "ai" || flat)) loadOptions();
  put(body, ...cards);
  sync();
}

async function loadOptions() {
  try { llmOptions = await get("config/llm-options"); } catch (error) { toast(error.message, "bad"); return; }
  pickers.providers = () => llmOptions.providers.map((item) => (typeof item === "string" ? [item, item] : [item.id, item.name || item.id]));
  pickers.personas = () => llmOptions.personas.map((item) => (typeof item === "string" ? item : item.id || item.name));
  if (tab === "ai") render();
}

function sync() {
  syncFields(body);
  for (const row of body.querySelectorAll(".setting-matrix tr[data-key]")) row.sync();
  renderSide();
}

// ── 右侧：本次改动与规则说明 ──
function renderSide() {
  const paths = modifiedPaths();
  const replies = paths.filter((path) => path.startsWith("messages."));
  const rows = paths.filter((path) => !path.startsWith("messages.")).map((path) => h("li", {}, h("button", { onclick: () => reveal(path) },
    h("span", { class: "name" }, label(path)), h("span", { class: "values" }, h("del", {}, shown(path, savedValue(path))), h("ins", {}, config.invalid.has(path) ? "填写有误" : shown(path, config.resets.has(path) ? baseValue(path) : value(path)))))));
  put(side, h("div", { class: "card side-card" },
    h("h3", {}, scope.current ? "群配置" : "全局配置"),
    h("p", { class: "muted" }, scope.current ? "只影响这个群。没有单独设置的项跟随全局。" : "所有没有单独设置的群都使用它。保存前会列出受影响的群。"),
    h("div", { class: "divider" }), h("h4", {}, "未保存的改动"),
    rows.length || replies.length ? h("ul", { class: "diff" }, rows, replies.length > 0 && h("li", {}, h("button", { onclick: () => openModule("replies") }, h("span", { class: "name" }, `${replies.length} 项回复文案`), h("span", { class: "values" }, "查看")))) : h("p", { class: "muted" }, "没有。"),
    h("div", { class: "divider" }), h("h4", {}, "按现在的设置，每人每天"), h("ul", { class: "rule-help" }, MODES.map(ruleLine)),
    h("p", { class: "side-note" }, "抽取、指定、抢夺和赠送得到的关系共用持有上限；次数填 0 表示不限，指定和强娶填 0 表示关闭。")));
}

function ruleLine(mode) {
  const read = (key) => value(`modes.${mode}.${key}`);
  const name = config.schema.modes[mode];
  if (!read("enabled")) return h("li", {}, `${name}：已关闭`);
  const percent = (number) => `${+(number * 100).toFixed(2)}%`;
  const parts = [`最多同时持有 ${read("capacity")} 段`];
  if (mode !== "member") parts.push(read("designated_limit") ? `可指定 ${read("designated_limit")} 次` : "不能指定");
  else parts.push(read("force_limit") ? `可强娶 ${read("force_limit")} 次，成功率 ${percent(read("force_probability"))}` : "不能强娶");
  if (read("steal_enabled")) parts.push(`${read("steal_attempt_limit") ? `抢夺 ${read("steal_attempt_limit")} 次` : "抢夺不限次数"}，成功率 ${percent(read("steal_probability"))}`);
  else parts.push("不能抢夺");
  return h("li", {}, `${name}：${parts.join("；")}。`);
}

/** 跳到某一项：清空筛选、打开所在分组并定位。 */
function reveal(path) {
  search.value = "";
  filter.value = "all";
  tab = sectionOf(path);
  const [, mode] = path.split(".");
  if (tab === "modes" && MODES.includes(mode)) mobileMode = mode;
  render();
  const row = body.querySelector(`.config-field[data-path="${CSS.escape(path)}"]`);
  if (!row) return;
  row.closest("details")?.setAttribute("open", "");
  row.scrollIntoView({ block: "center" });
  flash(row);
  row.querySelector("input,select,textarea")?.focus({ preventScroll: true });
}

async function open() {
  put(body, loading());
  try {
    const [loaded, pools] = await Promise.all([loadConfig(), get("catalog/pools")]);
    pickers.pools = (mode) => pools.filter((pool) => pool.mode === mode).map((pool) => [pool.id, `${pool.name}（${pool.character_count} 个角色）`]);
    if (loaded) render();
  } catch (error) { put(body, loadFailed(error, open)); }
}

export default {
  mount(element, context) {
    host = element;
    openModule = context.openModule;
    body = h("div", { class: "config-sections" });
    side = h("aside", { class: "side" });
    tabs = h("div", { class: "anchors", role: "tablist", "aria-label": "设置分组" });
    search = h("input", { type: "search", placeholder: "查找设置，例如：冷却、抢夺", "aria-label": "查找设置", oninput: debounce(() => render(), 150) });
    filter = select([["all", "全部设置"], ["local", "只看本群单独设置"], ["modified", "只看未保存的改动"]], "all", () => render(), { "aria-label": "筛选设置" });
    const controls = h("fieldset", { class: "control-group" }, body);
    host.append(...sectionHead("玩法设置", scopePicker("全局默认配置")),
      h("div", { class: "config-toolbar" }, h("div", { class: "inline-field grow" }, search), filter), tabs,
      h("div", { class: "layout" }, h("div", { class: "main" }, controls), side));
    onConfig(() => { if (!host.hidden && config.view) render(); });
    // 同一帧内的多次修改只刷新一次。
    let frame = 0;
    onEdit(() => { if (!host.hidden) { cancelAnimationFrame(frame); frame = requestAnimationFrame(sync); } });
    onDraft(() => { controls.disabled = Boolean(config.locked); });
  },
  async show(params) {
    await open();
    if (params?.path && config.view) reveal(params.path);
    if (params?.search) { search.focus(); search.select(); }
  },
  scopeChanged() { if (!scoped()) filter.value = "all"; return open(); },
  async refresh() { await loadConfig(true); llmOptions = null; await open(); },
};
