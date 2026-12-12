// 工作台：需要处理的事、关键数字、抽取趋势与排行。作用群为空时统计全部群。
import { createLatest, get, STALE } from "../core/api.js";
import { scope, scopeId, scopePicker } from "../core/context.js";
import { button, card, chip, h, loadFailed, loading, put, sectionHead, segmented, time } from "../core/dom.js";
import { countUp } from "../core/motion.js";

const latest = createLatest();
let host;
let openModule;
let days = 14;
let body;

const rate = (success, attempts) => (attempts ? `${Math.round((success / attempts) * 100)}%` : "—");
const shortDate = (date) => `${Number(date.slice(5, 7))}/${Number(date.slice(8, 10))}`;

function tile(label, value, note) {
  const number = h("p", { class: "value" });
  if (typeof value === "number") countUp(number, value); else number.textContent = value;
  return h("article", { class: "stat" }, h("div", { class: "label" }, h("span", {}, label), note && h("span", {}, note)), number);
}

// 取干净的纵轴上限：1、2、5 乘以 10 的幂。
function niceMax(value) {
  if (value <= 4) return 4;
  const power = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 5, 10].find((item) => item * power >= value) * power;
}

function trend(items) {
  const peak = Math.max(0, ...items.map((item) => item.draws));
  if (!peak) return h("p", { class: "muted chart-empty" }, "这段时间还没有成功抽取的记录。");
  const top = niceMax(peak);
  const tooltip = h("div", { class: "chart-tooltip", hidden: true });
  const chart = h("div", { class: "trend-chart" });
  const show = (slot, item) => {
    put(tooltip, h("strong", {}, `${item.draws} 次`), h("span", {}, shortDate(item.date)));
    tooltip.hidden = false;
    const box = slot.getBoundingClientRect();
    const parent = chart.getBoundingClientRect();
    tooltip.style.left = `${Math.min(Math.max(box.left - parent.left + box.width / 2, 40), parent.width - 40)}px`;
  };
  const hide = () => { tooltip.hidden = true; };
  const bars = items.map((item) => {
    const bar = h("span", { class: "trend-bar" });
    bar.style.height = item.draws ? `max(3px, ${(item.draws / top) * 100}%)` : "0";
    const slot = h("button", { class: "trend-slot", "aria-label": `${item.date}：${item.draws} 次`, onpointerenter: () => show(slot, item), onfocus: () => show(slot, item), onpointerleave: hide, onblur: hide }, bar);
    return slot;
  });
  const lines = [1, 0.5, 0].map((ratio) => {
    const line = h("div", { class: "trend-grid" }, h("span", { class: "trend-tick" }, Math.round(top * ratio)));
    line.style.bottom = `${ratio * 100}%`;
    return line;
  });
  chart.append(h("div", { class: "trend-plot" }, lines, h("div", { class: "trend-bars" }, bars)),
    h("div", { class: "trend-axis" }, [items[0], items[Math.floor((items.length - 1) / 2)], items.at(-1)].map((item) => h("span", {}, shortDate(item.date)))), tooltip);
  return chart;
}

function bars(rows, empty) {
  if (!rows.length) return h("p", { class: "muted chart-empty" }, empty);
  const peak = Math.max(...rows.map((row) => row.value));
  return h("div", { class: "rank-bars" }, rows.map((row) => {
    const fill = h("span", { class: "rank-bar-fill" });
    fill.style.width = `${(row.value / peak) * 100}%`;
    return h("div", { class: "rank-bar" }, h("span", { class: "rank-bar-name", title: row.name }, row.name), h("span", { class: "rank-bar-track" }, fill), h("span", { class: "rank-bar-value" }, row.value));
  }));
}

/** 只列出确实要处理的事；每条都带直达入口。 */
function todos(overview) {
  const items = [];
  const add = (text, label, name, params, tone = "warn") => items.push(h("li", {}, chip(tone === "bad" ? "异常" : "待处理", tone), h("span", {}, text), button(label, () => openModule(name, params))));
  const { catalog } = overview;
  if (!overview.scopes) add("还没有群。把机器人拉进群并发一条消息，群就会出现在这里。", "查看准入", "groups", undefined);
  if (!catalog.characters) add("角色库是空的，“今日老婆 / 老公”没有可抽的角色。", "去添加", "catalog");
  else if (catalog.enabled_characters > catalog.enabled_with_images) add(`${catalog.enabled_characters - catalog.enabled_with_images} 个启用的角色没有图片，群里只会发文字。`, "查看", "catalog", { status: "missing_images" });
  if (overview.enabled_pool_count === 0) add("这个群没有启用任何角色池，抽不到角色。", "选择角色池", "rules", { path: "modes.wife.pool_ids" });
  if (overview.failed_notifications) add(`${overview.failed_notifications} 条群通知没有发送成功。`, "查看历史", scopeId() ? "members" : "groups", scopeId() ? { tab: "history" } : undefined, "bad");
  if (overview.failed_jobs) add(`${overview.failed_jobs} 个维护任务失败。`, "查看", "system", undefined, "bad");
  return items;
}

function recent(page) {
  if (!page.items.length) return h("p", { class: "muted" }, "还没有操作记录。");
  return h("ul", { class: "timeline" }, page.items.map((item) => h("li", {}, time(item.created_at), h("span", {}, item.text))));
}

async function load() {
  put(body, loading());
  const id = scopeId();
  try {
    const data = await latest(Promise.all([
      get("diagnostics/overview", { scope_id: id }), get("diagnostics/dashboard", { scope_id: id, days }),
      id ? get("history", { scope_id: id, limit: 8 }) : null,
    ]));
    if (data === STALE) return;
    render(...data);
  } catch (error) { put(body, loadFailed(error, load)); }
}

function render(overview, dashboard, history) {
  const { totals } = dashboard;
  const list = todos(overview);
  const period = overview.current_period;
  const range = segmented([[7, "7 天"], [14, "14 天"], [30, "30 天"]], days, (next) => { days = next; load(); }, "统计范围");
  put(body, 
    h("div", { class: "stats" },
      tile(`成功抽取 · ${days} 天`, totals.draws), tile("参与人数", totals.active_users),
      tile("抢夺成功率", rate(totals.steal_success, totals.steal_attempts), `${totals.steal_success}/${totals.steal_attempts}`),
      tile("强娶成功率", rate(totals.force_success, totals.force_attempts), `${totals.force_success}/${totals.force_attempts}`)),
    h("div", { class: "layout" },
      h("div", { class: "main" },
        card("抽取趋势", null, [trend(dashboard.trend), h("details", { class: "dashboard-table" }, h("summary", {}, "以表格查看"),
          h("table", { class: "dashboard-data" }, h("thead", {}, h("tr", {}, h("th", {}, "日期"), h("th", {}, "成功抽取"))), h("tbody", {}, dashboard.trend.map((item) => h("tr", {}, h("td", {}, item.date), h("td", {}, item.draws))))))], range),
        card("角色热度", "累计获得次数，不随统计范围变化", bars(dashboard.characters, "还没有人获得过角色。")),
        !scope.current && card("活跃的群", "统计范围内的操作次数", bars(dashboard.groups, "这段时间没有群使用过。"))),
      h("aside", { class: "side" },
        h("div", { class: "card side-card" }, h("h3", {}, "需要处理"), list.length ? h("ul", { class: "todo-list" }, list) : h("p", { class: "muted" }, "没有需要处理的事。"),
          h("div", { class: "divider" }),
          h("dl", { class: "kv" },
            !scope.current && [h("dt", {}, "群"), h("dd", {}, `${overview.scopes} 个`)],
            h("dt", {}, "进行中的关系"), h("dd", {}, overview.active_relationships), h("dt", {}, "待确认赠送"), h("dd", {}, overview.pending_invites),
            h("dt", {}, "角色"), h("dd", {}, `${overview.catalog.characters} 个`), period && [h("dt", {}, "下次重置"), h("dd", {}, time(period.ends_at))]),
          history && [h("div", { class: "divider" }), h("h4", {}, "最近操作"), recent(history), button("查看全部", () => openModule("members", { tab: "history" }))]))));
}

export default {
  mount(element, context) {
    host = element;
    openModule = context.openModule;
    body = h("div");
    host.append(...sectionHead("工作台", scopePicker("全部群")), body);
  },
  show(_params, { scopeStale }) { if (!body.childElementCount || scopeStale) return load(); return undefined; },
  scopeChanged: load,
  refresh: load,
};
