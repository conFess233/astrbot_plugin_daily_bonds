// 与后端通信：统一响应与错误、顶部进度线、丢弃迟到的响应。
import { prepareUploadImage } from "./upload-images.js";

export const bridge = window.AstrBotPluginView;

let active = 0;
let timer;
async function withProgress(request) {
  const line = document.getElementById("loading-progress");
  active += 1;
  if (active === 1) timer = setTimeout(() => line.classList.add("on"), 150);
  try { return await request(); }
  finally {
    active -= 1;
    if (!active) { clearTimeout(timer); line.classList.remove("on"); }
  }
}

// 宿主可能已经把 {ok, data} 拆成 data，两种形式都接受。
function unwrap(result) {
  if (result?.ok === false) throw Object.assign(new Error(result.error?.message || result.message || "操作失败"), { code: result.error?.code || result.code });
  return result && typeof result === "object" && result.ok === true && Object.hasOwn(result, "data") ? result.data : result;
}

const clean = (params = {}) => Object.fromEntries(Object.entries(params).filter(([, value]) => value !== "" && value !== null && value !== undefined));

export const get = (endpoint, params) => withProgress(async () => unwrap(await bridge.apiGet(endpoint, clean(params))));
export const post = (endpoint, body = {}) => withProgress(async () => unwrap(await bridge.apiPost(endpoint, body)));
export const download = (endpoint, params, filename) => bridge.download(endpoint, params, filename);

export function upload(endpoint, file) {
  return withProgress(async () => {
    if (endpoint === "catalog/media" || /^catalog\/batches\/[^/]+\/images$/.test(endpoint)) {
      file = await prepareUploadImage(file);
      if (file.size > 12 * 1024 * 1024) throw new Error("压缩后仍超过单张 12 MiB 限制。");
    }
    return unwrap(await bridge.upload(endpoint, file));
  });
}

/**
 * 只认最后一次请求：`await latest(promise)` 在期间又发起新请求或调用 cancel() 时返回 STALE，
 * 调用方直接放弃，不更新界面。
 */
export const STALE = Symbol("stale");
export function createLatest() {
  let sequence = 0;
  const latest = async (request) => {
    const current = ++sequence;
    try {
      const value = await request;
      return current === sequence ? value : STALE;
    } catch (error) {
      if (current !== sequence) return STALE;
      throw error;
    }
  };
  latest.cancel = () => { sequence += 1; };
  return latest;
}

const media = new Map();
/** 角色图缩略图；失败后下次可重试。 */
export function mediaSource(hash, size) {
  const key = `${hash}@${size || ""}`;
  if (!media.has(key)) {
    media.set(key, get(`catalog/media/${encodeURIComponent(hash)}`, { size }).then((data) => data.src).catch((error) => { media.delete(key); throw error; }));
    if (media.size > 600) media.delete(media.keys().next().value);
  }
  return media.get(key);
}
