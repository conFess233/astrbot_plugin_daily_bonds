// 配置草稿：玩法设置与回复设置共用。只记录改动过的字段路径，保存时只提交这些路径。
import { createLatest, get, STALE } from "./api.js";
import { changed, registerDraft, scope, scopeId } from "./context.js";
import { confirmPlan, impactDetails, preparePlan } from "./plans.js";
import { toast } from "./motion.js";

const same = (left, right) => left === right || JSON.stringify(left) === JSON.stringify(right);
export const at = (tree, path) => path.split(".").reduce((value, key) => value?.[key], tree);

export const config = {
  schema: null,
  fields: new Map(),
  view: null,
  changes: new Map(),
  // 填写有误、还不能提交的字段：路径 → { raw, message }
  invalid: new Map(),
  resets: new Set(),
  locked: "",
};
const listeners = new Set();
/** 载入、保存、放弃后触发；单个字段修改由 onEdit 通知。 */
export const onConfig = (listener) => listeners.add(listener);
const editListeners = new Set();
export const onEdit = (listener) => editListeners.add(listener);

const latest = createLatest();
let loadedFor;

export async function loadSchema() {
  if (config.schema) return config.schema;
  const schema = await get("config/schema");
  config.fields = new Map(schema.fields.map((item) => [item.path, item]));
  config.schema = schema;
  return schema;
}

/** 读取当前作用群的配置；`force` 为假时已有数据直接复用。 */
export async function loadConfig(force = false) {
  const id = scopeId();
  if (!force && config.view && loadedFor === id) return true;
  await loadSchema();
  const view = await latest(get("config", { scope_id: id }));
  if (view === STALE) return false;
  config.view = view;
  loadedFor = id;
  config.locked = "";
  clear();
  return true;
}

/** 配置在别处被改动（名单、复制、恢复）：下次打开时重新读取。调用前须已处理草稿。 */
export function invalidateConfig() { loadedFor = undefined; }

function clear() {
  config.changes.clear();
  config.invalid.clear();
  config.resets.clear();
  for (const listener of listeners) listener();
  changed();
}

export const scoped = () => scopeId() !== null;
export const isGlobalOnly = (path) => config.fields.get(path)?.scope === "global";
/** 这一项当前（含草稿）是不是本群单独设置。 */
export function isLocal(path) {
  if (!scoped() || config.resets.has(path)) return false;
  return config.changes.has(path) || at(config.view.override, path) !== undefined;
}
export const isModified = (path) => config.changes.has(path) || config.resets.has(path) || config.invalid.has(path);
export const savedValue = (path) => at(config.view.effective, path);
function defaultValue(path) {
  if (path.startsWith("messages.")) return at(config.schema.message_defaults, path.slice(9));
  if (config.fields.has(path)) return config.fields.get(path).default;
  // 指令关键词按动作拆开编辑，默认值在整体字段里。
  if (path.startsWith("commands.keywords.")) return config.fields.get("commands.keywords").default?.[path.split(".").at(-1)];
  return undefined;
}
export const baseValue = (path) => (scoped() ? at(config.view.global, path) : defaultValue(path));
export function value(path) {
  if (config.changes.has(path)) return config.changes.get(path);
  return config.resets.has(path) ? baseValue(path) : savedValue(path);
}

function edited(path) {
  for (const listener of editListeners) listener(path);
  changed();
}

export function setValue(path, next) {
  config.invalid.delete(path);
  config.resets.delete(path);
  const unchanged = same(next, savedValue(path));
  // 本群原来跟随全局时，把值改回原样等于没有改动。
  if (unchanged) config.changes.delete(path);
  else config.changes.set(path, next);
  edited(path);
}

export function setInvalid(path, raw, message) {
  config.resets.delete(path);
  config.invalid.set(path, { raw, message });
  edited(path);
}

/** 群：改为单独设置（保留当前值）或恢复跟随全局；全局：恢复默认值。 */
export function setLocal(path) { config.resets.delete(path); config.changes.set(path, value(path)); edited(path); }
export function resetValue(path) {
  config.invalid.delete(path);
  config.changes.delete(path);
  if (scoped() ? at(config.view.override, path) !== undefined : !same(savedValue(path), defaultValue(path))) config.resets.add(path);
  edited(path);
}
export function undo(path) {
  config.changes.delete(path);
  config.resets.delete(path);
  config.invalid.delete(path);
  edited(path);
}

export const modifiedPaths = () => [...new Set([...config.changes.keys(), ...config.resets, ...config.invalid.keys()])];
export const draftPayload = () => ({ scope_id: scopeId(), changes: Object.fromEntries(config.changes), resets: [...config.resets] });

/** 条件不满足时返回第一条说明；空字符串表示显示。 */
export function hiddenReason(path) {
  for (const condition of config.fields.get(path)?.when || []) {
    const current = value(condition.path);
    const ok = condition.test === "above" ? Number(current) > condition.value : condition.test === "equals" ? same(current, condition.value) : !same(current, condition.value);
    if (!ok) return condition.note;
  }
  return "";
}

const MESSAGE_PARTS = { text: "", alternatives: "其余文案", enabled: "是否发送", quote: "引用方式", llm: "AI 生成", llm_prompt: "AI 提示词" };
export function label(path) {
  const parts = path.split(".");
  if (parts[0] === "messages") {
    const name = config.schema.messages[parts[1]]?.[parts[2]]?.label || parts[2];
    return `回复“${name}”${MESSAGE_PARTS[parts[3]] ? ` · ${MESSAGE_PARTS[parts[3]]}` : ""}`;
  }
  if (path.startsWith("commands.keywords.")) return `${config.schema.actions[parts[2]] || parts[2]} · 关键词`;
  const text = config.fields.get(path)?.label || path;
  return parts[0] === "modes" ? `${config.schema.modes[parts[1]]} · ${text}` : text;
}

export function shown(path, item) {
  const meta = config.fields.get(path);
  if (typeof item === "boolean") return item ? "开启" : "关闭";
  if (path.endsWith(".quote")) return { default: "跟随默认", on: "引用", off: "不引用" }[item] || item;
  if (meta?.options) return meta.options.find(([key]) => key === item)?.[1] ?? item;
  if (path === "access.groups.ids") return `${item.length} 个群`;
  if (Array.isArray(item)) return item.length ? item.join("、") : "空";
  if (typeof item === "number") return meta?.unit === "%" && meta.kind === "number" ? `${+(item * 100).toFixed(4)}%` : `${item}${meta?.unit ? ` ${meta.unit}` : ""}`;
  return item === "" ? "空" : String(item);
}

/** 保存草稿。返回是否已保存。 */
export async function saveConfig() {
  if (config.invalid.size) {
    const [path, { message }] = config.invalid.entries().next().value;
    toast(`${label(path)}：${message}`, "bad");
    return false;
  }
  let result;
  const target = scope.current;
  config.locked = "正在保存…";
  changed();
  try {
    const plan = await preparePlan("config.save", { ...draftPayload(), expected_revision: config.view.revision.scope });
    // 全局配置会影响多个群，先核对影响范围；群配置直接保存。
    result = await confirmPlan(plan, target ? { submitNow: true } : { extra: impactDetails(plan.details.impact), confirmLabel: "保存全局配置" });
  } catch (error) {
    config.locked = "";
    changed();
    toast(error.message?.includes("版本冲突") ? "配置已被其他人修改。请先记下你的改动，刷新后重新填写。" : `没有保存：${error.message || "操作失败"}`, "bad");
    return false;
  }
  config.locked = "";
  if (!result) { changed(); return false; }
  toast(target ? "群配置已保存。" : "全局配置已保存。");
  await reload();
  return true;
}

// 已写入但回读失败：锁住编辑，只提供重新读取，避免在旧版本上继续修改或误以为没保存。
async function reload() {
  config.locked = "已保存，正在读取最新配置…";
  changed();
  try { await loadConfig(true); }
  catch {
    config.locked = "已保存，但读取最新配置失败。";
    config.changes.clear(); config.resets.clear(); config.invalid.clear();
    changed();
  }
}

registerDraft("config", {
  get name() { return scope.current ? "群配置" : "全局配置"; },
  count: () => config.changes.size + config.resets.size + [...config.invalid.keys()].filter((path) => !config.changes.has(path)).length,
  save: saveConfig,
  discard: clear,
  get locked() { return config.locked; },
  retry: reload,
});
