// 角色包导入与仓库同步。两者都先核对、再由用户选择写入哪些项目。
import { createLatest, STALE } from "../core/api.js";
import { button, card, chip, field, h, put, select } from "../core/dom.js";
import { busyButton, toast } from "../core/motion.js";
import { confirmPlan, planRejected, preparePlan, prepareUpload } from "../core/plans.js";

const FIELD_NAMES = { name: "名称", gender: "性别", enabled: "启用", aliases: "别名", mode: "类型", provenance: "来源", pool_ids: "角色池", images: "图片" };
const VALUES = { female: "女", male: "男", unspecified: "未指定", wife: "老婆池", husband: "老公池" };

function text(value) {
  if (Array.isArray(value)) return value.map(text).join("、") || "空";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (value && typeof value === "object") return JSON.stringify(value);
  return VALUES[value] || String(value ?? "空");
}

export function createImportPanel({ onImported }) {
  const latest = createLatest();
  const report = h("div", { "aria-live": "polite" });
  const file = h("input", { type: "file", accept: ".json,.zip,application/json,application/zip", "aria-label": "角色包文件" });
  let plan = null;
  // 换了文件：旧的核对结果和迟到的响应都作废。
  const reset = () => { latest.cancel(); plan = null; report.textContent = ""; };
  const clear = () => { reset(); file.value = ""; };
  file.addEventListener("change", reset);

  const check = button("上传并核对", async () => {
    if (!file.files[0]) { toast("请先选择角色包。", "bad"); return; }
    reset();
    try {
      const next = await busyButton(check, "校验中…", () => latest(prepareUpload("catalog.import", file.files[0])));
      if (next === STALE) return;
      plan = next;
      render();
    } catch (error) { put(report, h("p", { class: "notice", role: "alert" }, `没有通过校验：${error.message}`)); }
  }, { class: "btn btn-tonal btn-sm" });

  function render() {
    const data = plan.details;
    const conflicts = {};
    const strategy = select([["append", "追加到现有图片"], ["replace", "替换现有图片"]], "append");
    const stateOf = (item) => {
      if (!item.valid) return chip("无效", "bad");
      if (item.status_before_commit === "conflict") return chip("已有同 ID 角色", "warn");
      return item.status_before_commit === "new" ? chip("新增", "ok") : chip("没有变化");
    };
    const noteOf = (item) => {
      if (!item.valid) return (item.errors || []).join("；");
      const missing = item.unresolved_pool_ids?.length ? `，找不到角色池：${item.unresolved_pool_ids.join("、")}` : "";
      return `${item.images.length} 张图${missing}`;
    };
    const rows = data.items.characters.map((item) => h("li", {}, h("span", {}, item.name || item.id || "没有名称"), stateOf(item), h("small", {}, noteOf(item)),
      item.valid && item.status_before_commit === "conflict" && select([["skip", "保留现有角色"], ["update", "用包里的更新"]], "skip", (value) => { conflicts[item.id] = value; }, { "aria-label": `${item.name} 的处理方式` })));
    const pools = data.items.pools.map((pool) => h("li", {}, h("span", {}, pool.name || pool.id), chip("角色池"), pool.errors && h("small", {}, pool.errors.join("；"))));
    const usable = data.characters_valid > 0 || data.pools_invalid < data.pools_total;
    const commit = button("导入", async () => {
      try {
        const result = await confirmPlan(plan, { choices: { conflicts, image_strategy: strategy.value }, confirmLabel: "导入" });
        if (!result) return;
        clear();
        const conflict = result.conflicts ? `，${result.conflicts} 个期间被改动而没有写入` : "";
        toast(`新增 ${result.created} 个角色，更新 ${result.updated} 个，跳过 ${result.skipped} 个${conflict}。`, conflict ? "bad" : "ok");
        await onImported();
      } catch (error) { if (planRejected(error)) reset(); toast(error.message, "bad"); }
    }, { class: "btn btn-primary", disabled: !usable });
    put(report, 
      h("p", { class: "hint" }, `${data.pack_id} ${data.pack_version}：${data.characters_valid} 个角色可导入，其中 ${data.characters_conflict} 个已有同 ID；${data.characters_invalid} 个无效；${data.images_staged} 张图片，${data.pools_total} 个角色池。`),
      h("ul", { class: "access-list scroll-list" }, rows, pools),
      data.characters_conflict > 0 ? field("更新同 ID 角色时，图片", strategy) : "",
      h("div", { class: "actions end" }, button("取消", clear), commit));
  }
  return { host: card("导入角色包", "支持 JSON（图片为公网地址）或 ZIP（含 manifest.json 与 images 文件夹）", [h("div", { class: "inline-form" }, file, check), report]) };
}

const STATUS = {
  new: ["新增", "ok"], update: ["可更新", "ok"], conflict: ["本地改过，默认跳过", "warn"],
  blocked: ["本地已删除，不能同步", "plain"], removed: ["仓库已移除，本地保留", "plain"],
};

function syncChanges({ status, kind, changes }) {
  if (status === "removed") return changes.note;
  const fields = Object.entries(changes.fields || {}).map(([key, value]) => `${FIELD_NAMES[key] || key}：${text(value.local)} → ${text(value.remote)}`);
  if (kind === "character") { if (changes.images_to_add) fields.push(`新增 ${changes.images_to_add} 张图片`); }
  else {
    for (const [label, ids] of [["加入", changes.members_to_add], ["移出", changes.members_to_remove]]) if (ids?.length) fields.push(`${label} ${ids.length} 个角色`);
  }
  return fields.join("；");
}

export function createSyncPanel({ onSynced }) {
  const latest = createLatest();
  const list = h("div");
  const banner = h("p", { class: "hint", role: "status" });
  const check = button("重新检查", () => load(true));
  let plan = null;
  let opened = false;

  async function load(force) {
    plan = null;
    list.textContent = "";
    banner.textContent = "正在检查仓库…";
    try {
      const next = await busyButton(check, "检查中…", () => latest(preparePlan("catalog.sync", { force })));
      if (next === STALE) return;
      plan = next;
      render();
    } catch (error) { banner.textContent = `没有检查成功：${error.message}`; }
  }

  async function commit(chosen) {
    const ids = (kind) => chosen.filter((item) => item.kind === kind).map((item) => item.id);
    const choices = { characters: ids("character"), pools: ids("pool") };
    try {
      const result = await confirmPlan(plan, { choices, confirmLabel: `同步 ${chosen.length} 项`, extra: h("p", { class: "hint" }, `已选 ${choices.characters.length} 个角色、${choices.pools.length} 个角色池。`) });
      if (!result) return;
      toast(`已同步 ${result.characters} 个角色、${result.pools} 个角色池，新增 ${result.images_added} 张图片。`);
      await Promise.all([onSynced(), load(false)]);
    } catch (error) { toast(error.message, "bad"); }
  }

  function render() {
    const { details } = plan;
    const usable = details.items.filter((item) => ["new", "update", "conflict"].includes(item.status));
    const commitId = details.commit_sha ? `（提交 ${details.commit_sha.slice(0, 8)}）` : "";
    if (details.unavailable) banner.textContent = "仓库还没有发布新的角色目录，本地角色照常使用。";
    else banner.textContent = usable.length ? `发现 ${usable.length} 项更新${commitId}` : `已是最新${commitId}`;
    if (!details.items.length) return;
    const boxes = new Map();
    const chosen = () => [...boxes].filter(([, input]) => input.checked).map(([item]) => item);
    const submit = button("同步所选", () => commit(chosen()), { class: "btn btn-primary" });
    const count = () => { const total = chosen().length; submit.disabled = !total; submit.textContent = total ? `同步所选 ${total} 项` : "同步所选"; };
    const pick = (test) => () => { for (const [item, input] of boxes) input.checked = test(item); count(); };
    const rows = details.items.map((item) => {
      const selectable = usable.includes(item);
      const input = h("input", { type: "checkbox", disabled: !selectable, checked: ["new", "update"].includes(item.status), onchange: count });
      if (selectable) boxes.set(item, input);
      return h("li", {}, h("label", { class: "check-field" }, input, item.name), chip(item.kind === "character" ? "角色" : "角色池"), chip(...STATUS[item.status]), h("small", {}, syncChanges(item)));
    });
    list.append(h("ul", { class: "access-list scroll-list" }, rows));
    if (usable.length) {
      list.append(h("div", { class: "actions split" }, h("div", { class: "actions" },
        button("只选没有冲突的", pick((item) => item.status !== "conflict")), button("全选", pick(() => true)), button("清空", pick(() => false))), submit));
    }
    count();
  }
  return {
    host: card("同步仓库角色", "本地图片与仓库已移除的内容会保留", [banner, list], check),
    open() { if (!opened) { opened = true; load(false); } },
  };
}
