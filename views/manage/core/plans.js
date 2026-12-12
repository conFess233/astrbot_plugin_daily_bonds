// 写操作：先由服务端生成计划，核对后按计划编号提交。确认框只显示计划里的内容，不读取表单。
import { post, upload } from "./api.js";
import { h } from "./dom.js";
import { busyButton, toast } from "./motion.js";

export const preparePlan = (kind, params = {}) => post("plans", { kind, params });
export const prepareUpload = (kind, file) => upload(`plans/upload/${kind}`, file);
export const commitPlan = (plan, choices = {}) => post(`plans/${plan.plan_id}/commit`, { choices });

/**
 * 服务端明确拒绝时计划不能再用；否则（断网、超时）结果未知，用同一编号重试是安全的：
 * 已经写入的话只会返回第一次的结果。
 */
export function planRejected(error) {
  return /CONFLICT|INVALID|DENIED|FORBIDDEN|UNAUTH|NOT_FOUND/.test(error.code || "") || /版本冲突|已变化|已过期|不存在|重新生成|重新选择/.test(error.message || "");
}

function shown(value) {
  if (value === null || value === undefined || value === "") return "无";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) return value.length ? value.map(shown).join("、") : "无";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

/** 计划摘要：群与机器人、双方与方向、理由、改动前后、影响说明。 */
export function planSummary({ summary, details }) {
  const facts = [];
  if (summary.scope) {
    facts.push(["群", summary.scope.group_name ? `${summary.scope.group_name}（${summary.scope.group_id}）` : summary.scope.group_id], ["机器人", summary.scope.self_id]);
  }
  if (summary.direction) facts.push(["方向", summary.direction]);
  else for (const { role, id, name } of summary.subjects) facts.push([role, name && name !== id ? `${name}（${id}）` : id]);
  if (details?.reason) facts.push(["理由", details.reason]);
  const rows = summary.changes.map((item) => h("li", {},
    h("span", { class: "name" }, item.field),
    h("span", { class: "values" },
      item.before !== null && item.before !== undefined && item.before !== item.after && h("del", {}, shown(item.before)),
      h(item.before === item.after ? "span" : "ins", {}, shown(item.after)),
      (item.added || item.removed) && h("small", {}, `新增 ${item.added}，移除 ${item.removed}`))));
  return h("div", { class: "plan-summary" },
    facts.length > 0 && h("dl", { class: "kv" }, facts.flatMap(([label, value]) => [h("dt", {}, label), h("dd", {}, value)])),
    rows.length > 0 && h("ul", { class: "plan-changes" }, rows),
    summary.notes.length > 0 && h("ul", { class: "plan-notes" }, summary.notes.map((note) => h("li", {}, note))));
}

/** 全局配置的影响范围：会变化、因单独设置而不变的群，可展开核对。 */
export function impactDetails(impact) {
  if (!impact?.checked) return null;
  const name = (item) => `${item.group_name || `群 ${item.group_id}`} · 机器人 ${item.self_id}`;
  return h("details", { class: "impact" },
    h("summary", {}, `查看受影响的群（共校验 ${impact.checked} 个）`),
    h("ul", {}, impact.groups.map((item) => h("li", {},
      h("strong", {}, name(item)),
      h("span", {}, item.changed.length ? `变化：${item.changed.join("、")}` : "不变"),
      item.kept.length > 0 && h("span", { class: "muted" }, `本群单独设置，不变：${item.kept.join("、")}`)))));
}

function openDialog(dialog) {
  document.body.append(dialog);
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => { dialog.remove(); resolve(dialog.result ?? null); }, { once: true });
    dialog.showModal();
  });
}

/**
 * 核对并提交计划。返回提交结果；取消、被拒绝或关闭时返回 null。
 * 结果未知时对话框保持打开并提供“重试提交”，不会让用户误以为没有写入。
 * `submitNow` 用于不需要先核对的操作：直接提交，只有结果未知时才出现对话框。
 */
export async function confirmPlan(plan, { choices = {}, danger = false, confirmLabel = "确认并提交", extra = null, submitNow = false } = {}) {
  let unknown = null;
  if (submitNow) {
    try { return await commitPlan(plan, choices); }
    catch (error) { if (planRejected(error)) throw error; unknown = error; }
  }
  const status = h("p", { class: "plan-status", role: "status" });
  const cancel = h("button", { class: "btn btn-ghost", onclick: () => dialog.close() }, "取消");
  const submit = h("button", { class: `btn ${danger ? "btn-danger" : "btn-primary"}` }, confirmLabel);
  let running = false;
  const showUnknown = (error) => {
    status.className = "plan-status warn";
    status.textContent = `没有收到服务器的回复，不确定是否已经写入（${error.message || "网络中断"}）。点“重试提交”会用同一份计划核对结果，不会重复执行。`;
    submit.textContent = "重试提交";
    cancel.textContent = "先关闭";
  };
  const run = async () => {
    if (running) return;
    running = true;
    cancel.disabled = true;
    status.textContent = "";
    let failure = null;
    try { await busyButton(submit, "正在提交…", async () => { dialog.result = await commitPlan(plan, choices); }); }
    catch (error) { failure = error; }
    running = false;
    cancel.disabled = false;
    if (!failure) { dialog.close(); return; }
    if (planRejected(failure)) {
      status.className = "plan-status bad";
      status.textContent = `没有写入：${failure.message}`;
      submit.hidden = true;
      cancel.textContent = "关闭";
    } else showUnknown(failure);
  };
  submit.addEventListener("click", run);
  const dialog = h("dialog", { class: "confirm-dialog plan-dialog", "aria-labelledby": "plan-title", oncancel: (event) => { if (running) event.preventDefault(); } },
    h("h3", { id: "plan-title" }, plan.summary.title), planSummary(plan), extra, status, h("div", { class: "actions end" }, cancel, submit));
  if (unknown) showUnknown(unknown);
  return openDialog(dialog);
}

/**
 * 记下发起操作的那块界面，返回的函数判断它是否原样还在：已关闭、切走或改过填写内容都算失效，
 * 迟到的计划不再弹出确认框。
 */
function watchForm(root) {
  const read = () => [...root.querySelectorAll("input, select, textarea")].map((item) => (item.type === "checkbox" ? item.checked : item.value)).join("\n");
  const before = read();
  return () => {
    if (!root.isConnected || !root.checkVisibility()) return false;
    if (read() === before) return true;
    toast("填写内容已改动，请重新核对。");
    return false;
  };
}

/** 生成计划后核对提交。生成失败时抛出，调用方显示原因；`form` 是发起操作的界面，变动后作废。 */
export async function runPlan(kind, params, { form = null, ...options } = {}) {
  const current = form && watchForm(form);
  const plan = await preparePlan(kind, params);
  if (current && !current()) return null;
  const result = await confirmPlan(plan, options);
  return result && form ? { ...result, plan } : result;
}

/** 通用确认框，用于不经过计划的操作。 */
export async function confirmAction(message, { title = "确认操作", confirmLabel = "继续", danger = false } = {}) {
  const dialog = h("dialog", { class: "confirm-dialog", "aria-labelledby": "confirm-title" },
    h("h3", { id: "confirm-title" }, title), h("p", { class: "confirm-text" }, message),
    h("div", { class: "actions end" },
      h("button", { class: "btn btn-ghost", autofocus: true, onclick: () => dialog.close() }, "取消"),
      h("button", { class: `btn ${danger ? "btn-danger" : "btn-primary"}`, onclick: () => { dialog.result = true; dialog.close(); } }, confirmLabel)));
  return Boolean(await openDialog(dialog));
}

/** 草稿未保存时的三选一：返回 "save"、"discard" 或 null。 */
export function askDraft(name, next) {
  const choose = (value) => () => { dialog.result = value; dialog.close(); };
  const dialog = h("dialog", { class: "confirm-dialog", "aria-labelledby": "draft-title" },
    h("h3", { id: "draft-title" }, `${name}还没有保存`), h("p", { class: "muted" }, `${next}前，先处理这些改动。`),
    h("div", { class: "actions end" },
      h("button", { class: "btn btn-ghost", autofocus: true, onclick: choose(null) }, "取消"),
      h("button", { class: "btn btn-danger", onclick: choose("discard") }, "放弃改动"),
      h("button", { class: "btn btn-primary", onclick: choose("save") }, "保存并继续")));
  return openDialog(dialog);
}
