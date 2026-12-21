// Chat only. Read what Edge rendered, without screen capture or a second image request.
import {realpathSync} from "node:fs";
import {pathToFileURL} from "node:url";
import {main} from "./edge_reader.mjs";
import {titlePreview} from "./browser_text.mjs";
import {destination} from "./edge_chat.mjs";

const responses = new WeakMap();
function images(url) {
  return /^(?:[a-z0-9-]+\.)+(?:rednotecdn|xhscdn)\.com$/.test(url.hostname) ||
    url.hostname === "ci.xiaohongshu.com";
}

function start(page, accept = images) {
  if (responses.has(page)) {
    responses.get(page).clear();
    return;
  }
  const seen = new Map();
  responses.set(page, seen);
  page.on("response", res => {
    if (res.request().resourceType() === "image" && res.ok() && accept(new URL(res.url())))
      seen.set(res.url(), res);
  });
}

export async function photos(page, sources, limit) {
  const found = [];
  for (const src of new Set(sources)) {
    const res = responses.get(page)?.get(src);
    if (!res || !/^image\/(?:jpeg|png|webp|avif)(?:;|$)/i.test(res.headers()["content-type"]) ||
        Number(res.headers()["content-length"]) > 4_000_000) continue;
    const buf = await res.body().catch(() => null);
    if (buf?.length && buf.length <= 4_000_000) found.push(buf);
    if (found.length === limit) break;
  }
  return found;
}

async function link(card, site) {
  if (site !== "xiaohongshu") throw Error("invalid site");
  // Some cards mount their image only after the title and link appear.
  await card.locator("a.cover img, .cover img, img.cover").first().evaluate(async img => {
    if (!img.complete || !img.naturalWidth)
      await new Promise(resolve => {
        img.addEventListener("load", resolve, {once:true});
        setTimeout(resolve, 900);
      });
  }, undefined, {timeout:1250}).catch(()=>{});
  // Bind cover, label and link from a single snapshot of this result.
  return card.evaluate(el => {
    const img = el.querySelector("a.cover img, .cover img, img.cover") || el.querySelector(".cover");
    const source = img && (img.currentSrc || img.src || getComputedStyle(img).backgroundImage.match(/^url\("(.+)"\)$/)?.[1]);
    const likes = el.querySelector(".footer .like-wrapper .count, .footer .like-wrapper")?.innerText;
    return {hrefs:[...el.querySelectorAll("a[href]")].filter(a=>a.getClientRects().length)
      .slice(0,10).map(a=>a.href), title:el.querySelector(".footer .title, a.title")?.innerText,
      likes:likes?.trim().slice(0,16) || "", cover:img?.getClientRects().length && source || ""};
  }, undefined, {timeout:500}).catch(() => null);
}

export function allowed(req, page, spec, slot) {
  const url = new URL(req.url());
  if (!slot || req.method() !== "GET" || req.redirectedFrom() || req.frame() !== page.mainFrame() ||
      url.protocol !== "https:" || url.username || url.password || url.port) return false;
  if (req.isNavigationRequest()) {
    if (slot.used || url.href !== slot.target.href) return false;
    slot.used = true;
    return true;
  }
  if (!slot.used) return false;
  const resource = req.resourceType();
  if (["stylesheet", "script", "font"].includes(resource)) return spec.static.includes(url.hostname);
  if (resource === "image") return images(url);
  // Only the site's own read of comments for the currently open note.
  const ids = url.searchParams.getAll("note_id");
  return ["xhr","fetch"].includes(resource) && url.hostname === "webapi.rednote.com" &&
    /^\/api\/sns\/web\/v[12]\/comment\/(?:sub\/)?page$/.test(url.pathname) &&
    ids.length === 1 && ids[0] === slot.target.citation.split("/").filter(Boolean).at(-1);
}

const root = "#noteContainer, .note-container";
const blocked = ".login-container, .login-modal, .captcha-container, #captcha, [role=dialog] form";
// A note can switch between the validated search and explore paths in-place.
// The initial GET still has to match the exact link, including its parameters.
export function sameNote(target, href) {
  const current = destination("xiaohongshu", href);
  const id = note => note.citation.split("/").filter(Boolean).at(-1);
  return !!current && id(current) === id(target);
}

async function readPage(page, target, timeout) {
  const res = await page.goto(target.href, {waitUntil:"domcontentloaded",timeout});
  if ([401,403,412,429].includes(res?.status())) return {status:"restricted"};
  const exact = () => sameNote(target, page.url());
  if (!res?.ok() || res.request().redirectedFrom() || !exact()) return {status:"navigation"};
  const note = page.locator(root).filter({visible:true}).first();
  await note.waitFor({timeout:1200}).catch(()=>{});
  if (!await note.isVisible()) return {status:"no_content"};
  // Give the native comment list and the carousel time to populate.
  await note.locator(".comment-item .content, .comments-container .end-container")
    .first().waitFor({timeout:1500}).catch(()=>{});
  await note.locator(".comments-container").first().scrollIntoViewIfNeeded({timeout:350}).catch(()=>{});
  await page.waitForFunction(() => {
    const list = document.querySelectorAll(".note-slider-img, .swiper-slide img, .note-slider img");
    return !list.length || Array.from(list).slice(0,3).every(i => i.complete);
  }, undefined, {timeout:800}).catch(()=>{});
  if (!exact()) return {status:"navigation"};
  if (await page.locator(blocked).filter({visible:true}).count()) return {status:"restricted"};
  const data = await note.evaluate(el => {
    const visible = node => node.getClientRects().length && node.checkVisibility({checkVisibilityCSS:true});
    const pick = (parent, selector, n) => {
      const match = Array.from(parent.querySelectorAll(selector)).find(visible);
      return (match?.innerText || "").replace(/\s+/gu," ").trim().slice(0,n);
    };
    const count = cls => {
      const wrapper = [...el.querySelectorAll(cls)].find(node=>visible(node) && !node.closest(".comment-item, .comments-container"));
      return wrapper ? (pick(wrapper,".count",16) || wrapper.innerText.trim().slice(0,16)) : "";
    };
    const comments = [];
    for (const item of el.querySelectorAll(".comment-item")) {
      if (!visible(item)) continue;
      const text = pick(item,".content, .comment-content",300);
      if (text) comments.push({text,likes:pick(item,".like-wrapper .count, .like-wrapper",16),
        reply:!!item.closest(".sub-comment, .reply-container, .sub-comments, .reply-list")});
      if (comments.length >= 12) break;
    }
    const sources = [...el.querySelectorAll(".note-slider-img, .note-slider-img img, .swiper-slide img, " +
      ".note-slider img, .slider-container img, .video-container img.poster")]
      .filter(i => visible(i) && !i.closest(".comment-item, .author"))
      .map(i => i instanceof HTMLImageElement ? (i.complete && i.naturalWidth >= 96 && i.currentSrc) :
        getComputedStyle(i).backgroundImage.match(/^url\("(.+)"\)$/)?.[1]).filter(Boolean).slice(0,24);
    return {body:pick(el,"#detail-desc, .note-content .desc",1800),
      heading:pick(el,"#detail-title, .note-content .title"),
      likes:count(".like-wrapper"), collects:count(".collect-wrapper"), total:count(".chat-wrapper"),
      comments, sources};
  }, undefined, {timeout:800});
  const {sources,...fields} = data;
  fields.heading = titlePreview(fields.heading);
  const gallery = await photos(page,sources,4);
  if (!exact()) return {status:"navigation"};
  return {...fields,gallery,status:fields.body || gallery.length || fields.comments.length || fields.heading ?
    "opened" : "no_content"};
}

// Discard the site document before decoding. Only resized JPEG pixels leave the helper.
export async function encode(page, buffer, size) {
  if (!buffer || page.url() !== "about:blank") return "";
  return page.evaluate(async ({data,size}) => {
    const bytes = Uint8Array.from(atob(data), c=>c.charCodeAt(0));
    const image = await createImageBitmap(new Blob([bytes]));
    const factor = Math.min(1,size / Math.max(image.width,image.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1,Math.round(image.width*factor));
    canvas.height = Math.max(1,Math.round(image.height*factor));
    canvas.getContext("2d").drawImage(image,0,0,canvas.width,canvas.height);
    image.close();
    for (const q of [.84,.65,.44]) {
      const url = canvas.toDataURL("image/jpeg",q);
      if (url.length <= 245000 && url.startsWith("data:image/jpeg;base64,")) return url;
    }
    return "";
  }, {data:buffer.toString("base64"),size}).catch(()=>"");
}

async function open(context,page,site,spec,rows,links,searchRoute) {
  let slot = null;
  const targets = [], media = [];
  for (const [i,row] of rows.entries()) {
    const item = links[i];
    const match = titlePreview((item?.title || "").replace(/\p{Cf}/gu,"").replace(/\s+/gu," ").trim()) === row.title;
    const target = match && item.hrefs.map(h=>destination(site,h)).find(Boolean);
    targets.push(target);
    media.push({cover:match && (await photos(page,[item.cover],1))[0], gallery:[]});
    Object.assign(row,{url:target?.citation || "",body:"",visual:{status:target?"timeout":"no_link",
      searchLikes:match ? item.likes : "",cover:"",gallery:[],comments:[]}});
  }
  await context.route("**/*",async route => {
    let ok = false;
    try { ok = allowed(route.request(), page, spec, slot); } catch {}
    await (ok ? route.fallback() : route.abort()).catch(()=>{});
  });
  await context.unroute("**/*",searchRoute);
  const deadline = Date.now()+21500;
  for (const [i,target] of targets.entries()) {
    if (!target || deadline-Date.now()<2400) continue;
    responses.get(page).clear();
    slot = {target,used:false};
    try {
      const {body="",gallery=[],...fields} = await readPage(page,target,Math.min(5500,deadline-Date.now()));
      rows[i].body = body;
      Object.assign(rows[i].visual,fields);
      media[i].gallery = gallery;
    } catch (error) {
      rows[i].visual.status = error.name === "TimeoutError" ? "timeout" : "navigation";
    } finally { slot = null; }
  }
  await context.setOffline(true);
  if (!await page.goto("about:blank",{timeout:1200}).then(()=>true,()=>false)) return;
  for (const [i,{cover,gallery}] of media.entries()) {
    const visual = rows[i].visual;
    visual.cover = await encode(page,cover,560);
    for (const photo of gallery) {
      const url = await encode(page,photo,1024);
      if (url) visual.gallery.push(url);
    }
  }
}

export const rednote = {start,images,link,open};
if (process.argv[1] && import.meta.url.toLowerCase() === pathToFileURL(realpathSync(process.argv[1])).href.toLowerCase()) main(rednote);
