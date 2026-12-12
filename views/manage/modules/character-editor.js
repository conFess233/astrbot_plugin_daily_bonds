// 角色编辑面板：字段与图片属于同一份草稿，一起保存、一起放弃；切换角色或离开前先处理草稿。
import { createLatest, get, mediaSource, STALE, upload } from "../core/api.js";
import { changed, guard, registerDraft } from "../core/context.js";
import { button, field, h, loadFailed, loading, put, select } from "../core/dom.js";
import { icon } from "../core/icons.js";
import { openLightbox, openSheet, toast } from "../core/motion.js";
import { confirmPlan, preparePlan, runPlan } from "../core/plans.js";
import { bindDropZone, initUploadCompression, runLimited } from "../core/upload-images.js";

export const GENDERS = [["female", "女"], ["male", "男"], ["unspecified", "未指定"]];
export const POOL_MODES = { wife: "老婆池", husband: "老公池" };
// 普通档 3 列最多 5 张，第 6 格为“+N”；加宽后显示全部。
const NORMAL_THUMBS = 5;
const FIELDS = ["id", "name", "gender", "aliases", "enabled", "pool_ids", "images"];
const blank = () => ({ id: "", name: "", gender: "female", aliases: "", enabled: true, pool_ids: [], images: [], revision: 0, provenance: {} });
export const newId = (prefix) => `${prefix}_${crypto.randomUUID().replaceAll("-", "").slice(0, 12)}`;
const splitWords = (text) => text.split(/[,，\n]/).map((item) => item.trim()).filter(Boolean);

/** `pools()` 返回当前角色池；`onSaved()` 在保存或删除后刷新列表；`onOpen(id)` 同步列表选中状态。 */
export function createCharacterEditor({ layout, pools, onSaved, onOpen }) {
  const latest = createLatest();
  const host = h("section", { class: "card side-card catalog-editor" });
  let edit = blank();
  let saved = structuredClone(edit);
  let uploading = 0;
  let gallery;
  let uploads;
  let expand;
  let note;

  const differs = (key) => JSON.stringify(edit[key]) !== JSON.stringify(saved[key]);
  const count = () => FIELDS.filter(differs).length;
  const touch = () => { changed(); note.textContent = imageNote(); };
  const wide = () => layout.classList.contains("wide") && innerWidth > 1100;

  function load(next) {
    edit = next;
    saved = structuredClone(next);
    render();
    changed();
    onOpen(edit.revision ? edit.id : "");
  }

  async function fetchCharacter(id) {
    const item = await latest(get("catalog/character", { id }));
    if (item === STALE) return;
    load({
      id: item.id, name: item.name, gender: item.gender, aliases: item.aliases.join("，"), enabled: item.enabled,
      pool_ids: item.pools.map((pool) => pool.id), images: item.images.map((image) => image.media_hash),
      revision: item.revision, provenance: item.provenance || {},
    });
  }

  async function open(id) {
    if (!await guard(["character"], "打开其他角色")) return;
    put(host, loading());
    if (innerWidth <= 1100) host.scrollIntoView({ behavior: "smooth" });
    try { await fetchCharacter(id); }
    catch (error) { put(host, loadFailed(error, () => open(id))); }
  }

  async function create() {
    if (!await guard(["character"], "新建角色")) return;
    latest.cancel();
    load(blank());
    host.querySelector("[data-first]").focus();
  }

  async function save() {
    if (uploading) { toast("图片还在上传，请等上传完成再保存。", "bad"); return false; }
    if (!edit.name.trim()) { toast("请填写角色名称。", "bad"); host.querySelector("[data-first]")?.focus(); return false; }
    const target = edit;
    let result;
    try {
      const plan = await preparePlan("character.save", {
        id: target.id.trim() || newId("char"), name: target.name.trim(), gender: target.gender, enabled: target.enabled,
        aliases: splitWords(target.aliases), pool_ids: target.pool_ids, image_hashes: target.images,
        provenance: target.provenance, expected_revision: target.revision,
      });
      result = await confirmPlan(plan, { submitNow: true });
    } catch (error) { toast(`角色没有保存：${error.message || "操作失败"}`, "bad"); return false; }
    if (!result) return false;
    // 写入已经成功：先更新本地版本号，之后读取失败也不会在旧版本上继续改。
    Object.assign(target, { id: result.id, revision: result.revision });
    if (edit === target) { saved = structuredClone(target); changed(); }
    toast("角色已保存。");
    try { if (edit === target) await fetchCharacter(result.id); await onSaved(); }
    catch { toast("角色已经保存，但页面没有刷新成功，可点右上角刷新。", "bad"); }
    return true;
  }

  async function remove() {
    try {
      const result = await runPlan("character.delete", { id: edit.id }, { danger: true, confirmLabel: "删除角色" });
      if (!result) return;
      setWide(false);
      load(blank());
      toast("角色已删除。");
      await onSaved();
    } catch (error) { toast(error.message || "没有删除。", "bad"); }
  }

  // ── 图片 ──
  function imageNote() {
    const total = edit.images.length;
    return `${total ? `共 ${total} 张。` : ""}${differs("images") ? "图片改动会随角色一起保存。" : ""}`;
  }

  function setWide(value) {
    layout.classList.toggle("wide", value);
    expand.setAttribute("aria-pressed", String(value));
    expand.setAttribute("aria-label", value ? "收窄面板" : "加宽面板");
    expand.innerHTML = icon(value ? "right" : "left");
    renderImages();
  }

  function takeOut(hash) {
    const target = edit;
    const position = target.images.indexOf(hash);
    target.images = target.images.filter((item) => item !== hash);
    renderImages();
    touch();
    const restore = () => {
      if (edit !== target || target.images.includes(hash)) return;
      target.images.splice(Math.min(position, target.images.length), 0, hash);
      renderImages();
      touch();
    };
    toast("已从草稿移除 1 张图片。", "ok", { action: "撤销", onAction: restore });
  }

  function thumb(hash, removable) {
    const face = h("button", { class: "thumb", disabled: true, data: { hash } }, "读取中…");
    mediaSource(hash).then((src) => {
      put(face, h("img", { src, alt: `${edit.name || "角色"}的图片`, onerror: () => { put(face, "图片无法显示"); face.disabled = true; } }));
      face.disabled = false;
    }).catch(() => put(face, "暂无预览"));
    return h("div", { class: "thumb-wrap" }, face, removable && h("button", { class: "thumb-remove", icon: "x", "aria-label": "移除这张图片", onclick: () => takeOut(hash) }));
  }

  function fill(target, { limit = Infinity, removable = false } = {}) {
    const shown = edit.images.length > limit ? edit.images.slice(0, limit) : edit.images;
    const rest = edit.images.length - shown.length;
    target.textContent = "";
    if (!shown.length) target.append(h("p", { class: "muted" }, "还没有角色图。"));
    target.append(...shown.map((hash) => thumb(hash, removable)));
    if (rest) target.append(h("button", { class: "thumb more-thumbs", "aria-label": `查看其余 ${rest} 张`, onclick: () => (innerWidth <= 1100 ? sheet() : setWide(true)) }, `+${rest}`));
  }

  function renderImages() {
    expand.hidden = !(edit.images.length >= 4 || wide());
    fill(gallery, { limit: wide() ? Infinity : NORMAL_THUMBS, removable: true });
    note.textContent = imageNote();
  }

  function sheet() {
    openSheet(edit.name || "新建角色", (body) => {
      const names = edit.pool_ids.map((id) => pools().find((pool) => pool.id === id)?.name || id);
      const images = h("div", { class: "gallery" });
      fill(images);
      const facts = [["性别", GENDERS.find(([key]) => key === edit.gender)[1]], ["别名", edit.aliases || "无"], ["抽取", edit.enabled ? "已启用" : "已停用"], ["角色池", names.join("、") || "未加入"], ["图片", `${edit.images.length} 张`]];
      body.append(h("dl", { class: "kv" }, facts.flatMap(([term, text]) => [h("dt", {}, term), h("dd", {}, text)])), images);
    });
  }

  async function addImages(entries) {
    const target = edit;
    const tiles = entries.map(({ file }) => uploadTile(file));
    uploads.append(...tiles.map((item) => item.tile));
    uploading += 1;
    const results = await runLimited(entries, 3, ({ file }) => upload("catalog/media", file));
    uploading -= 1;
    let added = 0;
    results.forEach((result, index) => {
      if (!result.ok) { tiles[index].fail(result.error?.message || "上传失败"); return; }
      tiles[index].done();
      if (!target.images.includes(result.value.hash)) { target.images.push(result.value.hash); added += 1; }
    });
    // 上传期间换了角色：图片不归属新打开的角色。
    if (target !== edit) return;
    renderImages();
    touch();
    const failed = results.filter((result) => !result.ok).length;
    if (failed) toast(`${added} 张已加入草稿，${failed} 张失败，原因见图片上的说明。`, "bad");
    else toast(added ? `已加入 ${added} 张图片，保存角色后生效。` : "这些图片已经在角色里。");
  }

  // ── 表单 ──
  // 投放区只建一次：粘贴监听挂在文档上，重复创建会让同一张图上传多次。
  const input = h("input", { type: "file", accept: "image/*", multiple: true, hidden: true });
  const zone = h("label", { class: "drop-zone compact", tabIndex: 0 },
    h("span", { class: "drop-icon", icon: "upload", "aria-hidden": "true" }),
    h("span", {}, h("strong", {}, "添加图片"), h("small", {}, "拖入、粘贴或点击选择，可多选")), input);
  bindDropZone(zone, { input, onFiles: addImages, isBusy: () => uploading > 0, pasteScope: zone });

  function membershipList(host_) {
    const mode = { female: "wife", male: "husband" }[edit.gender];
    // 性别不符的角色池不能加入；已经加入的仍列出，便于移出。
    const usable = pools().filter((pool) => !mode || pool.mode === mode || edit.pool_ids.includes(pool.id));
    host_.textContent = "";
    if (!usable.length) host_.append(h("p", { class: "muted" }, "还没有适合的角色池。"));
    for (const pool of usable) {
      const toggle = (event) => {
        edit.pool_ids = event.target.checked ? [...edit.pool_ids, pool.id] : edit.pool_ids.filter((id) => id !== pool.id);
        touch();
      };
      host_.append(h("label", { class: "check-field" }, h("input", { type: "checkbox", checked: edit.pool_ids.includes(pool.id), onchange: toggle }), `${pool.name}（${POOL_MODES[pool.mode]}）`));
    }
  }

  function render() {
    const text = (key, props) => h("input", { value: edit[key], oninput: (event) => { edit[key] = event.target.value; touch(); }, ...props });
    const membership = h("div", { class: "check-list" });
    membershipList(membership);
    const gender = select(GENDERS, edit.gender, (value) => { edit.gender = value; membershipList(membership); touch(); });
    const enabled = h("input", { type: "checkbox", checked: edit.enabled, onchange: () => { edit.enabled = enabled.checked; touch(); } });
    expand = h("button", { class: "icon-btn", "aria-pressed": String(wide()), "aria-label": wide() ? "收窄面板" : "加宽面板", icon: wide() ? "right" : "left", onclick: () => setWide(!layout.classList.contains("wide")) });
    uploads = h("div", { class: "gallery upload-tiles", "aria-live": "polite" });
    gallery = h("div", { class: "gallery" });
    note = h("p", { class: "side-note" });
    put(host, 
      h("div", { class: "side-head" }, h("h3", {}, edit.revision ? saved.name : "新建角色"), expand, h("button", { class: "icon-btn", "aria-label": "全屏查看", icon: "maximize", onclick: sheet })),
      h("div", { class: "form-grid single" }, field("名称", text("name", { maxLength: 120, data: { first: "" } })), field("性别", gender), field("别名", text("aliases", { placeholder: "多个别名用逗号分隔" }))),
      h("label", { class: "check-field" }, enabled, "启用抽取"),
      zone, note, uploads, gallery,
      h("details", { class: "upload-settings" }, h("summary", {}, "上传压缩设置"), compressionFields()),
      h("fieldset", { class: "pool-membership" }, h("legend", {}, "角色池"), membership),
      h("details", { class: "upload-settings" }, h("summary", {}, "角色 ID"), field("ID", text("id", { maxLength: 64, readOnly: edit.revision > 0, placeholder: "留空自动生成" }), edit.revision ? "新建后不能修改。" : "导入导出时用来识别同一个角色，一般留空即可。")),
      h("div", { class: "actions split" }, button("新建角色", create), edit.revision > 0 && button("删除角色", remove, { class: "btn btn-danger btn-sm" })));
    initUploadCompression();
    renderImages();
  }

  registerDraft("character", {
    get name() { return `角色“${edit.name || "新角色"}”`; },
    count, save, discard: () => load(structuredClone(saved)),
  });
  window.addEventListener("resize", () => { if (innerWidth <= 1100 && layout.classList.contains("wide")) setWide(false); });
  render();
  return {
    host, open, create,
    refreshPools: () => { if (!count()) render(); },
    // 角色可能已在别处删除或随备份恢复消失，读不到就清空面板。
    reload: async () => { if (edit.revision && !count()) await fetchCharacter(edit.id).catch(() => load(blank())); },
    get currentId() { return edit.revision ? edit.id : ""; },
  };
}

export function compressionFields() {
  const input = (key, value, max) => h("input", { type: "number", min: key === "target" ? 0.000001 : 0, max, step: "any", value, data: { uploadSetting: key } });
  return [h("div", { class: "form-grid" }, field("目标大小（MiB）", input("target", 6, 12)), field("压缩质量（%）", input("quality", 80, 100))),
    h("p", { class: "side-note" }, "超过目标大小时在浏览器里压缩为 WebP 并保留透明背景，角色编辑与批量导入共用。")];
}

// 选择后立即显示本地预览与上传状态。
function uploadTile(file) {
  const url = URL.createObjectURL(file);
  const label = h("span", { class: "upload-state" }, "上传中");
  const image = h("img", { alt: "", src: url, onerror: () => image.remove() });
  const tile = h("div", { class: "upload-tile", title: file.name }, image, label);
  const done = () => { tile.remove(); URL.revokeObjectURL(url); };
  return {
    tile, done,
    fail(message) {
      tile.classList.add("failed");
      label.textContent = message;
      tile.append(h("button", { class: "thumb-remove", icon: "x", "aria-label": `关闭 ${file.name} 的错误提示`, onclick: done }));
    },
  };
}

// 缩略图统一通过灯箱查看，在同一网格内左右翻页。
document.addEventListener("click", (event) => {
  const face = event.target.closest(".gallery .thumb[data-hash]");
  if (!face || face.disabled) return;
  const items = [...face.closest(".gallery").querySelectorAll(".thumb[data-hash]:not(:disabled)")];
  openLightbox(items, items.indexOf(face));
});
