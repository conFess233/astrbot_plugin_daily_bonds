// 成员管理：按名称或 QQ 找人，右侧核对状态并就地纠错；关系、亲密度等清单与操作历史。
import { createLatest, get, STALE } from "../core/api.js";
import { needScope, scope, scopeId, scopePicker } from "../core/context.js";
import { button, chip, debounce, field, h, loadFailed, loading, pager, person, put, sectionHead, select, table, time, timeText } from "../core/dom.js";
import { busyButton, toast } from "../core/motion.js";
import { planSummary, runPlan } from "../core/plans.js";

const MODES = { wife: "老婆", husband: "老公", member: "群友" };
const SOURCES = { draw: "抽取", designated: "指定", gift: "赠送", steal: "抢夺", admin: "管理员设置", force: "强娶" };
const COUNTERS = { normal_draws: "普通抽取", designated_draws: "指定", steal_attempts: "抢夺", force_attempts: "强娶", stolen_successes: "抢夺成功", divorces: "离婚" };
const INVITES = { pending: "等待确认", accepted: "已接受", rejected: "已拒绝", cancelled: "已取消", expired: "已过期", invalidated: "已作废" };
const LIMIT = 50;

const latestList = createLatest();
const latestMember = createLatest();
let tab = "members";
let body;
let filterHost;
let main;
let side;
let member = null;
// 每种清单各自记住筛选条件与页码；切群时只清空与人有关的条件。
const filters = {};
const initial = {
  members: { q: "" }, relationships: { q: "", mode: "" }, intimacy: { user_id: "" }, activity: { user_id: "", window_days: "7" }, invites: { state: "" },
  history: { user_id: "", kind: "", outcome: "", since: "", until: "" }, sentiment: { user_id: "", status: "" },
};
const resetFilters = () => { for (const [key, value] of Object.entries(initial)) filters[key] = { ...value, offset: 0 }; };
resetFilters();

const who = (id, name) => h("button", { class: "row-link", onclick: () => openMember(id) }, h("strong", {}, name), name !== id && h("small", {}, id));
const userFilter = { key: "user_id", label: "成员 QQ 号", type: "search" };
const TABS = {
  members: { name: "成员", endpoint: "members", empty: "没有匹配的成员。名单来自机器人最近一次读取的群成员。", filters: [{ key: "q", label: "群名片、昵称或 QQ 号", type: "search" }], columns: [
    { label: "成员", cell: (item) => who(item.user_id, item.name) },
    { label: "状态", cell: (item) => (item.bot ? chip("机器人") : item.present ? chip("在群里", "ok") : chip("已退群", "warn")) },
    { label: "当前关系", cell: (item) => String(item.relationships) }, { label: "最近使用", cell: (item) => time(item.last_operation_at) }] },
  relationships: { name: "当前关系", endpoint: "members/relationships", empty: "当前周期还没有关系。", filters: [{ key: "q", label: "持有者或对象", type: "search" }, { key: "mode", label: "玩法", options: [["", "全部玩法"], ...Object.entries(MODES)] }], columns: [
    { label: "持有者", cell: (item) => who(item.owner_id, item.owner_name) }, { label: "玩法", cell: (item) => MODES[item.mode] }, { label: "对象", cell: (item) => item.snapshot_name }, { label: "来源", cell: (item) => item.slot_label },
    { label: "状态", cell: (item) => (item.state === "active" ? chip("进行中", "ok") : chip("已结束")) }, { label: "获得时间", cell: (item) => time(item.acquired_at) }] },
  intimacy: { name: "亲密度", endpoint: "members/intimacy", empty: "还没有亲密度记录。", filters: [userFilter], columns: [
    { label: "发起方", cell: (item) => who(item.source_id, item.source_name) }, { label: "对象", cell: (item) => who(item.target_id, item.target_name) }, { label: "分数", cell: (item) => String(item.score) }, { label: "更新", cell: (item) => time(item.updated_at) }] },
  activity: { name: "活跃度", endpoint: "members/activity", empty: "这段时间没有发言记录。", filters: [userFilter, { key: "window_days", label: "统计范围", options: [["1", "最近 1 天"], ["7", "最近 7 天"], ["30", "最近 30 天"]] }], columns: [
    { label: "成员", cell: (item) => who(item.user_id, item.name) }, { label: "发言", cell: (item) => `${item.messages} 条` }, { label: "活跃天数", cell: (item) => `${item.active_days} 天` }] },
  invites: { name: "赠送", endpoint: "members/invites", empty: "没有赠送邀请。", filters: [{ key: "state", label: "状态", options: [["", "全部状态"], ...Object.entries(INVITES)] }], columns: [
    { label: "赠送者", cell: (item) => who(item.sender_id, item.sender_name) }, { label: "接收者", cell: (item) => who(item.recipient_id, item.recipient_name) }, { label: "对象", cell: (item) => `${MODES[item.mode]} ${item.snapshot_name}` },
    { label: "状态", cell: (item) => chip(INVITES[item.state] || item.state, item.state === "pending" ? "warn" : item.state === "accepted" ? "ok" : "plain") }, { label: "发起时间", cell: (item) => time(item.created_at) }] },
  history: { name: "操作历史", endpoint: "history", empty: "没有符合条件的记录。", filters: [userFilter,
    { key: "kind", label: "类型", options: [["", "全部类型"], ["draw", "抽取与指定"], ["steal", "抢夺"], ["force", "强娶"], ["gift", "赠送"], ["divorce", "离婚"], ["member_reconcile", "成员退群"], ["admin", "后台纠错"], ["sentiment_adjust", "AI 评估"]] },
    { key: "outcome", label: "结果", options: [["", "全部结果"], ["success", "成功"], ["failure", "未成功"]] }, { key: "since", label: "从", type: "date" }, { key: "until", label: "到", type: "date" }], columns: [
    { label: "时间", cell: (item) => time(item.created_at) }, { label: "经过", cell: (item) => h("span", {}, item.text, item.reason && h("small", { class: "muted block" }, `理由：${item.reason}`)) },
    { label: "操作人", cell: (item) => (item.actor_type === "qq" ? who(item.actor_id, item.actor_name) : item.actor_name) }, { label: "类型", cell: (item) => item.kind_label.replace("后台：", "") }, { label: "结果", cell: (item) => chip(item.result_label, item.success ? "ok" : "plain") }] },
  sentiment: { name: "AI 评估", endpoint: "history/sentiment", empty: "没有评估记录。评估默认关闭，可在“玩法 → AI”中开启。", filters: [userFilter, { key: "status", label: "结果", options: [["", "全部结果"], ["APPLIED", "已计分"], ["EMPTY", "没有可计分的对话"], ["VOID", "调用异常"]] }], columns: [
    { label: "时间", cell: (item) => time(item.created_at) }, { label: "结果", cell: (item) => chip(item.status_label.split("：")[0], item.status === "VOID" ? "bad" : item.status === "APPLIED" ? "ok" : "plain") },
    { label: "消息", cell: (item) => (item.stats.messages === undefined ? "—" : `${item.stats.messages} 条${item.stats.dropped ? `，丢弃 ${item.stats.dropped} 段` : ""}`) },
    { label: "亲密度变化", cell: adjustments }] },
};

// 每个人名都能点开详情，从评估结果直接进入纠错。
function adjustments(item) {
  if (!item.adjustments.length) return item.status === "VOID" ? "模型超时、限流或输出无法解析，没有改动" : "没有改动";
  return h("ul", { class: "adjustments" }, item.adjustments.map((row) => h("li", {},
    h("button", { class: "link-btn", onclick: () => openMember(row.source_id) }, row.source_name), " → ", h("button", { class: "link-btn", onclick: () => openMember(row.target_id) }, row.target_name),
    h("strong", { class: row.delta < 0 ? "minus" : "plus" }, row.delta > 0 ? ` +${row.delta}` : ` ${row.delta}`), " ",
    button("撤回", () => undoAdjustment(item, row), { class: "link-btn", title: "按这次的变化反向修改亲密度" }))));
}

/** 从一次评估直接纠错：打开发起方，按当前分数预填撤回后的值与理由。 */
async function undoAdjustment(item, row) {
  await openMember(row.source_id);
  if (member?.user_id !== row.source_id) return;
  const current = member.intimacy.find((edge) => edge.user_id === row.target_id) || { user_id: row.target_id, name: row.target_name, given: 0, got: 0 };
  intimacyForm(current, true, { score: Math.max(0, current.given - row.delta), reason: `撤回 ${timeText(item.created_at)} 的 AI 评估（${row.delta > 0 ? "+" : ""}${row.delta}）` });
}

const dayStart = (date, next = false) => { const [y, m, d] = date.split("-").map(Number); return Math.floor(new Date(y, m - 1, d + (next ? 1 : 0)).getTime() / 1000) - (next ? 1 : 0); };

function renderFilters() {
  const current = filters[tab];
  const apply = () => { current.offset = 0; loadList(); };
  const typed = debounce(apply);
  put(filterHost, ...TABS[tab].filters.map((item) => {
    const control = item.options ? select(item.options, current[item.key], (value) => { current[item.key] = value; apply(); })
      : h("input", { type: item.type, value: current[item.key], oninput: (event) => { latestList.cancel(); current[item.key] = event.target.value.trim(); (item.type === "date" ? apply : typed)(); } });
    return field(item.label, control);
  }));
}

async function loadList() {
  const id = scopeId();
  const { offset, ...values } = filters[tab];
  const params = { ...values, scope_id: id, limit: LIMIT, offset };
  if (tab === "history") { params.since = values.since && dayStart(values.since); params.until = values.until && dayStart(values.until, true); }
  main.setAttribute("aria-busy", "true");
  try {
    const page = await latestList(get(TABS[tab].endpoint, params));
    if (page === STALE) return;
    const head = [h("span", {}, `${scope.current.group_name || `群 ${scope.current.group_id}`} · 机器人 ${scope.current.self_id}`)];
    if (tab === "activity") head.push(h("span", {}, `共 ${page.coverage.messages} 条发言`));
    if (tab === "sentiment") head.push(h("span", {}, `近 7 天：已计分 ${page.week.APPLIED || 0} 批，无可计分 ${page.week.EMPTY || 0} 批，调用异常 ${page.week.VOID || 0} 批`));
    put(main, h("div", { class: "table-tools" }, head), page.items.length ? h("div", { class: "query-table" }, table(TABS[tab].columns, page.items)) : h("p", { class: "muted empty-line" }, TABS[tab].empty),
      pager(page, (next) => { filters[tab].offset = next; loadList(); }));
  } catch (error) { put(main, loadFailed(error, loadList)); }
  finally { main.removeAttribute("aria-busy"); }
}

// ── 成员详情与纠错 ──
async function openMember(userId, { quiet = false } = {}) {
  const id = scopeId();
  if (!quiet) {
    put(side, h("div", { class: "card side-card" }, loading()));
    if (innerWidth <= 1100) side.scrollIntoView({ behavior: "smooth" });
  }
  try {
    const data = await latestMember(get("members/detail", { scope_id: id, user_id: userId }));
    if (data === STALE) return;
    member = data;
    renderMember();
  } catch (error) { member = null; put(side, h("div", { class: "card side-card" }, h("h3", {}, "没有找到"), loadFailed(error, () => openMember(userId)))); }
}

function emptySide() {
  member = null;
  latestMember.cancel();
  const number = h("input", { inputMode: "numeric", placeholder: "QQ 号", "aria-label": "QQ 号" });
  put(side, h("div", { class: "card side-card" }, h("h3", {}, "成员详情"), h("p", { class: "muted" }, "点击清单里的名字，查看关系、剩余次数和最近操作，并就地纠错。已经退群的人可以直接填 QQ 号查。"),
    h("form", { class: "inline-form", onsubmit: (event) => { event.preventDefault(); if (/^\d+$/.test(number.value.trim())) openMember(number.value.trim()); else toast("请填写数字 QQ 号。", "bad"); } }, number, h("button", { class: "btn btn-ghost btn-sm", type: "submit" }, "查看"))));
}

const MEMBERSHIP = { present: ["在群里", "ok"], left: ["已退群，只剩历史记录", "warn"], unknown: ["不在成员名单里，只有历史记录", "warn"] };
const remaining = (value) => (value === null ? "不限" : `剩 ${value} 次`);

function renderMember() {
  const { today } = member;
  put(side, h("div", { class: "card side-card" },
    h("div", { class: "member-head" }, h("h3", {}, person(member.name, member.user_id)), button("关闭", emptySide, { class: "link-btn" })),
    h("p", { class: "chips" }, chip(...MEMBERSHIP[member.membership]), member.bot && chip("机器人"), member.closed_options.map((label) => chip(`本人关闭：${label}`))),
    today ? h("p", { class: "hint" }, `次数将于${today.reset_at} 重置 · 待确认赠送：发出 ${today.invites_sent}，收到 ${today.invites_received}`) : h("p", { class: "hint" }, "这个群还没有当前周期。"),
    today?.modes.map(modeBlock),
    detailsBlock("亲密度", member.intimacy.length, intimacyBlock(), true),
    detailsBlock("活跃度", member.activity.days.length, activityBlock()),
    detailsBlock("最近操作", member.operations.length, timeline(member.operations)),
    detailsBlock("纠错记录", member.corrections.length, timeline(member.corrections)),
    h("div", { class: "actions" }, button("在操作历史中查看", () => { filters.history = { ...initial.history, user_id: member.user_id, offset: 0 }; showTab("history"); }),
      button("查看 AI 评估", () => { filters.sentiment = { ...initial.sentiment, user_id: member.user_id, offset: 0 }; showTab("sentiment"); })),
    h("details", { class: "raw-json" }, h("summary", {}, "诊断信息"), h("pre", { class: "query-result" }, JSON.stringify(member, null, 2)))));
}

function detailsBlock(title, count, content, open = false) {
  return h("details", { class: "member-section", open: open && count > 0 }, h("summary", {}, `${title}（${count}）`), content);
}
const timeline = (items) => (items.length ? h("ul", { class: "timeline" }, items.map((item) => h("li", {}, time(item.created_at), h("span", {}, item.text, item.reason && h("small", { class: "muted block" }, `理由：${item.reason}`), item.actor_type === "dashboard" && h("small", { class: "muted block" }, correctionChange(item)))))) : h("p", { class: "muted" }, "没有记录。"));

function correctionChange({ data }) {
  const { before = {}, after = {} } = data;
  return Object.keys(after).filter((key) => before[key] !== undefined && before[key] !== after[key] && typeof after[key] !== "boolean")
    .map((key) => `${{ score: "亲密度", message_count: "消息数", state: "状态", ...COUNTERS }[key] || key}：${before[key]} → ${after[key]}`).join("；");
}

function modeBlock(item) {
  const name = MODES[item.mode];
  const quota = [["normal_draws", `剩 ${item.normal_remaining} 次`]];
  if (item.designated_limit) quota.push(["designated_draws", `剩 ${item.designated_remaining} 次`]);
  if (item.steal_enabled) quota.push(["steal_attempts", remaining(item.steal_remaining) + (item.steal_ready_in ? `，冷却 ${item.steal_ready_in} 秒` : "")], ["stolen_successes", ""]);
  if (item.force_limit) quota.push(["force_attempts", `剩 ${item.force_remaining} 次`]);
  if (item.divorce_enabled) quota.push(["divorces", remaining(item.divorce_remaining)]);
  const counts = quota.filter(([key, note]) => note || item.used[key]);
  return h("section", { class: "status-mode" },
    h("h4", {}, `${name} ${item.enabled ? `${item.held}/${item.capacity}` : "· 玩法已关闭"}`),
    item.enabled && item.draw_block && h("p", { class: "hint" }, `现在不能抽：${item.draw_block}`),
    item.relationships.length ? h("ul", { class: "relation-list" }, item.relationships.map((relation) => h("li", {},
      h("span", {}, h("strong", {}, relation.name), h("small", {}, [SOURCES[relation.source] || relation.source, relation.source_owner_id && `来自 ${relation.source_owner_name}`, relation.protected && "受保护", relation.streak >= 2 && `连续 ${relation.streak} 天`, relation.mutual && "双向奔赴"].filter(Boolean).join(" · "))),
      button("解除", () => correct("relationship_end", `解除 ${member.name} 与 ${relation.name} 的关系`, { relationship_id: relation.id }), { class: "link-btn" })))) : item.enabled && h("p", { class: "muted" }, "还没有关系"),
    h("ul", { class: "counter-list" }, counts.map(([key, note]) => h("li", {}, h("span", {}, COUNTERS[key]), h("span", {}, `已用 ${item.used[key]}${note ? `，${note}` : ""}`),
      item.used[key] > 0 ? button("清零", () => correct("counter_reset", `清零 ${member.name} 的“${name} · ${COUNTERS[key]}”`, { mode: item.mode, user_id: member.user_id, fields: [key] }), { class: "link-btn" }) : h("span", {})))));
}

function intimacyBlock() {
  const add = button("修改与其他人的亲密度", () => intimacyForm());
  if (!member.intimacy.length) return h("div", {}, h("p", { class: "muted" }, "没有亲密度记录。"), add);
  return h("div", {}, table([
    { label: "对方", cell: (item) => h("button", { class: "row-link", onclick: () => openMember(item.user_id) }, h("strong", {}, item.name), item.name !== item.user_id && h("small", {}, item.user_id)) },
    { label: "对 ta", cell: (item) => button(String(item.given), () => intimacyForm(item, true), { class: "link-btn", title: `修改 ${member.name} 对 ${item.name} 的亲密度` }) },
    { label: "对我", cell: (item) => button(String(item.got), () => intimacyForm(item, false), { class: "link-btn", title: `修改 ${item.name} 对 ${member.name} 的亲密度` }) },
  ], member.intimacy.slice(0, 30)), member.intimacy.length > 30 && h("p", { class: "hint" }, "只显示分数最高的 30 人。"), add);
}

function intimacyForm(item, outgoing = true, preset = null) {
  const other = h("input", { inputMode: "numeric", value: item?.user_id || "", readOnly: Boolean(item) });
  const way = select([["out", `${member.name} → 对方`], ["in", `对方 → ${member.name}`]], outgoing ? "out" : "in");
  const score = h("input", { type: "number", min: 0, step: 1, value: preset ? String(preset.score) : item ? String(outgoing ? item.given : item.got) : "" });
  if (item) way.addEventListener("change", () => { score.value = String(way.value === "out" ? item.given : item.got); });
  correct("intimacy_set", `修改亲密度`, () => {
    if (!/^\d+$/.test(other.value.trim())) throw new Error("请填写对方的 QQ 号。");
    if (!/^\d+$/.test(score.value)) throw new Error("分数必须是不小于 0 的整数。");
    const pair = way.value === "out" ? [member.user_id, other.value.trim()] : [other.value.trim(), member.user_id];
    return { source_id: pair[0], target_id: pair[1], score: Number(score.value) };
  }, [field(item ? `对方（${item.name}）` : "对方 QQ 号", other), field("方向", way), field("改为", score, preset ? `现在是 ${item.given}。亲密度是单向的，另一个方向不变。` : "亲密度是单向的，另一个方向不变。")], preset?.reason);
}

function activityBlock() {
  if (!member.activity.enabled) return h("p", { class: "muted" }, "本群没有记录活跃度。");
  if (!member.activity.days.length) return h("p", { class: "muted" }, "最近 30 天没有发言记录。");
  return h("ul", { class: "day-list" }, member.activity.days.map((day) => {
    const detail = h("div", {});
    const box = h("details", { ontoggle: () => { if (box.open && !detail.childElementCount) loadDay(day.date, detail); } }, h("summary", {}, `${day.date} · ${day.messages} 条`), detail);
    return h("li", {}, box);
  }));
}

async function loadDay(date, host) {
  put(host, loading());
  try {
    const { records } = await get("members/activity-day", { scope_id: scopeId(), user_id: member.user_id, date });
    put(host, h("p", { class: "hint" }, records.length === 1 ? "当天只有这一条记录，清空后活跃天数会少一天。" : "只要当天还有一条记录，活跃天数就不变。"),
      h("ul", { class: "counter-list" }, records.slice(0, 200).map((item) => h("li", {}, h("span", {}, item.time), h("span", {}, `${item.message_count} 条`), button("修改", () => {
        const count = h("input", { type: "number", min: 0, step: 1, value: "0" });
        correct("activity_set", `修改 ${member.name} 在 ${date} ${item.time} 的发言数`, () => {
          if (!/^\d+$/.test(count.value)) throw new Error("条数必须是不小于 0 的整数。");
          return { user_id: member.user_id, observed_second: item.observed_second, message_count: Number(count.value) };
        }, [field("改为", count, "填 0 表示删除这一秒的记录。")]);
      }, { class: "link-btn" })))));
  } catch (error) { put(host, loadFailed(error, () => loadDay(date, host))); }
}

/**
 * 一次纠错：填理由 → 服务端核对 → 提交 → 自动回查。对象在打开时就固定为当前群和成员，
 * 切群会关闭对话框；确认框只显示服务端返回的计划。
 */
function correct(action, title, params, controls = [], why = "") {
  const target = scopeId();
  const userId = member.user_id;
  const reason = h("input", { maxLength: 500, required: true, value: why, placeholder: "会写入操作历史，例如：误触" });
  const form = h("form", { onsubmit: async (event) => {
    event.preventDefault();
    try {
      const values = typeof params === "function" ? params() : params;
      const result = await busyButton(event.submitter, "核对中…", () => runPlan(`members.${action}`, { ...values, scope_id: target, reason: reason.value.trim() }, { form, danger: action === "relationship_end" }));
      if (!result) return;
      dialog.close();
      if (scopeId() !== target) return;
      const notice = toast("纠错已完成，下面是最新数据。");
      notice.querySelector(".msg").append(h("details", {}, h("summary", {}, "查看改动"), planSummary(result.plan)));
      await Promise.all([openMember(userId, { quiet: true }), loadList()]);
      side.querySelectorAll(".member-section")[3]?.setAttribute("open", "");
    } catch (error) { toast(error.message || "没有完成纠错。", "bad"); }
  } }, controls, field("理由", reason), h("div", { class: "actions end" }, h("button", { class: "btn btn-ghost", onclick: () => dialog.close() }, "取消"), h("button", { class: "btn btn-primary", type: "submit" }, "下一步：核对")));
  const dialog = h("dialog", { class: "confirm-dialog correction-dialog", "aria-labelledby": "correct-title", onclose: () => dialog.remove() }, h("h3", { id: "correct-title" }, title), form);
  document.body.append(dialog);
  dialog.showModal();
}

// ── 模块 ──
const tabs = h("div", { class: "anchors", role: "tablist", "aria-label": "清单" });
function showTab(name) {
  tab = name;
  latestList.cancel();
  put(tabs, ...Object.entries(TABS).map(([key, item]) => h("button", { role: "tab", "aria-selected": key === tab, onclick: () => showTab(key) }, item.name)));
  renderFilters();
  put(main, loading());
  return loadList();
}

function open() {
  for (const dialog of document.querySelectorAll(".correction-dialog")) dialog.close();
  if (!scope.current) { put(body, needScope("成员、关系、亲密度和历史都按群分开保存。")); return undefined; }
  filterHost = h("div", { class: "filters" });
  main = h("div", {});
  side = h("aside", { class: "side member-side" });
  put(body, tabs, h("div", { class: "layout" }, h("div", { class: "main" }, h("section", { class: "card card-pad filter-card" }, filterHost), h("section", { class: "card query-card" }, main)), side));
  emptySide();
  return showTab(tab);
}

export default {
  mount(host) {
    body = h("div");
    host.append(...sectionHead("成员管理", scopePicker()), body);
  },
  show(params, { scopeStale }) {
    if (params?.tab) tab = params.tab;
    if (!body.childElementCount || scopeStale || params?.tab || (!scope.current) !== !side?.isConnected) return open();
    return undefined;
  },
  scopeChanged() { resetFilters(); return open(); },
  refresh() { if (!scope.current) return undefined; return Promise.all([loadList(), member && openMember(member.user_id, { quiet: true })]); },
};
