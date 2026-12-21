"use strict";

// A single fixed search page, no general-purpose browser or agent commands.
import {chromium} from "./reader_engine.mjs";
import {createInterface} from "node:readline";
import {once} from "node:events";
import {realpathSync} from "node:fs";
import {titlePreview, validQuery} from "./browser_text.mjs";
import {pathToFileURL} from "node:url";
const profile = process.env.VOICE_READER_PROFILE;
const sites = {
  bilibili: {
    url: "https://search.bilibili.com/all", key: "keyword",
    localizedPath: "/zh-Hans/all",
    cards: ".video-list .bili-video-card, .search-all-list .bili-video-card, .video-list-item .bili-video-card",
    title: "h3.bili-video-card__info--tit, h3", description: ".bili-video-card__info--desc",
    static: ["search.bilibili.com", "s1.hdslb.com", "s2.hdslb.com", "s3.hdslb.com", "s4.hdslb.com"],
    data: /^https:\/\/api\.bilibili\.com\/x\/web-interface\/(?:wbi\/)?search\/(?:all\/v2|type)$/,
    method: "GET",
  },
  youtube: {
    url: "https://www.youtube.com/results", key: "search_query",
    cards: "ytd-search ytd-video-renderer", title: "a#video-title",
    description: ".metadata-snippet-text, #description-text",
    static: ["www.youtube.com", "www.gstatic.com"],
    data: /^https:\/\/www\.youtube\.com\/youtubei\/v1\/search$/, method: "POST",
  },
  xiaohongshu: {
    url: "https://www.rednote.com/search_result", key: "keyword",
    cards: ".search-result-container section.note-item, #search-result section.note-item, .search-container section.note-item, .feeds-container section.note-item",
    title: ".footer .title, a.title", description: ".footer .desc",
    static: ["www.rednote.com", "as.rednote.com", "fe-platform-s10.rednotecdn.com", "fe-picasso-s10.rednotecdn.com", "cdn.xiaohongshu.com",
             "fe-static.xhscdn.com", "fe-static-qc.xhscdn.com", "sns-static.xhscdn.com"],
    data: /^https:\/\/webapi\.rednote\.com\/api\/sns\/web\/v1\/search\/notes$/, method: "POST",
  },
  x: {
    url: "https://x.com/search", key: "q",
    cards: 'main [data-testid="primaryColumn"] article[data-testid="tweet"]',
    title: '[data-testid="tweetText"]',
    static: ["x.com", "abs.twimg.com"],
    data: /^https:\/\/x\.com\/i\/api\/graphql\/[A-Za-z0-9_-]+\/SearchTimeline$/, method: "GET",
  },
  reddit: {
    url: "https://www.reddit.com/search/", key: "q",
    cards: 'main [data-testid="search-post-unit"], main shreddit-post, main search-telemetry-tracker:has(a[data-testid="post-title"])',
    title: 'a[data-testid="post-title"], a[slot="title"], h2 a[href*="/comments/"], h3 a[href*="/comments/"]',
    static: ["www.reddit.com", "www.redditstatic.com", "styles.redditmedia.com"],
    data: /^https:\/\/www\.reddit\.com\/svc\/shreddit\/search\/?$/, method: "GET",
  },
};

export function sameSearch(url, spec, target) {
  const values = url.searchParams.getAll(spec.key);
  return !url.username && !url.password && url.origin === target.origin &&
    (url.pathname === target.pathname || url.pathname === spec.localizedPath) && values.length === 1 &&
    values[0] === target.searchParams.get(spec.key);
}

function allowed(request, page, spec, target, images) {
  const url = new URL(request.url());
  if (url.protocol !== "https:" || url.username || url.password || url.port ||
      request.redirectedFrom() || request.frame() !== page.mainFrame()) return false;
  if (request.isNavigationRequest())
    return request.method() === "GET" && url.href === target.href;
  const resource = request.resourceType();
  if (images && resource === "image") return request.method() === "GET" && images(url);
  if (["stylesheet", "script", "font"].includes(resource))
    return request.method() === "GET" && spec.static.includes(url.hostname);
  return ["xhr", "fetch"].includes(resource) && request.method() === spec.method &&
    spec.data.test(url.origin + url.pathname);
}

const guarded = new WeakSet();
export async function readSearch(context, site, query, detail = null) {
  if (!Object.hasOwn(sites, site) || !validQuery(query))
    throw Error("invalid input");
  const spec = sites[site];
  const target = new URL(spec.url);
  target.searchParams.set(spec.key, query);
  const [page] = context.pages();
  if (!page || context.pages().length !== 1 || page.url() !== "about:blank") throw Error("unexpected tab");
  if (!guarded.has(context)) {
    context.on("page", extra => { extra.close().catch(() => {}); });
    await context.routeWebSocket("**/*", ws => ws.close());
    guarded.add(context);
  }
  const visual = (site === "xiaohongshu" || detail?.scan) && detail?.images;
  if (visual) detail.start(page);
  const searchRoute = async route => {
    let ok = false;
    try { ok = allowed(route.request(), page, spec, target, visual); } catch {}
    await (ok ? route.fallback() : route.abort()).catch(() => {});
  };
  detail?.track?.(searchRoute);
  await context.route("**/*", searchRoute);
  if (context.pages().length !== 1 || page.url() !== "about:blank") throw Error("unexpected tab");
  await context.setOffline(false);
  const response = await page.goto(target.href, {waitUntil: "domcontentloaded", timeout: 15000})
    .catch(() => { throw Error("navigation"); });
  if ([401, 403, 412, 429].includes(response?.status())) throw Error("restricted");
  if (!response?.ok() || !sameSearch(new URL(page.url()), spec, target)) throw Error("navigation");
  const cards = page.locator(spec.cards).filter({visible: true});
  await cards.locator(spec.title).filter({visible: true, hasText: /\S/u}).first()
    .waitFor({state: "visible", timeout: 8000})
    .catch(() => { throw Error("no_cards"); });
  if (detail?.scan) {
    if (!sameSearch(new URL(page.url()), spec, target)) throw Error("navigation");
    return detail.scan({cards,spec,target});
  }
  // Only text rendered in result cards. No attributes, links, author metadata or full-page dumps.
  const results = [];
  const links = [];
  for (let i = 0, n = Math.min(await cards.count(), 6); i < n && results.length < 3; ++i) {
    const text = async (selector, limit) => {
      const node = cards.nth(i).locator(selector).filter({visible: true}).first();
      if (!await node.isVisible()) return "";
      const raw = await node.evaluate((el, parent) => {
        if (parent) {
          const card = el.closest(parent);
          const marker = '[aria-label*="protected" i], [aria-label*="private" i], [aria-label*="受保护"], ' +
            '[aria-label*="私密"], [aria-label*="私有"], [data-testid*="lock" i], [icon-name*="lock" i], ' +
            '[data-testid="placementTracking"], [subreddit-type="private"], [is-promoted], [promoted]';
          if (!card || card.closest(marker) || card.querySelector(marker)) return "";
        }
        return el.innerText;
      }, site === "x" || site === "reddit" ? spec.cards : null, {timeout: 800});
      return raw.replace(/\p{Cf}/gu, "").replace(/\s+/gu, " ").trim().slice(0, limit);
    };
    const title = titlePreview(await text(spec.title));
    if (title && !results.some(row => row.title === title)) {
      results.push({title, description: spec.description ? await text(spec.description, 180) : ""});
      if (detail) links.push(await detail.link(cards.nth(i), site));
    }
  }
  if (!sameSearch(new URL(page.url()), spec, target)) throw Error("navigation");
  if (!results.length) throw Error("no_cards");
  if (detail) await detail.open(context, page, site, spec, results, links, searchRoute);
  return results;
}

export function launchReader(launch = options => chromium.launchPersistentContext(profile, options)) {
  return launch({
    executablePath: process.env.VOICE_READER_EDGE,
    headless: true, offline: true, chromiumSandbox: true, acceptDownloads: false, serviceWorkers: "block",
    permissions: [], timeout: 12000, args: ["--disable-extensions", "--mute-audio", "--no-first-run",
      "--no-default-browser-check", "--disable-sync", "--disable-background-networking",
      "--hide-crash-restore-bubble"],
  });
}

export async function runReader(launch, detail = null) {
  const lines = createInterface({input: process.stdin});
  let context, closing, cancelled = false;
  const close = () => {
    if (context) closing ??= context.close();
    return closing;
  };
  const end = once(lines, "close").then(() => {
    cancelled = true;
    close()?.catch(() => {});
    return [];
  });
  try {
    const [value] = await Promise.race([once(lines, "line"), end]);
    if (!value || cancelled) throw Error("cancelled");
    const {site, query} = JSON.parse(value);
    context = await launchReader(launch);
    if (cancelled) throw Error("cancelled");
    return await readSearch(context, site, query, detail);
  } finally {
    lines.close();
    process.stdin.unref?.();
    await close();
  }
}

export function main(detail = null) {
  runReader(undefined, detail).then(results => console.log(JSON.stringify({results})))
    .catch(error => {
      // Do not forward browser errors containing URLs, account data or page text.
      const known = ["restricted", "navigation", "no_cards"];
      const reason = known.includes(error.message) ? error.message :
        error.message === "unexpected tab" ? "browser_start" : "browser_error";
      console.log(JSON.stringify({reason}));
    });
}

if (process.argv[1] && import.meta.url.toLowerCase() === pathToFileURL(realpathSync(process.argv[1])).href.toLowerCase()) main();
