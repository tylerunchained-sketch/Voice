"use strict";
// Run in a JS test host with the existing Playwright dependency, no network or user profile.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import {chromium} from "../extensions/companion/voice_companion/reader_engine.mjs";
import {tmpdir} from "node:os";
import path from "node:path";
import {test} from "node:test";

const edge = process.env.VOICE_READER_EDGE || path.join(process.env["ProgramFiles(x86)"] || "", "Microsoft/Edge/Application/msedge.exe");
import {readSearch} from "../extensions/companion/voice_companion/edge_reader.mjs";
import {validQuery} from "../extensions/companion/voice_companion/browser_text.mjs";

export async function verify() {
  const dir = await fs.mkdtemp(path.join(await fs.realpath(tmpdir()), "voice-fixture-"));
  const prior = {TMP: process.env.TMP, TEMP: process.env.TEMP};
  let context;
  try {
    process.env.TMP = process.env.TEMP = dir;
    context = await chromium.launchPersistentContext(dir + "/empty", {
      executablePath:edge,
      headless:true, timeout:12000, chromiumSandbox: true, serviceWorkers: "block", acceptDownloads: false,
      permissions: [], args: ["--disable-extensions", "--mute-audio", "--host-resolver-rules=MAP * ~NOTFOUND"],
    });
    const cases = [
      ["bilibili", "search.bilibili.com", '<script>history.replaceState(null,"","/zh-Hans/all"+location.search)</script>' +
        '<div class="video-list"><div class="bili-video-card"><h3>云海</h3></div></div>'],
      ["youtube", "www.youtube.com", '<ytd-search><ytd-video-renderer><a id="video-title">云海</a><span class="metadata-snippet-text">日出</span></ytd-video-renderer></ytd-search>'],
      ["xiaohongshu", "www.rednote.com", '<div id="search-result"><section class="note-item"><a class="title">云海</a><p>用户昵称</p></section></div>'],
      ["reddit", "www.reddit.com", '<main><shreddit-post subreddit-type="private"><a slot="title">非公开</a></shreddit-post>' +
        '<div data-testid="search-post-unit"><a data-testid="post-title">云海</a><p>正文</p></div></main>'],
      ["x", "x.com", '<main><div data-testid="primaryColumn">' +
        '<article data-testid="tweet"><i aria-label="Protected account"></i><p data-testid="tweetText">受保护</p></article>' +
        '<article data-testid="tweet"><span>用户昵称</span><p data-testid="tweetText">云海</p></article></div></main>'],
    ];
    const failures = [];
    const query = "What's a bird’s first migration like? 候鸟、星空与方向（入门）— café & C++";
    assert.equal(validQuery("星".repeat(512)), true);
    assert.equal(validQuery("𠮷".repeat(512)), true);
    assert.equal(validQuery("𠮷".repeat(513)), false);
    for (const invalid of ["x@y", "example.org", "https://example.org", "A\nB", "？！", "a\u200bb"]) {
      assert.equal(validQuery(invalid), false);
    }
    for (const [site, host, card] of cases) {
      const page = context.pages()[0];
      const calls = [];
      await context.route("**/*", async route => {
        const url = new URL(route.request().url());
        calls.push([url.hostname, [...url.searchParams.values()]]);
        await route.fulfill({contentType: "text/html; charset=utf-8", body:
          '<p>不应收集的账号</p>' + card + '<img src="https://example.invalid/pixel">'});
      });
      try {
        const data = await readSearch(context, site, query);
        assert.deepEqual(calls, [[host, [query]]]);
        assert.deepEqual(data, [{title:"云海", description:site === "youtube" ? "日出" : ""}]);
      } catch (error) {
        failures.push([site, calls, page.url(), String(error)]);
      }
      await context.unrouteAll({behavior:"wait"});
      await page.goto("about:blank");
    }
    assert.deepEqual(failures, []);
    return cases.length;
  } finally {
    Object.assign(process.env, prior);
    if (context) await context.close();
    const resolved = await fs.realpath(dir);
    assert.equal(path.resolve(dir),resolved);
    assert.match(path.basename(resolved),/^voice-fixture-[a-zA-Z0-9]+$/);
    await fs.rm(resolved,{recursive:true,force:true,maxRetries:3});
  }
}

test("Offline edge reader", verify);
