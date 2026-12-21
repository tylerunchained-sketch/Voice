// Disposable, offline Edge. No real accounts, DNS, server, microphone or screenshots.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import {chromium} from "../extensions/companion/voice_companion/reader_engine.mjs";
import {tmpdir} from "node:os";
import path from "node:path";
import {test} from "node:test";

const edge = process.env.VOICE_READER_EDGE || path.join(process.env["ProgramFiles(x86)"] || "", "Microsoft/Edge/Application/msedge.exe");
import {readSearch} from "../extensions/companion/voice_companion/edge_reader.mjs";
import {detail, destination} from "../extensions/companion/voice_companion/edge_chat.mjs";

export async function verify() {
  const cases = [
    ["bilibili", "https://www.bilibili.com/video/BV1234567890/?source=fixture",
      '<div class="video-list"><div class="bili-video-card"><a href="LINK"><h3>云海</h3></a></div></div>',
      '<div id="v_desc"><div class="basic-desc-info">浮岛</div></div>'],
    ["youtube", "https://www.youtube.com/watch?v=AbcdEFgHj_0&source=fixture",
      '<ytd-search><ytd-video-renderer><a href="LINK" id="video-title">云海</a></ytd-video-renderer></ytd-search>',
      '<ytd-watch-metadata><div id="description-inline-expander">浮岛</div></ytd-watch-metadata>'],
    ["xiaohongshu", "https://www.rednote.com/explore/123456781234567812345678?source=fixture",
      '<div class="feeds-container"><section class="note-item"><a href="LINK" class="title">云海</a></section></div>',
      '<div id="noteContainer"><p id="detail-desc">浮岛</p></div>'],
    ["reddit", "https://www.reddit.com/r/sky/comments/xyz/cloud/",
      '<main><shreddit-post><a slot="title" href="LINK">云海</a></shreddit-post></main>',
      '<main><shreddit-post><p slot="text-body">浮岛</p></shreddit-post></main>'],
    ["x", "https://x.com/cloud/status/12345678",
      '<main><div data-testid="primaryColumn"><article data-testid="tweet"><a href="LINK"><p data-testid="tweetText">云海</p></a></article></div></main>',
      '<main><div data-testid="primaryColumn"><article><a href="/cloud/status/12345678"><time>1</time></a><p data-testid="tweetText">浮岛</p></article></div></main>']
  ];
  for (const url of ["file:///invalid","https://www.reddit.com@127.0.0.1/r/sky/comments/xyz/cloud/",
    "https://evil.example/r/sky/comments/xyz/cloud/", "https://www.reddit.com/settings/"]) {
    assert.equal(destination("reddit",url), null);
  }
  const dir = await fs.mkdtemp(path.join(await fs.realpath(tmpdir()), "voice-fixture-"));
  let context;
  try {
    context = await chromium.launchPersistentContext(dir+"/profile", {
      env:{...process.env, TMP:dir, TEMP:dir},
      executablePath:edge,
      headless:true, timeout:12000, chromiumSandbox:true, serviceWorkers:"block", permissions:[], acceptDownloads:false,
      args:["--host-resolver-rules=MAP * ~NOTFOUND","--disable-background-networking","--disable-extensions","--mute-audio"]
    });
    for (const [name, url, search, body] of [...cases, cases[3], cases[0]]) {
      const index = cases.findIndex(c=>c[0]===name);
      const count = cases[index][4] || 0;
      cases[index][4] = count + 1;
      const calls = [];
      await context.route("**/*", async route => {
        const req = route.request();
        calls.push(req.url());
        const html = calls.length===1 ? search.replace("LINK",url) : body;
        await route.fulfill({contentType:"text/html; charset=utf-8", body:html +
          '<a href="https://bad.invalid/">外站</a><img src="https://bad.invalid/image"><script>fetch("/write",{method:"POST"})</script>',
          status:count && calls.length===2 ? 403 : 200});
      });
      const shallow = count && name==="bilibili";
      const rows = await readSearch(context, name, "天空攻略", shallow ? null : detail)
        .catch(error => { throw Error(name+" fixture "+error.message+" ("+calls.length+" requests)"); });
      assert.equal(calls.length,shallow ? 1 : 2,name);
      assert.equal(rows.length,1);
      assert.equal(rows[0].title,"云海");
      if (!shallow) {
        assert.equal(calls[1],destination(name,url).href);
        assert.equal(rows[0].body,count ? "" : "浮岛",name);
        assert.ok(!JSON.stringify(rows).includes("source=fixture"));
      } else assert.deepEqual(rows,[{title:"云海",description:""}]);
      await context.unrouteAll({behavior:"wait"});
      await context.pages()[0].goto("about:blank");
    }
    return "Five detail pages, restricted fallback and background compatibility passed";
  } finally {
    await context?.close();
    const resolved = await fs.realpath(dir);
    assert.equal(path.resolve(dir),resolved);
    assert.match(path.basename(resolved),/^voice-fixture-[a-zA-Z0-9]+$/);
    await fs.rm(resolved,{recursive:true,force:true,maxRetries:3});
  }
}

test("Offline edge chat", verify);
