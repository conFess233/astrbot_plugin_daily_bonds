// 角色管理：角色列表与批量操作、角色池、角色包导入与仓库同步。
import { createLatest, get, mediaSource, STALE } from "../core/api.js";
import { button, card, chip, debounce, field, h, loadFailed, loading, pager, put, sectionHead, segmented, select } from "../core/dom.js";
import { busyButton, toast } from "../core/motion.js";
import { runPlan } from "../core/plans.js";
import { createImportPanel, createSyncPanel } from "./catalog-import.js";
import { createCharacterEditor, GENDERS, newId, POOL_MODES } from "./character-editor.js";

const LIMIT = 60;
const COVER_SIZE = 320;
const latest = createLatest();
const state = { pools: [], page: null, offset: 0, filter: { q: "", pool: "", gender: "", status: "" }, batch: false, selected: new Set() };
const genderName = Object.fromEntries(GENDERS);

// ── 封面：进入视口后再加载，最多同时请求 4 张 ──
const queue = [];
let running = 0;
function pump() {
  while (running < 4 && queue.length) {
    const { hash, image, frame } = queue.shift();
    if (!image.isConnected) continue;
    running += 1;
    mediaSource(hash, COVER_SIZE).then((src) => { image.src = src; }).catch(() => frame.classList.add("broken"))
      .finally(() => { frame.classList.remove("loading"); running -= 1; pump(); });
  }
}
const observer = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    observer.unobserve(entry.target);
    queue.push(entry.target.request);
  }
  pump();
}, { rootMargin: "200px" });

function cover(item) {
  if (!item.cover_hash) return h("span", { class: "character-cover empty" }, h("span", { class: "cover-initial" }, (item.name || "?").trim().slice(0, 1)));
  const image = h("img", { alt: "", decoding: "async" });
  const frame = h("span", { class: "character-cover loading" }, image);
  frame.request = { hash: item.cover_hash, image, frame };
  observer.observe(frame);
  return frame;
}

// ── 列表 ──
const chips = h("div", { class: "pool-chips", role: "group", "aria-label": "按角色池筛选" });
const overview = h("div", { class: "pool-overview", hidden: true });
const batchBar = h("div", { class: "batch-bar", hidden: true });
const grid = h("div", { class: "character-grid" });
const foot = h("div");
const summary = h("p", { class: "hint" });
const refill = button("补下内置角色的图片", fetchImages, { class: "link-btn", hidden: true });
const poolsHost = h("div");
const panels = {};
let editor;
let syncPanel;
let batchImages;
let batchToggle;
let statusSelect;
let openModule;

async function loadPools() {
  state.pools = await get("catalog/pools");
  const { pool } = state.filter;
  if (pool && pool !== "-" && !state.pools.some((item) => item.id === pool)) state.filter.pool = "";
  renderPools();
  editor.refreshPools();
}

async function loadCharacters() {
  if (!state.page) put(grid, loading());
  try {
    const page = await latest(get("catalog/characters", { ...state.filter, limit: LIMIT, offset: state.offset }));
    if (page === STALE) return;
    if (state.offset && !page.items.length && page.total) {
      state.offset = Math.floor((page.total - 1) / LIMIT) * LIMIT;
      await loadCharacters();
      return;
    }
    state.page = page;
    renderList();
  } catch (error) { state.page = null; put(grid, loadFailed(error, loadCharacters)); }
}

// 角色池名称要先到位，角色卡片才能显示池名。
const loadAll = async () => { await loadPools(); await loadCharacters(); };
function setFilter(change) { Object.assign(state.filter, change); state.offset = 0; return loadCharacters(); }

function poolChip(label, value, count) {
  return h("button", { class: "pool-chip", "aria-pressed": String(state.filter.pool === value), onclick: () => setFilter({ pool: value }) }, label, count !== undefined && h("span", { class: "pool-count" }, count));
}

function renderList() {
  const { items, stats } = state.page;
  const groups = Object.entries(POOL_MODES).map(([mode, label]) => {
    const pools = state.pools.filter((pool) => pool.mode === mode);
    return pools.length ? h("span", { class: "pool-chip-group" }, h("span", { class: "pool-chip-label" }, label), pools.map((pool) => poolChip(pool.name, pool.id, pool.character_count))) : "";
  });
  put(chips, poolChip("全部角色", ""), ...groups, poolChip("未加入角色池", "-"));
  const pool = state.pools.find((item) => item.id === state.filter.pool);
  overview.hidden = !pool;
  if (pool) put(overview, h("div", { class: "pool-overview-title" }, h("strong", {}, pool.name), chip(POOL_MODES[pool.mode])), button("编辑角色池", () => poolDialog(pool)));
  put(grid, ...items.map(characterCard));
  if (!items.length) {
    const filtered = Object.values(state.filter).some(Boolean);
    grid.append(h("p", { class: "muted character-empty" }, filtered ? "没有符合条件的角色。" : "还没有角色。可以新建、批量导入图片，或在“导入与同步”里获取。"));
  }
  summary.textContent = [`${stats.total} 个角色`, stats.missing_images && `${stats.missing_images} 个缺少图片`, stats.disabled && `${stats.disabled} 个已停用`].filter(Boolean).join(" · ");
  refill.hidden = !stats.missing_images;
  put(foot, pager(state.page, (offset) => { state.offset = offset; loadCharacters(); }));
  renderBatch();
}

async function fetchImages() {
  try {
    const result = await busyButton(refill, "下载中…", () => runPlan("catalog.fetch_images", {}, { confirmLabel: "开始下载" }));
    if (!result) return;
    toast(`已补下 ${result.downloaded} 张图片${result.failed ? `，${result.failed} 张没有成功，可稍后重试` : ""}。`, result.failed ? "bad" : "ok");
    await Promise.all([loadAll(), editor.reload()]);
  } catch (error) { toast(error.message, "bad"); }
}

function characterCard(item) {
  const names = item.pool_ids.map((id) => state.pools.find((pool) => pool.id === id)?.name || id).join("、") || "未加入角色池";
  const pressed = () => (state.batch ? state.selected.has(item.id) : editor.currentId === item.id);
  const node = h("button", {
    class: `character-card${item.enabled ? "" : " disabled"}${state.batch && pressed() ? " selected" : ""}`,
    "aria-pressed": String(pressed()), title: item.aliases.length ? `别名：${item.aliases.join("、")}` : "", data: { id: item.id },
    onclick: () => {
      if (!state.batch) { editor.open(item.id); return; }
      if (!state.selected.delete(item.id)) state.selected.add(item.id);
      node.classList.toggle("selected", pressed());
      node.setAttribute("aria-pressed", String(pressed()));
      renderBatch();
    },
  }, cover(item), h("span", { class: "character-info" }, h("strong", {}, item.name),
    h("span", { class: "character-tags" }, chip(genderName[item.gender]), item.image_count ? chip(`${item.image_count} 张图`) : chip("缺少图片", "warn"), !item.enabled && chip("已停用", "bad")),
    h("small", { class: "character-pools", title: names }, names)));
  return node;
}

function markOpen(id) {
  if (state.batch) return;
  for (const node of grid.querySelectorAll(".character-card")) node.setAttribute("aria-pressed", String(node.dataset.id === id));
}

// ── 批量操作：选择跨页、跨筛选保留 ──
let batchPool = "";
function renderBatch() {
  batchBar.hidden = !state.batch;
  batchToggle.textContent = state.batch ? "退出批量" : "批量操作";
  batchToggle.setAttribute("aria-pressed", String(state.batch));
  const none = !state.selected.size;
  const pools = select(state.pools.map((pool) => [pool.id, `${pool.name}（${POOL_MODES[pool.mode]}）`]), batchPool, (value) => { batchPool = value; }, { "aria-label": "角色池" });
  if (!batchPool && pools.options.length) pools.selectedIndex = 0;
  const run = (label, action) => button(label, (event) => runBatch(event.currentTarget, action, pools.value), { class: "btn btn-tonal btn-sm", disabled: none });
  put(batchBar, h("span", { class: "batch-count", role: "status" }, none ? "点击角色进行选择" : `已选 ${state.selected.size} 个角色`),
    button("全选本页", () => { for (const item of state.page.items) state.selected.add(item.id); renderList(); }),
    button("清除选择", () => { state.selected.clear(); renderList(); }),
    h("span", { class: "batch-actions" }, run("启用", "enable"), run("停用", "disable"), pools, run("加入", "add_pool"), run("移出", "remove_pool")));
}

async function runBatch(control, action, poolId) {
  const params = { ids: [...state.selected], action };
  if (action.endsWith("_pool")) {
    if (!poolId) { toast("请先新建角色池。", "bad"); return; }
    params.pool_id = poolId;
  }
  try {
    const result = await busyButton(control, "核对中…", () => runPlan("character.batch", params));
    if (!result) return;
    const mismatched = result.mismatched.length;
    toast(`${[`已更新 ${result.updated} 个`, result.unchanged && `${result.unchanged} 个不用改`, mismatched && `${mismatched} 个性别与角色池不符，没有加入`].filter(Boolean).join("，")}。`, mismatched ? "bad" : "ok");
    state.selected.clear();
    await Promise.all([loadAll(), editor.reload()]);
  } catch (error) { toast(error.message, "bad"); }
}

// ── 角色池 ──
function renderPools() {
  const row = (pool) => h("li", {}, h("span", {}, pool.name), h("small", {}, `${POOL_MODES[pool.mode]} · ${pool.character_count} 个角色`),
    button("查看角色", () => { showTab("characters"); setFilter({ pool: pool.id }); }), button("编辑", () => poolDialog(pool)), button("删除", () => removePool(pool)));
  put(poolsHost, card("角色池", "新建后，在“玩法”里选择哪些群使用它",
    state.pools.length ? h("ul", { class: "access-list" }, state.pools.map(row)) : h("p", { class: "muted" }, "还没有角色池。"), button("新建角色池", () => poolDialog())));
}

async function removePool(pool) {
  try {
    if (!await runPlan("pool.delete", { id: pool.id }, { danger: true, confirmLabel: "删除角色池" })) return;
    toast("角色池已删除。");
    await loadAll();
  } catch (error) { toast(error.message, "bad"); }
}

function poolDialog(pool) {
  const name = h("input", { maxLength: 120, required: true, value: pool?.name || "" });
  const mode = select([["wife", "老婆池（女角色）"], ["husband", "老公池（男角色）"]], pool?.mode || "wife");
  const id = h("input", { maxLength: 64, value: pool?.id || "", readOnly: Boolean(pool), placeholder: "留空自动生成" });
  const submit = async (event) => {
    event.preventDefault();
    try {
      const result = await busyButton(event.submitter, "保存中…", () => runPlan("pool.save", {
        id: id.value.trim() || newId("pool"), name: name.value.trim(), mode: mode.value,
        character_ids: pool?.character_ids ? pool.character_ids.split("\x1f") : [], expected_revision: pool?.revision || 0,
      }, { submitNow: true }));
      if (!result) return;
      dialog.close();
      if (pool) toast("角色池已保存。");
      else toast("角色池已新建，默认不启用。", "ok", { action: "去启用", onAction: () => openModule("rules", { path: `modes.${mode.value}.pool_ids` }) });
      await loadAll();
    } catch (error) { toast(error.message, "bad"); }
  };
  const form = h("form", { onsubmit: submit }, field("名称", name), field("类型", mode),
    h("details", { class: "upload-settings" }, h("summary", {}, "角色池 ID"), field("ID", id, pool ? "新建后不能修改。" : "导入导出时用来识别同一个角色池。")),
    h("div", { class: "actions end" }, h("button", { class: "btn btn-ghost", onclick: () => dialog.close() }, "取消"), h("button", { class: "btn btn-primary", type: "submit" }, "保存")));
  const dialog = h("dialog", { class: "confirm-dialog", "aria-labelledby": "pool-title", onclose: () => dialog.remove() }, h("h3", { id: "pool-title" }, pool ? "编辑角色池" : "新建角色池"), form);
  document.body.append(dialog);
  dialog.showModal();
}

// ── 模块 ──
const TABS = { characters: "角色", pools: "角色池", import: "导入与同步" };
const tabs = h("div", { class: "anchors", role: "tablist", "aria-label": "角色管理" });
function showTab(name) {
  put(tabs, ...Object.entries(TABS).map(([key, text]) => h("button", { role: "tab", "aria-selected": String(key === name), onclick: () => showTab(key) }, text)));
  for (const [key, panel] of Object.entries(panels)) panel.hidden = key !== name;
  // 第一次打开时才联网检查仓库。
  if (name === "import") syncPanel.open();
}

async function openBatch() {
  if (!batchImages) {
    const { createBatchImages } = await import("./batch-images.js");
    batchImages = createBatchImages({ onImported: () => Promise.all([loadAll(), editor.reload()]) });
  }
  await batchImages.open();
}

export default {
  async mount(host, context) {
    openModule = context.openModule;
    const layout = h("div", { class: "layout" });
    editor = createCharacterEditor({ layout, pools: () => state.pools, onSaved: loadAll, onOpen: markOpen });
    const importPanel = createImportPanel({ onImported: loadAll });
    syncPanel = createSyncPanel({ onSynced: loadAll });
    const typed = debounce(loadCharacters);
    const search = h("input", { type: "search", placeholder: "名称、别名或 ID", "aria-label": "搜索角色", oninput: () => {
      latest.cancel();
      state.filter.q = search.value.trim();
      state.offset = 0;
      typed();
    } });
    statusSelect = select([["", "全部状态"], ["missing_images", "缺少图片"], ["disabled", "已停用"]], "", (value) => setFilter({ status: value }), { "aria-label": "按状态筛选" });
    batchToggle = button("批量操作", () => { state.batch = !state.batch; state.selected.clear(); renderList(); });
    const genders = segmented([["", "全部"], ["female", "女"], ["male", "男"]], "", (value) => setFilter({ gender: value }), "按性别筛选");
    layout.append(h("div", { class: "main" }, h("section", { class: "card card-pad" },
      h("div", { class: "catalog-filters" }, search, genders, statusSelect, batchToggle), chips, overview, batchBar, h("div", { class: "actions split" }, summary, refill), grid, foot)),
    h("aside", { class: "side" }, editor.host));
    Object.assign(panels, { characters: layout, pools: poolsHost, import: h("div", { class: "main" }, importPanel.host, syncPanel.host) });
    host.append(...sectionHead("角色管理", button("批量导入图片", openBatch, { icon: "image" }),
      button("新建角色", () => { showTab("characters"); editor.create(); }, { class: "btn btn-primary btn-sm" })), tabs, ...Object.values(panels));
    showTab("characters");
    await loadAll();
  },
  async show(params) {
    if (params?.status !== undefined) { showTab("characters"); statusSelect.value = params.status; await setFilter({ status: params.status }); }
    // 图片文件丢失时角色仍登记着图片，列表里看不出来，由运行检查带过来。
    if (params?.refill) refill.hidden = false;
    if (params?.batch) await openBatch();
  },
  refresh: () => Promise.all([loadAll(), editor.reload()]),
};
