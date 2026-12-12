// 群管理：查找群、准入名单、单独设置的查看与复制、预设、整群重置。
import { createLatest, get, STALE } from "../core/api.js";
import { guard, scope, scopeId, setScope } from "../core/context.js";
import { button, card, chip, debounce, field, groupName, h, loadFailed, loading, pager, put, sectionHead, segmented, select, table, time } from "../core/dom.js";
import { at, config, invalidateConfig, loadSchema } from "../core/config.js";
import { busyButton, toast } from "../core/motion.js";
import { confirmPlan, impactDetails, preparePlan, runPlan } from "../core/plans.js";

const LIMIT = 50;
const latestList = createLatest();
const latestDetail = createLatest();
const state = { query: "", offset: 0, access: null, revision: 0, checked: new Map(), presets: [] };
let openModule;
const search = h("input", { type: "search", placeholder: "搜索群名、群号或机器人号", "aria-label": "搜索群" });
const list = h("div");
const bulk = h("div", { class: "batch-bar", hidden: true });
const access = h("div");
const presets = h("div");
const side = h("aside", { class: "side" });

const entryOf = (item) => ({ self_id: item.self_id, group_id: item.group_id });
const listed = (item) => state.access?.ids.some((entry) => entry.self_id === item.self_id && entry.group_id === item.group_id);

// ── 群列表 ──
async function loadList() {
  if (!list.childElementCount) put(list, loading());
  try {
    const page = await latestList(get("scopes", { q: state.query, limit: LIMIT, offset: state.offset }));
    if (page === STALE) return;
    renderList(page);
  } catch (error) { put(list, loadFailed(error, loadList)); }
}

function status(item) {
  if (item.allowed) return chip("可用", "ok");
  return item.enabled ? chip("名单未放行", "warn") : chip("已停用", "bad");
}

function renderList(page) {
  if (!page.total) {
    put(list, h("p", { class: "muted empty-line" }, state.query ? "没有匹配的群。" : "还没有群。机器人在群里收到第一条消息后会出现在这里。"));
    return;
  }
  const rows = table([
    { label: "", cell: (item) => h("input", { type: "checkbox", checked: state.checked.has(item.id), "aria-label": `选择 ${groupName(item)}`, onchange: (event) => { if (event.target.checked) state.checked.set(item.id, item); else state.checked.delete(item.id); renderBulk(); } }) },
    { label: "群", cell: (item) => h("button", { class: "row-link", "aria-current": item.id === scopeId(), onclick: () => setScope(item) }, h("strong", {}, item.group_name || `群 ${item.group_id}`), h("small", {}, `${item.group_id} · 机器人 ${item.self_id}`)) },
    { label: "状态", cell: status },
    { label: "成员", cell: (item) => String(item.member_count) },
    { label: "单独设置", cell: (item) => (item.override_count ? `${item.override_count} 项` : "跟随全局") },
    { label: "最近使用", cell: (item) => time(item.last_operation_at) },
    { label: "准入", cell: (item) => (state.access && state.access.mode !== "unrestricted" ? button(listed(item) ? "移出名单" : "加入名单", (event) => toggleAccess([item], !listed(item), event.currentTarget)) : "不限制") },
  ], page.items);
  put(list, h("div", { class: "query-table" }, rows), pager({ ...page }, (offset) => { state.offset = offset; loadList(); }));
}

function renderBulk() {
  const items = [...state.checked.values()];
  bulk.hidden = !items.length;
  put(bulk, h("span", { class: "batch-count" }, `已选 ${items.length} 个群`), h("div", { class: "batch-actions" },
    state.access?.mode !== "unrestricted" && [button("加入名单", (event) => toggleAccess(items, true, event.currentTarget)), button("移出名单", (event) => toggleAccess(items, false, event.currentTarget))],
    button("套用配置到所选群", () => copyDialog({ targets: items }), { class: "btn btn-tonal btn-sm" }),
    button("清空选择", () => { state.checked.clear(); renderBulk(); loadList(); })));
}

// ── 准入名单 ──
async function loadAccess() {
  const [view] = await Promise.all([get("config"), loadSchema()]);
  state.access = structuredClone(view.global.access.groups);
  state.revision = view.revision.global;
  renderAccess();
}

async function saveAccess(changes, control) {
  try {
    const result = await busyButton(control, "核对中…", () => submitAccess(changes));
    if (!result) return false;
    toast("准入名单已更新。");
    // 列表里的“加入 / 移出”按名单显示，必须先读到新名单。
    await loadAccess();
    await Promise.all([loadList(), loadSide()]);
    return true;
  } catch (error) { toast(error.message, "bad"); await loadAccess().catch(() => {}); return false; }
}
// 名单属于全局配置；配置草稿的版本号会过期，所以有草稿时先处理草稿。
async function submitAccess(changes) {
  if (!await guard(["config"], "修改准入名单")) return null;
  const plan = await preparePlan("config.save", { scope_id: null, changes, resets: [], expected_revision: state.revision });
  const result = await confirmPlan(plan, { extra: impactDetails(plan.details.impact), confirmLabel: "保存名单" });
  if (result) invalidateConfig();
  return result;
}

function toggleAccess(items, include, control) {
  const rest = state.access.ids.filter((entry) => !items.some((item) => item.self_id === entry.self_id && item.group_id === entry.group_id));
  return saveAccess({ "access.groups.ids": include ? [...rest, ...items.map(entryOf)] : rest }, control);
}

const MODE_NOTES = {
  unrestricted: "所有群都能使用；名单会保留但不生效。",
  blacklist: "名单里的群不能使用，其余群都可以。",
  whitelist: "只有名单里的群可以使用。名单为空时所有群都不能使用。",
};

function renderAccess() {
  const { mode, ids } = state.access;
  const self = h("input", { inputMode: "numeric", placeholder: "机器人 QQ 号" });
  const group = h("input", { inputMode: "numeric", placeholder: "群号" });
  const add = async (event) => {
    event.preventDefault();
    const entry = { self_id: self.value.trim(), group_id: group.value.trim() };
    if (!/^\d+$/.test(entry.self_id) || !/^\d+$/.test(entry.group_id)) { toast("机器人 QQ 号和群号都要填写数字。", "bad"); return; }
    if (ids.some((item) => item.self_id === entry.self_id && item.group_id === entry.group_id)) { toast("这个群已经在名单里。", "bad"); return; }
    await saveAccess({ "access.groups.ids": [...ids, entry] }, event.submitter);
  };
  const modes = segmented([["unrestricted", "不限制"], ["blacklist", "黑名单"], ["whitelist", "白名单"]], mode, async (next) => {
    if (!await saveAccess({ "access.groups.mode": next })) renderAccess();
  }, "群准入方式");
  const body = [h("div", { class: "actions" }, modes), h("p", { class: "hint" }, MODE_NOTES[mode])];
  if (mode !== "unrestricted" || ids.length) {
    body.push(ids.length ? h("ul", { class: "access-list" }, ids.map((entry) => h("li", {}, h("span", {}, `群 ${entry.group_id}`), h("small", {}, `机器人 ${entry.self_id}`),
      button("移出", (event) => saveAccess({ "access.groups.ids": ids.filter((item) => item !== entry) }, event.currentTarget))))) : h("p", { class: "muted" }, "名单是空的。"));
    body.push(h("details", { class: "config-sub" }, h("summary", {}, "按号码添加还没出现的群"), h("form", { class: "inline-form", onsubmit: add }, self, group, h("button", { class: "btn btn-ghost btn-sm", type: "submit" }, "加入名单"))));
  }
  put(access, card("准入名单", "对全部群生效", body));
}

// ── 所选群 ──
async function loadSide() {
  latestDetail.cancel();
  if (!scope.current) { put(side, h("div", { class: "card side-card" }, h("h3", {}, "群详情"), h("p", { class: "muted" }, "点击左侧的群名查看详情。选中的群在其他模块里保持不变。"))); return; }
  const item = scope.current;
  put(side, h("div", { class: "card side-card" }, loading()));
  try {
    const data = await latestDetail(Promise.all([get("config", { scope_id: item.id }), get("diagnostics/overview", { scope_id: item.id }), loadSchema()]));
    if (data !== STALE) renderSide(item, data[0], data[1]);
  } catch (error) { put(side, h("div", { class: "card side-card" }, loadFailed(error, loadSide))); }
}

function overrideList(items) {
  const row = (item) => h("li", {}, h("span", { class: "name" }, item.label), h("span", { class: "values" }, h("ins", {}, Array.isArray(item.value) ? item.value.join("、") || "空" : String(item.value))));
  return h("ul", { class: "plan-changes" }, items.map(row));
}

function renderSide(item, view, overview) {
  const modes = Object.entries(config.schema.modes).filter(([mode]) => at(view.effective, `modes.${mode}.enabled`)).map(([, name]) => name);
  const period = overview.current_period;
  put(side, h("div", { class: "card side-card" },
    h("h3", {}, item.group_name || `群 ${item.group_id}`),
    h("dl", { class: "kv" }, h("dt", {}, "群号"), h("dd", {}, item.group_id), h("dt", {}, "机器人"), h("dd", {}, item.self_id), h("dt", {}, "平台实例"), h("dd", {}, item.platform_id ?? "—"),
      h("dt", {}, "状态"), h("dd", {}, status(item)), h("dt", {}, "开启的玩法"), h("dd", {}, modes.join("、") || "无"), period && [h("dt", {}, "本周期"), h("dd", {}, time(period.starts_at), " 至 ", time(period.ends_at))]),
    h("div", { class: "actions" }, button("玩法设置", () => openModule("rules"), { class: "btn btn-tonal btn-sm" }), button("查看成员", () => openModule("members"))),
    h("div", { class: "divider" }),
    h("h4", {}, `单独设置（${view.override_items.length} 项）`),
    view.override_items.length ? [h("details", { class: "impact" }, h("summary", {}, "展开核对"), overrideList(view.override_items)),
      h("div", { class: "actions" }, button("复制到其他群", () => copyDialog({ source: item, targets: [...state.checked.values()].filter((target) => target.id !== item.id) })), button("存为预设", () => presetDialog(item)))]
      : h("p", { class: "muted" }, "这个群完全跟随全局配置。"),
    h("details", { class: "danger-zone" }, h("summary", {}, "整群重置"), dangerZone(item))));
}

function dangerZone(item) {
  const mode = select([["all", "全部玩法"], ...Object.entries(config.schema.modes)], "all");
  const run = (kind) => async (event) => {
    const control = event.currentTarget;
    try {
      const result = await busyButton(control, "核对中…", () => runPlan(`members.${kind}`, { scope_id: item.id, mode: mode.value }, { form: control.closest(".danger-zone"), danger: true, confirmLabel: "确认重置" }));
      if (result) { toast("已重置当前周期。"); loadSide(); }
    } catch (error) { toast(error.message, "bad"); }
  };
  return [h("p", { class: "hint" }, "只影响当前周期。亲密度、活跃度、图鉴和历史都会保留。"), field("玩法", mode),
    h("div", { class: "actions" }, button("结束全部关系", run("period_reset_relations"), { class: "btn btn-danger btn-sm" }), button("清零每日次数", run("period_reset_counters"), { class: "btn btn-danger btn-sm" }))];
}

// ── 复制与预设 ──
function sectionChecks() {
  // 回复文案也能单独勾选；全局专用的分组不会出现在群级覆盖里。
  const names = Object.entries(config.schema.sections).filter(([key]) => key !== "system");
  return h("fieldset", { class: "check-list" }, h("legend", {}, "复制哪些分组"), names.map(([key, name]) => h("label", { class: "check-field" }, h("input", { type: "checkbox", value: key, checked: true }), name)));
}

/** 选择来源（群或预设）、目标群与分组，然后核对每个群的变化数量。 */
function copyDialog({ source = null, preset = "", targets = [] }) {
  const chosen = new Map(targets.map((item) => [item.id, item]));
  const latest = createLatest();
  const from = source ? null : select([...(scope.current ? [[`scope:${scope.current.id}`, groupName(scope.current)]] : []), ...state.presets.map((item) => [`preset:${item.name}`, `预设：${item.name}`])], preset ? `preset:${preset}` : undefined, null, { "aria-label": "来源" });
  const sections = sectionChecks();
  const query = h("input", { type: "search", placeholder: "搜索要套用的群", "aria-label": "搜索目标群" });
  const results = h("div", { class: "target-list" });
  const count = h("p", { class: "hint", role: "status" });
  const paint = () => { count.textContent = chosen.size ? `将套用到 ${chosen.size} 个群：${[...chosen.values()].map(groupName).join("、")}` : "还没有选择目标群。"; };
  const load = async () => {
    try {
      const page = await latest(get("scopes", { q: query.value.trim(), limit: 30 }));
      if (page === STALE) return;
      put(results, ...page.items.filter((item) => item.id !== source?.id).map((item) => h("label", { class: "check-field" },
        h("input", { type: "checkbox", checked: chosen.has(item.id), onchange: (event) => { if (event.target.checked) chosen.set(item.id, item); else chosen.delete(item.id); paint(); } }), groupName(item))),
      page.total > page.items.length ? h("small", { class: "muted" }, `共 ${page.total} 个群，输入关键词缩小范围`) : "");
    } catch (error) { put(results, loadFailed(error, load)); }
  };
  query.addEventListener("input", debounce(load));
  const next = h("button", { class: "btn btn-primary" }, "下一步：核对");
  const close = () => dialog.close();
  next.addEventListener("click", async () => {
    const value = from?.value || `scope:${source?.id}`;
    const [kind, ...rest] = value.split(":");
    const id = rest.join(":");
    const params = { targets: [...chosen.keys()], sections: [...sections.querySelectorAll("input:checked")].map((input) => input.value) };
    if (from && !from.value) { toast("没有可用的来源：先选中一个群，或新建预设。", "bad"); return; }
    if (!params.sections.length) { toast("至少选择一个分组。", "bad"); return; }
    if (kind === "scope") params.source_scope_id = Number(id); else params.preset = id;
    if (!await guard(["config"], "套用配置")) return;
    try {
      const result = await busyButton(next, "核对中…", () => runPlan("config.copy", params, { form: dialog, confirmLabel: "套用" }));
      if (!result) return;
      close();
      state.checked.clear();
      renderBulk();
      toast(`已套用到 ${result.targets.length} 个群。`);
      invalidateConfig();
      await Promise.all([loadList(), loadSide()]);
    } catch (error) { toast(error.message, "bad"); }
  });
  const dialog = h("dialog", { class: "confirm-dialog wide-dialog", "aria-labelledby": "copy-title", onclose: () => dialog.remove() },
    h("h3", { id: "copy-title" }, source ? `把“${groupName(source)}”的单独设置复制到其他群` : "套用配置到其他群"),
    from && field("来源", from), sections, query, results, count,
    h("div", { class: "actions end" }, h("button", { class: "btn btn-ghost", onclick: close }, "取消"), next));
  document.body.append(dialog);
  paint();
  dialog.showModal();
  load();
}

function presetDialog(item) {
  const name = h("input", { maxLength: 40, required: true, placeholder: "例如：热闹群" });
  const form = h("form", { onsubmit: async (event) => {
    event.preventDefault();
    try {
      const result = await busyButton(event.submitter, "核对中…", () => runPlan("config.preset_save", { scope_id: item.id, name: name.value }, { form, confirmLabel: "保存预设" }));
      if (result) { dialog.close(); toast(`预设“${result.name}”已保存。`); await loadPresets(); }
    } catch (error) { toast(error.message, "bad"); }
  } }, field("预设名称", name, "保存这个群现在的单独设置，之后可以套用到任何群。"),
  h("div", { class: "actions end" }, h("button", { class: "btn btn-ghost", onclick: () => dialog.close() }, "取消"), h("button", { class: "btn btn-primary", type: "submit" }, "下一步：核对")));
  const dialog = h("dialog", { class: "confirm-dialog", "aria-labelledby": "preset-title", onclose: () => dialog.remove() }, h("h3", { id: "preset-title" }, "存为预设"), form);
  document.body.append(dialog);
  dialog.showModal();
}

async function loadPresets() {
  state.presets = await get("config/presets");
  put(presets, card("配置预设", "保存一套群级设置，随时套用到其他群", state.presets.length ? h("ul", { class: "access-list" }, state.presets.map((item) => h("li", {}, h("span", {}, item.name), h("small", {}, `${item.items.length} 项 · `, time(item.updated_at)),
    button("套用到群…", () => copyDialog({ preset: item.name, targets: [...state.checked.values()] })),
    button("删除", async () => { try { if (await runPlan("config.preset_delete", { name: item.name }, { danger: true, confirmLabel: "删除预设" })) { toast("预设已删除。"); await loadPresets(); } } catch (error) { toast(error.message, "bad"); } }))))
    : h("p", { class: "muted" }, "还没有预设。选中一个有单独设置的群，在右侧点“存为预设”。")));
}

const loadAll = async () => {
  await loadAccess();
  await Promise.all([loadList(), loadPresets(), loadSide()]);
};

export default {
  async mount(host, context) {
    openModule = context.openModule;
    const run = debounce(loadList);
    search.addEventListener("input", () => { latestList.cancel(); state.query = search.value.trim(); state.offset = 0; run(); });
    host.append(...sectionHead("群管理", h("div", { class: "inline-field grow" }, search)),
      h("div", { class: "layout" }, h("div", { class: "main" }, h("section", { class: "card query-card" }, bulk, list), access, presets), side));
    await loadAll();
  },
  show(_params, { scopeStale }) { return scopeStale ? Promise.all([loadList(), loadSide()]) : undefined; },
  scopeChanged: () => Promise.all([loadList(), loadSide()]),
  refresh: () => { invalidateConfig(); return loadAll(); },
};
