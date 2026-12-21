// One ordinary result navigation in the same Edge tab. Never accept a URL from a model.
import {main} from "./edge_reader.mjs";
import {realpathSync} from "node:fs";
import {pathToFileURL} from "node:url";

export const pages = {
  bilibili: ["www.bilibili.com", /^\/video\/(?:BV[A-Za-z0-9]{10}|av[0-9]{1,14})\/?$/,
    "#v_desc .basic-desc-info, #v_desc .desc-info-text, .video-desc-container .desc-info-text"],
  youtube: ["www.youtube.com", /^\/watch$/,
    "ytd-watch-metadata #description-inline-expander, ytd-watch-metadata #description-text"],
  xiaohongshu: ["www.rednote.com", /^\/(?:explore|search_result|discovery\/item)\/[a-f0-9]{24}\/?$/i,
    "#noteContainer #detail-desc, .note-container #detail-desc, .note-content #detail-desc, .note-content .desc"],
  reddit: ["www.reddit.com", /^\/r\/[A-Za-z0-9_]+\/comments\/[a-z0-9]+(?:\/[A-Za-z0-9_-]+)?\/?$/,
    "main shreddit-post [slot='text-body'], main shreddit-post [id$='-post-rtjson-content']"],
  x: ["x.com", /^\/[A-Za-z0-9_]{1,15}\/status\/[0-9]{5,22}\/?$/,
    'main [data-testid="primaryColumn"] article [data-testid="tweetText"]'],
};

export function destination(site, href) {
  if (!Object.hasOwn(pages, site) || typeof href !== "string" || href.length > 2048) return null;
  const [host, path] = pages[site];
  let url;
  try { url = new URL(href); } catch { return null; }
  if (url.origin !== "https://" + host || url.username || url.password || !path.test(url.pathname)) return null;
  url.hash = "";
  if (site === "youtube") {
    const values = url.searchParams.getAll("v");
    if (values.length !== 1 || !/^[\w-]{11}$/.test(values[0])) return null;
    url.search = "?v=" + values[0];
  } else if (site !== "xiaohongshu") url.search = "";
  // RedNote result links can require the site's own navigation parameters.
  // They stay inside this tab and never appear in the citation or stdout.
  const citation = site === "xiaohongshu" ? url.origin + url.pathname : url.href;
  return {href:url.href, citation};
}

async function link(card, site) {
  try {
    const anchors = card.locator("a[href]").filter({visible:true});
    for (let n = Math.min(10, await anchors.count()), i = 0; i < n; i++) {
      const href = await anchors.nth(i).evaluate(a => a.href, undefined, {timeout:500});
      const dest = destination(site, href);
      if (dest) return dest;
    }
  } catch { /* A stale card can still supply its search snippet. */ }
  return null;
}

export async function article(context, page, site, spec, target, searchRoute, session = null) {
  let used = false;
  // Install the detail guard before removing the search guard. No unguarded gap.
  const guard = async route => {
    let ok = false;
    try {
      const req = route.request();
      const url = new URL(req.url());
      if (req.method() === "GET" && !req.redirectedFrom() && req.frame() === page.mainFrame() &&
          url.protocol === "https:" && !url.username && !url.password && !url.port) {
        if (req.isNavigationRequest()) {
          ok = !used && url.href === target.href;
          if (ok) used = true;
        } else if (used && ["stylesheet", "script", "font"].includes(req.resourceType())) {
          ok = spec.static.includes(url.hostname) || pages[site][0] === url.hostname;
        } else if (used && session && req.resourceType() === "image") {
          ok = session.images(url);
        }
      }
    } catch {}
    await (ok ? route.fallback() : route.abort()).catch(() => {});
  };
  session?.track(guard);
  await context.route("**/*", guard);
  if (searchRoute) await context.unroute("**/*", searchRoute);
  if (session) await context.setOffline(false);
  const response = await page.goto(target.href, {waitUntil:"domcontentloaded", timeout:10000});
  const exact = () => used && context.pages().length === 1 &&
    destination(site, page.url())?.citation === target.citation;
  if (!response?.ok() || response.request().redirectedFrom() || !exact()) return "";
  if (session) return "opened";
  const node = page.locator(pages[site][2]).filter({visible:true, hasText:/\S/}).first();
  const value = await node.evaluate((el, name) => {
    const parent = el.closest("article,shreddit-post,#noteContainer,.note-container,ytd-watch-metadata") || el;
    const blocked = '[aria-label*="protected" i],[aria-label*="private" i],[aria-label*="私密"],' +
      '[aria-label*="受保护"],[data-testid*="lock" i],[icon-name*="lock" i],[subreddit-type="private"],' +
      '[data-testid="placementTracking"],[is-promoted],[promoted],[role=dialog] form';
    if (parent.closest(blocked) || parent.querySelector(blocked)) return "";
    if (name === "x" && !Array.from(parent.querySelectorAll("a[href]")).some(a =>
        a.pathname === location.pathname && a.querySelector("time"))) return "";
    return el.innerText.replace(/\p{Cf}/gu,"").replace(/\s+/gu," ").trim().slice(0,1800);
  }, site, {timeout:3500});
  return exact() ? value : "";
}

async function open(context, page, site, spec, cards, links, searchRoute) {
  for (const [i, card] of cards.entries()) {
    card.url = links[i]?.citation || "";
    card.body = "";
  }
  const i = links.findIndex(Boolean);
  if (i < 0) return;
  try { cards[i].body = await article(context, page, site, spec, links[i], searchRoute); }
  catch { /* Navigation/refusal cannot turn a snippet into a full read. */ }
}

export const detail = {link, open};
if (process.argv[1] && import.meta.url.toLowerCase() === pathToFileURL(realpathSync(process.argv[1])).href.toLowerCase()) main(detail);
