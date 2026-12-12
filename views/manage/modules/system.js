// 系统维护：备份与下载、恢复、导入旧数据库、导出角色包。
import { createLatest, download, get, STALE } from "../core/api.js";
import { guard } from "../core/context.js";
import { button, bytes, card, field, groupName, h, loadFailed, loading, put, sectionHead, select, table, time, timeText } from "../core/dom.js";
import { busyButton, toast } from "../core/motion.js";
import { confirmPlan, planRejected, planSummary, preparePlan, prepareUpload, runPlan } from "../core/plans.js";
import { POOL_MODES } from "./character-editor.js";

let rebuild;
let backupHost;
let exportHost;
let importHost;
let restorePanel;
let importPanel;

async function saveFile(path, name) {
  try { await download(path, {}, name); } catch (error) { toast(error.message || "没有下载成功。", "bad"); }
}

// ── 备份 ──
async function createBackup() {
  const control = backupHost.querySelector("[data-backup]");
  try {
    const result = await busyButton(control, "正在备份…", () => runPlan("backup.create", {}, { submitNow: true }));
    if (!result) return;
    toast(`备份已完成，${bytes(result.bytes)}。`, "ok", { action: "下载", onAction: () => saveFile(result.download, `daily-bonds-backup-${result.job_id}.zip`) });
    await load();
  } catch (error) { toast(`没有完成备份：${error.message}`, "bad"); }
}

function renderBackups(data) {
  const reports = data.reports.length > 0 && h("details", { class: "config-sub" }, h("summary", {}, `升级记录（${data.reports.length}）`),
    table([{ label: "时间", cell: (item) => time(item.created_at) }, { label: "版本", cell: (item) => `${item.from_version} → ${item.to_version}` }, { label: "方式", cell: (item) => ({ manual_import: "手动导入" }[item.source] || "自动升级") }], data.reports));
  put(backupHost, card("完整备份", "数据库、配置与全部角色图片，可在“恢复”中使用", [h("p", { class: "muted" }, "建议在升级、批量修改或恢复之前先备份一次，并下载到别处保存。"), reports],
    button("立即备份", createBackup, { class: "btn btn-primary btn-sm", data: { backup: "" } })));
  const source = select([["", "选择文件上传"], ...data.backups.map((item) => [item.name, `升级前自动备份 · ${timeText(item.created_at)} · ${bytes(item.bytes)}`])], data.backups[0]?.name || "", () => importPanel.reset());
  importPanel = replacePanel({
    kind: "backup.import_database", title: "导入旧数据库", note: "用于把升级前的 state.sqlite3 导回来；图片不包含在数据库里",
    accept: ".sqlite3,.db,application/vnd.sqlite3,application/octet-stream", source, danger: "导入并替换当前数据", next: "导入数据库",
  });
  put(importHost, importPanel.host);
}

/**
 * 会整体替换数据的两种操作共用：选文件 → 核对 → 确认。文件或来源一变，
 * 已有的核对结果、群对应关系与迟到的响应全部作废。
 */
function replacePanel({ kind, title, note, accept, source, danger, next }) {
  const latest = createLatest();
  const report = h("div", { "aria-live": "polite" });
  const file = h("input", { type: "file", accept, "aria-label": "备份文件" });
  const reset = () => { latest.cancel(); report.textContent = ""; file.hidden = Boolean(source?.value); };
  file.addEventListener("change", reset);

  const check = button("核对内容", async () => {
    if (!source?.value && !file.files[0]) { toast("请先选择文件。", "bad"); return; }
    if (!await guard(["config", "character"], next)) return;
    reset();
    const name = source?.value || file.files[0].name;
    try {
      const plan = await busyButton(check, "核对中…", () => latest(source?.value ? preparePlan(kind, { backup: source.value }) : prepareUpload(kind, file.files[0])));
      if (plan !== STALE) review(plan, name);
    } catch (error) { put(report, h("p", { class: "notice", role: "alert" }, `不能使用这个文件：${error.message}`)); }
  }, { class: "btn btn-tonal btn-sm" });

  function review(plan, name) {
    const { backup_created_at: created, scope_mappings: mappings = [], current_scopes: current = [] } = plan.details;
    const unmatched = mappings.filter((item) => item.requires_mapping);
    const mapping = {};
    const commit = button(danger, () => submit(plan, mapping, name), { class: "btn btn-danger", disabled: unmatched.length > 0 });
    const choose = ({ source: from }) => field(`备份里的群 ${from.group_id}（机器人 ${from.self_id}）`, select([["", "选择对应的当前群"], ...current.map((item) => [String(item.id), `${groupName(item)} · 机器人 ${item.self_id}`])], "", (value) => {
      const target = current.find((item) => String(item.id) === value);
      if (target) mapping[from.id] = { platform_id: target.platform_id, self_id: target.self_id, group_id: target.group_id, umo: target.umo };
      else delete mapping[from.id];
      commit.disabled = Object.keys(mapping).length < unmatched.length;
    }));
    put(report, h("div", { class: "replace-review" }, h("dl", { class: "kv" }, h("dt", {}, "来源"), h("dd", {}, name), created && [h("dt", {}, "备份时间"), h("dd", {}, timeText(created))], mappings.length > 0 && [h("dt", {}, "群"), h("dd", {}, `${mappings.length} 个，其中 ${mappings.length - unmatched.length} 个自动对应`)]),
      planSummary(plan), unmatched.length > 0 && h("div", {}, h("h4", {}, "指定对应的群"), h("p", { class: "hint" }, "这些群在当前数据里找不到，多半是换了机器人或平台实例。"), unmatched.map(choose)),
      h("div", { class: "actions end" }, button("取消", () => { reset(); file.value = ""; }), commit)));
  }

  async function submit(plan, mapping, name) {
    try {
      const result = await confirmPlan(plan, { choices: Object.keys(mapping).length ? { scope_mapping: mapping } : {}, danger: true, confirmLabel: danger, extra: h("p", { class: "hint" }, `来源：${name}`) });
      if (!result) return;
      reset();
      file.value = "";
      toast("已完成，页面正在读取新数据。");
      await rebuild();
    } catch (error) { if (planRejected(error)) reset(); toast(error.message, "bad"); }
  }

  if (source) file.hidden = Boolean(source.value);
  return { reset, host: h("section", { class: "card card-pad danger-card" }, h("div", { class: "card-title" }, h("div", {}, h("h3", {}, title), h("p", {}, note))), h("div", { class: "inline-form" }, source, file, check), report) };
}

// ── 导出角色包 ──
function renderExport(pools) {
  const boxes = pools.map((pool) => [pool, h("input", { type: "checkbox" })]);
  const run = button("生成角色包", async () => {
    const ids = boxes.filter(([, input]) => input.checked).map(([pool]) => pool.id);
    if (!ids.length) { toast("请先勾选角色池。", "bad"); return; }
    try {
      const result = await busyButton(run, "打包中…", () => runPlan("catalog.export", { pool_ids: ids }, { submitNow: true }));
      if (result) toast(`角色包已生成，${bytes(result.bytes)}。`, "ok", { action: "下载", onAction: () => saveFile(result.download, `daily-bonds-characters-${result.job_id}.zip`) });
    } catch (error) { toast(error.message, "bad"); }
  });
  put(exportHost, card("导出角色包", "只含所选角色池的角色与图片，可在别的实例导入",
    pools.length ? h("div", { class: "check-list" }, boxes.map(([pool, input]) => h("label", { class: "check-field" }, input, `${pool.name}（${POOL_MODES[pool.mode]}，${pool.character_count} 个角色）`))) : h("p", { class: "muted" }, "还没有角色池。"), run));
}

async function load() {
  if (!backupHost.childElementCount) put(backupHost, loading());
  try {
    const [backups, pools] = await Promise.all([get("backups"), get("catalog/pools")]);
    renderBackups(backups);
    renderExport(pools);
  } catch (error) { put(backupHost, loadFailed(error, load)); }
}

export default {
  async mount(host, context) {
    ({ rebuild } = context);
    backupHost = h("div");
    exportHost = h("div");
    importHost = h("div");
    restorePanel = replacePanel({ kind: "backup.restore", title: "从备份恢复", note: "替换当前全部数据与图片；恢复前会自动备份一次", accept: ".zip,application/zip", danger: "恢复并替换当前数据", next: "恢复备份" });
    host.append(...sectionHead("系统维护"), h("div", { class: "stack" }, backupHost, exportHost, restorePanel.host, importHost));
    await load();
  },
  async show(params) { if (params?.backup) await createBackup(); },
  refresh: load,
};
