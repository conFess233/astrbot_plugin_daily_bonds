// 系统维护：运行检查、备份的校验与下载、恢复、导入旧数据库、导出角色包。
import { createLatest, download, get, post, STALE } from "../core/api.js";
import { guard } from "../core/context.js";
import { button, bytes, card, chip, field, groupName, h, loadFailed, loading, put, sectionHead, select, table, time, timeText } from "../core/dom.js";
import { busyButton, toast } from "../core/motion.js";
import { confirmPlan, planRejected, planSummary, preparePlan, prepareUpload, runPlan } from "../core/plans.js";
import { POOL_MODES } from "./character-editor.js";

let rebuild;
let openModule;
let reportHost;
let pauseHost;
let backupHost;
let exportHost;
let restorePanel;
let importPanel;

async function saveFile(path, name) {
  try { await download(path, {}, name); } catch (error) { toast(error.message || "没有下载成功。", "bad"); }
}

// ── 运行检查 ──
const STATES = { ok: ["正常", "ok"], warn: ["留意", "warn"], bad: ["异常", "bad"] };

async function loadReport() {
  if (!reportHost.childElementCount) put(reportHost, card("运行检查", null, loading()));
  try {
    const report = await get("diagnostics/report");
    const versions = Object.entries(report.versions).map(([name, value]) => `${name} ${value}`).join(" · ");
    const problems = report.checks.filter((item) => item.state !== "ok").length;
    const text = [versions, ...report.checks.map((item) => `[${STATES[item.state][0]}] ${item.name}：${item.text}`)].join("\n");
    const again = button("重新检查", () => busyButton(again, "检查中…", loadReport));
    put(reportHost, card("运行检查", problems ? `${problems} 项需要留意` : "全部正常", [
      h("ul", { class: "check-report" }, report.checks.map((item) => h("li", {}, chip(...STATES[item.state]), h("strong", {}, item.name), h("span", {}, item.text),
        item.target && item.target.module !== "system" && button("去处理", () => openModule(item.target.module, item.target.params), { class: "link-btn" })))),
      h("details", { class: "config-sub" }, h("summary", {}, "反馈问题时附上这段信息"), h("pre", { class: "query-result" }, text))], again));
  } catch (error) { put(reportHost, loadFailed(error, loadReport)); }
}

// ── 维护模式 ──
let pauseTimer;
function showPause({ active, remaining_seconds: seconds }) {
  clearInterval(pauseTimer);
  pauseHost.hidden = !active;
  if (!active) return;
  const left = h("strong", {});
  const until = Date.now() + seconds * 1000;
  const tick = () => {
    const rest = Math.max(0, Math.round((until - Date.now()) / 1000));
    left.textContent = `${Math.floor(rest / 60)}:${String(rest % 60).padStart(2, "0")}`;
    if (!rest) showPause({ active: false });
  };
  tick();
  pauseTimer = setInterval(tick, 1000);
  put(pauseHost, h("p", {}, "群内功能已暂停：不统计消息、不处理指令与到期事项、不做 AI 评估。", left, " 后自动恢复。"), button("立即恢复群内功能", resume));
}

async function resume() {
  restorePanel?.reset();
  try { showPause(await post("backups/resume")); } catch (error) { toast(error.message, "bad"); }
}

// ── 备份 ──
const BACKUPS = { manual: "完整备份", before_restore: "恢复前自动备份", before_upgrade: "升级前自动备份", before_import: "导入前自动备份" };

async function createBackup() {
  const control = backupHost.querySelector("[data-backup]");
  try {
    const result = await busyButton(control, "正在备份并校验…", () => runPlan("backup.create", {}, { submitNow: true }));
    if (!result) return;
    if (result.check.ok) toast(`备份已完成并通过校验，${bytes(result.bytes)}。`, "ok", { action: "下载", onAction: () => saveBackup(result.name) });
    else toast(`备份已生成，但不能恢复：${result.check.problem}`, "bad");
    await Promise.all([loadBackups(), loadReport()]);
  } catch (error) { toast(`没有完成备份：${error.message}`, "bad"); }
}
const saveBackup = (name) => saveFile(`backups/files/${name}`, `daily-bonds-${name}`);

async function checkBackup(control, name) {
  try {
    const check = await busyButton(control, "校验中…", () => post("backups/check", { name }));
    toast(check.ok ? "校验通过，可以恢复。" : `不能恢复：${check.problem}`, check.ok ? "ok" : "bad");
    await loadBackups();
  } catch (error) { toast(error.message, "bad"); }
}

function checkState({ check }) {
  if (!check) return chip("未校验");
  return h("span", { title: check.problem }, chip(check.ok ? "可以恢复" : "不能恢复", check.ok ? "ok" : "bad"), h("small", { class: "muted block" }, check.ok ? timeText(check.checked_at) : check.problem));
}

function useBackup(item) {
  const panel = item.complete ? restorePanel : importPanel;
  panel.host.scrollIntoView({ behavior: "smooth", block: "center" });
  panel.review(item);
}

function renderBackups(data) {
  showPause(data.pause);
  const list = data.backups.length ? h("div", { class: "query-table" }, table([
    { label: "时间", cell: (item) => time(item.created_at) },
    { label: "来源", cell: (item) => h("span", {}, BACKUPS[item.kind], !item.complete && h("small", { class: "muted block" }, "只有数据库，不含图片")) },
    { label: "大小", cell: (item) => bytes(item.bytes) },
    { label: "校验", cell: checkState },
    { label: "操作", cell: (item) => h("span", { class: "row-actions" }, button("下载", () => saveBackup(item.name), { class: "link-btn" }),
      button("校验", (event) => checkBackup(event.currentTarget, item.name), { class: "link-btn" }), button(item.complete ? "恢复" : "导入", () => useBackup(item), { class: "link-btn" })) },
  ], data.backups)) : h("p", { class: "muted" }, "还没有备份。");
  const reports = data.reports.length > 0 && h("details", { class: "config-sub" }, h("summary", {}, `升级记录（${data.reports.length}）`),
    table([{ label: "时间", cell: (item) => time(item.created_at) }, { label: "版本", cell: (item) => `${item.from_version} → ${item.to_version}` }, { label: "方式", cell: (item) => ({ manual_import: "手动导入" }[item.source] || "自动升级") }], data.reports));
  put(backupHost, card("备份", "完整备份包含数据库、配置与全部角色图片", [list, h("p", { class: "hint" }, "备份存放在插件数据目录里，超出保留份数时删除最旧的。重要的请下载到别处保存。"), reports],
    button("立即备份", createBackup, { class: "btn btn-primary btn-sm", data: { backup: "" } })));
}

/**
 * 会整体替换数据的两种操作共用：选文件 → 核对 → 确认。文件或来源一变，
 * 已有的核对结果、群对应关系与迟到的响应全部作废。
 */
function replacePanel({ kind, title, note, accept, danger, next, pauses }) {
  const latest = createLatest();
  const report = h("div", { "aria-live": "polite" });
  const file = h("input", { type: "file", accept, "aria-label": "备份文件" });
  const reset = () => { latest.cancel(); report.textContent = ""; };
  file.addEventListener("change", reset);

  const check = button("核对内容", () => {
    if (!file.files[0]) { toast("请先选择文件。", "bad"); return undefined; }
    return inspect(file.files[0].name, () => prepareUpload(kind, file.files[0]));
  }, { class: "btn btn-tonal btn-sm" });

  async function inspect(name, prepare) {
    if (!await guard(["config", "character"], next)) return;
    reset();
    try {
      const plan = await busyButton(check, "核对中…", () => latest(prepare()));
      if (plan === STALE) return;
      review(plan, name);
      if (pauses) showPause(await get("backups/pause"));
    } catch (error) { put(report, h("p", { class: "notice", role: "alert" }, `不能使用这个文件：${error.message}`)); }
  }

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
      h("div", { class: "actions end" }, button("取消", () => { file.value = ""; if (pauses) resume(); else reset(); }), commit)));
  }

  async function submit(plan, mapping, name) {
    try {
      const result = await confirmPlan(plan, { choices: Object.keys(mapping).length ? { scope_mapping: mapping } : {}, danger: true, confirmLabel: danger, extra: h("p", { class: "hint" }, `来源：${name}`) });
      if (!result) return;
      reset();
      file.value = "";
      toast("已完成，页面正在读取新数据。");
      await rebuild();
    } catch (error) {
      if (planRejected(error)) reset();
      toast(error.message, "bad");
      if (pauses) showPause(await get("backups/pause"));
    }
  }

  return { reset, review: (item) => inspect(`${BACKUPS[item.kind]} · ${timeText(item.created_at)}`, () => preparePlan(kind, { backup: item.name })), host: h("section", { class: "card card-pad danger-card" }, h("div", { class: "card-title" }, h("div", {}, h("h3", {}, title), h("p", {}, note))), h("div", { class: "inline-form" }, file, check), report) };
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

async function loadBackups() { renderBackups(await get("backups")); }

async function load() {
  if (!backupHost.childElementCount) put(backupHost, loading());
  loadReport();
  try {
    const [, pools] = await Promise.all([loadBackups(), get("catalog/pools")]);
    renderExport(pools);
  } catch (error) { put(backupHost, loadFailed(error, load)); }
}

export default {
  async mount(host, context) {
    ({ rebuild, openModule } = context);
    reportHost = h("div");
    pauseHost = h("div", { class: "notice pause-notice", role: "status", hidden: true });
    backupHost = h("div");
    exportHost = h("div");
    restorePanel = replacePanel({ kind: "backup.restore", title: "从备份恢复", note: "上传下载到别处的备份；核对期间会暂停群内功能，替换前自动备份一次", accept: ".zip,application/zip", danger: "恢复并替换当前数据", next: "恢复备份", pauses: true });
    importPanel = replacePanel({ kind: "backup.import_database", title: "导入旧数据库", note: "导入升级前的 state.sqlite3；数据库里没有图片", accept: ".sqlite3,.db,application/vnd.sqlite3,application/octet-stream", danger: "导入并替换当前数据", next: "导入数据库" });
    host.append(...sectionHead("系统维护"), h("div", { class: "stack" }, pauseHost, reportHost, backupHost, restorePanel.host, importPanel.host, exportHost));
    await load();
  },
  async show(params) { if (params?.backup) await createBackup(); },
  refresh: load,
};
