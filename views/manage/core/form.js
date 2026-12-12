// 按服务端声明渲染配置项：控件、单位、说明、显示条件、来源（跟随全局 / 本群单独设置）。
import { button, h, option, put } from "./dom.js";
import { baseValue, config, hiddenReason, isGlobalOnly, isLocal, isModified, label, resetValue, scoped, setInvalid, setLocal, setValue, shown, undo, value } from "./config.js";

const percent = (meta) => meta.unit === "%" && meta.kind === "number";
const listText = (path, items) => (path === "access.groups.ids" ? items.map((item) => `${item.self_id}/${item.group_id}`).join("\n") : items.join("\n"));

function parseList(path, raw) {
  const lines = raw.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  if (path !== "access.groups.ids") return lines;
  return lines.map((line) => {
    const match = /^(\d+)\s*\/\s*(\d+)$/.exec(line);
    if (!match) throw new Error(`“${line}”格式不对，每行写“机器人号/群号”。`);
    return { self_id: match[1], group_id: match[2] };
  });
}

function parseNumber(meta, raw) {
  const number = Number(raw);
  if (!raw.trim() || !Number.isFinite(number)) throw new Error("请填写数字。");
  const next = percent(meta) ? +(number / 100).toFixed(8) : number;
  if (meta.kind === "int" && !Number.isInteger(next)) throw new Error("请填写整数。");
  const scale = percent(meta) ? 100 : 1;
  if (meta.minimum !== undefined && next < meta.minimum) throw new Error(`不能小于 ${meta.minimum * scale}。`);
  if (meta.maximum !== undefined && next > meta.maximum) throw new Error(`不能大于 ${meta.maximum * scale}。`);
  return next;
}

// 角色池、模型、人格的可选项来自宿主或角色目录，由玩法设置模块提供。
export const pickers = { pools: () => [], providers: () => [], personas: () => [] };

function checkList(path, items, empty, ordered = false) {
  const chosen = value(path) || [];
  const known = new Set(items.map(([id]) => id));
  const rows = [...items, ...chosen.filter((id) => !known.has(id)).map((id) => [id, `${id}（已不存在）`])];
  if (!rows.length) return h("p", { class: "config-note" }, empty);
  return h("div", { class: "pool-picker" }, rows.map(([id, name]) => {
    const position = chosen.indexOf(id);
    return h("label", { class: `pool-option${known.has(id) ? "" : " pool-option-missing"}` },
      h("input", { type: "checkbox", checked: position >= 0, onchange: (event) => setValue(path, event.target.checked ? [...chosen, id] : chosen.filter((item) => item !== id)) }),
      h("span", {}, name), ordered && position >= 0 && h("small", {}, `第 ${position + 1} 个尝试`));
  }));
}

function control(path, meta, id) {
  const current = value(path);
  if (path.endsWith(".pool_ids")) return checkList(path, pickers.pools(path.split(".")[1]), "还没有这类角色池，先到“角色”模块新建。");
  if (path === "llm.provider_ids") return checkList(path, pickers.providers(), "AstrBot 中没有可用的对话模型。", true);
  if (path === "llm.persona_id") {
    const names = pickers.personas();
    const options = current && !names.includes(current) ? [current, ...names] : names;
    return h("select", { id, onchange: (event) => setValue(path, event.target.value) }, option("", "选择人格"), options.map((name) => option(name, name, name === current)));
  }
  if (meta.kind === "bool") {
    const state = h("span", { class: "toggle-state" }, current ? "开启" : "关闭");
    return h("span", { class: "toggle-control" }, h("input", { id, type: "checkbox", role: "switch", checked: current, onchange: (event) => { state.textContent = event.target.checked ? "开启" : "关闭"; setValue(path, event.target.checked); } }), state);
  }
  if (meta.options) return h("select", { id, onchange: (event) => setValue(path, event.target.value) }, meta.options.map(([key, text]) => option(key, text, key === current)));
  const raw = config.invalid.get(path)?.raw;
  if (Array.isArray(current)) {
    return h("textarea", { id, rows: Math.min(8, Math.max(3, current.length + 1)), value: raw ?? listText(path, current), oninput: (event) => {
      try { setValue(path, parseList(path, event.target.value)); } catch (error) { setInvalid(path, event.target.value, error.message); }
    } });
  }
  if (typeof current === "number") {
    const scale = percent(meta) ? 100 : 1;
    return h("span", { class: "input-control" }, h("input", {
      id, type: "number", step: meta.kind === "int" ? 1 : "any", value: raw ?? String(+(current * scale).toFixed(6)),
      min: meta.minimum === undefined ? null : meta.minimum * scale, max: meta.maximum === undefined ? null : meta.maximum * scale,
      oninput: (event) => { try { setValue(path, parseNumber(meta, event.target.value)); } catch (error) { setInvalid(path, event.target.value, error.message); } },
    }), meta.unit && h("span", { class: "input-unit" }, meta.unit));
  }
  const long = (meta.max_length || 0) > 200;
  return h(long ? "textarea" : "input", { id, value: current ?? "", maxLength: meta.max_length || 4000, oninput: (event) => setValue(path, event.target.value) });
}

let serial = 0;
/**
 * 一个配置项。修改后只更新这一行的标记；显示条件与依赖它的控件由 syncFields 统一刷新。
 * `metaOverride` 供按动作拆开的指令关键词等没有独立声明的路径使用。
 */
export function configField(path, { metaOverride, name, compact = false } = {}) {
  const meta = metaOverride || config.fields.get(path);
  const id = `cfg-${++serial}`;
  const title = name || meta.label;
  const body = h("div", { class: "ctl" });
  const source = h("div", { class: "field-source" });
  const error = h("p", { class: "config-error", role: "alert" });
  const row = h("div", { class: `config-field${compact ? " matrix-cell" : ""}`, data: { path } },
    h("div", { class: "lbl" }, h("label", { for: id, title: label(path) }, title)), body);
  const build = () => {
    const input = control(path, meta, id);
    put(body, input, ...(meta.hint && !compact ? [h("span", { class: "config-note" }, meta.hint)] : []), source, error);
    const target = input.matches("input,select,textarea") ? input : input.querySelector(":is(input,select,textarea)");
    if (target && compact) target.setAttribute("aria-label", label(path));
    row.shownValue = JSON.stringify(value(path));
    mark();
  };
  const mark = () => {
    const modified = isModified(path);
    row.classList.toggle("modified", modified);
    row.classList.toggle("inherited", scoped() && !isLocal(path));
    const problem = config.invalid.get(path)?.message || "";
    error.textContent = problem;
    error.hidden = !problem;
    body.querySelector("input,select,textarea")?.setAttribute("aria-invalid", String(Boolean(problem)));
    const actions = [];
    const redraw = (work) => () => { work(path); build(); };
    if (modified) actions.push(button("撤销", redraw(undo), { class: "link-btn" }));
    if (scoped()) {
      if (isLocal(path)) {
        actions.unshift(h("span", {}, `本群单独设置；全局为 ${shown(path, baseValue(path))}`));
        actions.push(button("改为跟随全局", redraw(resetValue), { class: "link-btn" }));
      } else {
        actions.unshift(h("span", {}, "跟随全局"));
        // 并排比较的表格里不重复这个入口，直接改值就会成为单独设置。
        if (!compact) actions.push(button("单独设置", redraw(setLocal), { class: "link-btn", title: "固定为当前值，之后全局改动不再影响本群" }));
      }
    }
    put(source, ...actions);
  };
  row.refresh = () => {
    const reason = metaOverride ? "" : hiddenReason(path);
    row.hidden = Boolean(reason);
    row.dataset.reason = reason;
    // 正在输入的控件不重建，避免光标跳动；其余值变化（撤销、统一三玩法）时重建。
    if (JSON.stringify(value(path)) !== row.shownValue && !config.invalid.has(path) && !body.contains(document.activeElement)) build();
    else { row.shownValue = JSON.stringify(value(path)); mark(); }
  };
  row.rebuild = build;
  build();
  row.refresh();
  return row;
}

/** 刷新范围内的全部配置项，并把被收起的原因汇总到组末尾。 */
export function syncFields(host) {
  for (const row of host.querySelectorAll(".config-field")) row.refresh?.();
  // 一项都不适用的“更多设置”整块收起。
  for (const block of host.querySelectorAll("details.config-sub:has(.config-field)")) block.hidden = !block.querySelector(".config-field:not([hidden])");
  for (const group of host.querySelectorAll("[data-field-group]")) {
    const reasons = [...new Set([...group.querySelectorAll(".config-field[data-reason]")].map((row) => row.dataset.reason).filter(Boolean))];
    const note = group.querySelector(":scope > .conditional-note") || group.appendChild(h("p", { class: "conditional-note" }));
    note.textContent = reasons.length ? `部分设置已收起：${reasons.join("；")}。` : "";
    note.hidden = !reasons.length;
  }
}

/** 一组配置项；群级不显示只能在全局修改的项，不常用的收进“更多设置”。 */
export function fieldRows(paths, { open = false } = {}) {
  const usable = paths.filter((path) => !scoped() || !isGlobalOnly(path));
  const common = usable.filter((path) => !config.fields.get(path).advanced);
  const advanced = usable.filter((path) => config.fields.get(path).advanced);
  return h("div", { data: { fieldGroup: "" } },
    h("div", { class: "config-rows" }, common.map((path) => configField(path))),
    advanced.length > 0 && h("details", { class: "config-sub", open: open || !common.length || advanced.some(isModified) }, h("summary", {}, common.length ? `更多设置（${advanced.length} 项）` : "这些设置一般不用改"), h("div", { class: "config-rows" }, advanced.map((path) => configField(path)))));
}
