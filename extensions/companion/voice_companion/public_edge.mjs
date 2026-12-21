// Discardable, offline Edge renderer. Only an anonymous HTML response is passed in.
import {chromium} from "./reader_engine.mjs";
import {createInterface} from "node:readline";
import {pathToFileURL} from "node:url";
import {realpathSync} from "node:fs";
import {titlePreview} from "./browser_text.mjs";

export async function render(html) {
  const browser = await chromium.launch({
    executablePath: process.env.VOICE_READER_EDGE,
    headless: true, chromiumSandbox: true, timeout: 12000,
    args: ["--no-first-run", "--disable-extensions", "--disable-sync", "--disable-background-networking",
           "--host-resolver-rules=MAP * ~NOTFOUND", "--mute-audio"],
  });
  try {
    const ctx = await browser.newContext({offline: true, javaScriptEnabled: false, acceptDownloads: false,
      serviceWorkers: "block", permissions: []});
    const page = await ctx.newPage();
    const doc = "https://reading.invalid/";
    let loaded = false;
    await ctx.route("**/*", route => {
      const request = route.request();
      if (loaded || request.url() !== doc || !request.isNavigationRequest() || request.method() !== "GET")
        return route.abort();
      loaded = true;
      return route.fulfill({body: html, contentType: "text/html; charset=utf-8", headers: {
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; sandbox",
        "Cache-Control": "no-store", "X-DNS-Prefetch-Control": "off",
      }});
    });
    await page.goto(doc, {waitUntil: "domcontentloaded", timeout: 8000});
    // Run our fixed reader in Edge. Site scripts remain disabled. Activate the exact native
    // element, not a screen coordinate that a page overlay could intercept.
    await page.evaluate(() => {
      let left = 4;
      const selector = 'details:not([open]) > summary, button[type=button][popovertarget]:not([form])';
      for (const n of document.querySelectorAll(selector)) {
        if (!left) break;
        if (!n.getClientRects().length || n.closest("form,a") || n.querySelector("a,input,button,form") ||
            !/展开|显示全部|查看详情|阅读全文|read more|show more|details/i.test(n.textContent)) continue;
        if (n.tagName === "SUMMARY") {
          n.click();
          if (!n.parentElement.open) n.parentElement.open = true;
        } else {
          const target = document.getElementById(n.getAttribute("popovertarget"));
          if (!target?.hasAttribute("popover") || n.disabled || n.form ||
              n.getAttribute("popovertargetaction") === "hide" || target.matches(":popover-open")) continue;
          n.click();
        }
        left--;
      }
    });
    if (page.url() !== doc) return {reason:"unsupported"};
    const clean = s => s.replace(/\p{Cf}/gu, "").replace(/\s+/gu, " ").trim();
    const body = clean(await page.locator("body").innerText({timeout:1500}));
    if (/登录后(?:才|即可|可|继续|才能)?(?:阅读|查看|访问)|请先登录|(?:log in|sign in) to (?:continue|read|view)/i.test(body))
      return {reason:"login"};
    const blocks = page.locator("article,main,[role=main],.RichText").filter({visible:true});
    let text = await blocks.count() ? await blocks.first().innerText({timeout:1500}) :
      (await page.locator("p").filter({visible:true}).allInnerTexts()).join(" ");
    const extra = await page.locator("css=[popover]:popover-open").allInnerTexts();
    for (const item of extra) if (!text.includes(item)) text += " " + item;
    if (page.url() !== doc) return {reason:"unsupported"};
    return {title:titlePreview(clean(await page.title())), excerpt:clean(text).slice(0,2400)};
  } finally {
    await browser.close();
  }
}

if (process.argv[1] && import.meta.url.toLowerCase() === pathToFileURL(realpathSync(process.argv[1])).href.toLowerCase()) {
  const lines = createInterface({input: process.stdin});
  try {
    const {value} = await lines[Symbol.asyncIterator]().next();
    const html = Buffer.from(JSON.parse(value).html, "base64");
    if (!html.length || html.length > 2097152) throw Error();
    console.log(JSON.stringify(await render(html)));
  } catch {
    console.log(JSON.stringify({reason:"unsupported"}));
  } finally {
    lines.close();
    process.stdin.unref();
  }
}
