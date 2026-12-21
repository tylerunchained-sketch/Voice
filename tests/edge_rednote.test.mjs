import assert from "node:assert/strict";
import fs from "node:fs/promises";
import {chromium} from "../extensions/companion/voice_companion/reader_engine.mjs";
import {tmpdir} from "node:os";
import path from "node:path";
import {test} from "node:test";

const edge = process.env.VOICE_READER_EDGE || path.join(process.env["ProgramFiles(x86)"] || "", "Microsoft/Edge/Application/msedge.exe");
import {readSearch} from "../extensions/companion/voice_companion/edge_reader.mjs";
import {rednote,sameNote} from "../extensions/companion/voice_companion/edge_rednote.mjs";

export async function verify() {
  const dir = await fs.mkdtemp(path.join(await fs.realpath(tmpdir()), "voice-fixture-"));
  let context;
  try {
    context = await chromium.launchPersistentContext(dir+"/profile", {
      env:{...process.env, TMP:dir, TEMP:dir},
      executablePath:edge,
      headless:true, timeout:12000, chromiumSandbox:true, serviceWorkers:"block", permissions:[], acceptDownloads:false,
      args:["--host-resolver-rules=MAP * ~NOTFOUND","--disable-background-networking","--disable-extensions","--mute-audio"]
    });
    const pixels = await context.pages()[0].evaluate(()=>{
      const c = document.createElement("canvas");
      c.width = 200;
      return ["red","blue"].map(color=>{
        const ctx = c.getContext("2d");
        ctx.fillStyle = color; ctx.fillRect(0,0,200,150);
        return c.toDataURL().split(",")[1];
      });
    });
    const calls = [];
    const cdn = "https://sns-webpic-qc.rednotecdn.com/";
    const api = "https://webapi.rednote.com/api/sns/web/v2/comment/page?note_id=";
    const ids = ["1","2","3"].map(c=>c.repeat(24));
    const target = {citation:"https://www.rednote.com/search_result/"+ids[0]};
    assert.ok(sameNote(target, "https://www.rednote.com/explore/"+ids[0]+"/"));
    for (const wrong of ["https://www.rednote.com/explore/"+ids[1],
      "https://www.rednote.com/profile/"+ids[0],"https://other.invalid/explore/"+ids[0]])
      assert.equal(sameNote(target, wrong),false);
    const html = ids.map((id,i)=>'<section class="note-item"><a class="cover" href="/search_result/'+id+
      '?s=fixture"><img width="100" height="100" data-cover="'+cdn+i+'"></a><div class="footer"><span class="title">浮岛'+i+
      '</span><span class="like-wrapper">42</span></div></section>').join("");
    await context.route("**/*",async route=>{
      const req = route.request();
      const url = req.url();
      calls.push(req.method()+" "+url);
      if (url.startsWith(cdn)) return route.fulfill({contentType:"image/png",body:Buffer.from(pixels[+url.endsWith("photo")],"base64")});
      if (url.startsWith(api)) return route.fulfill({contentType:"application/json",body:"{}",
        headers:{"Access-Control-Allow-Origin":"*"}});
      const id = ids.find(x=>url.includes(x));
      const page = !id ? '<div class="feeds-container">'+html+'</div>'+
        '<script>setTimeout(()=>document.querySelectorAll("img").forEach(i=>i.src=i.dataset.cover),350)</script>' :
        '<div id="noteContainer"><div id="detail-desc">配文'+ids.indexOf(id)+'</div>'+
        '<img class="note-slider-img" src="'+cdn+'photo"><img src="https://other.invalid/avatar">'+
        '<div class="engage-bar"><div class="like-wrapper"><span class="count">3万</span></div></div>'+
        '<div class="comments-container"><div class="comment-item"><div class="content">云朵</div></div>'+
        '<div class="reply-container"><div class="comment-item"><div class="content">下雨</div>'+
        '<span class="like-wrapper">3</span></div></div></div></div>'+
        '<script>history.replaceState(null,"","/explore/'+id+'");'+
        'fetch("'+api+id+'");fetch("'+api+ids[1]+'");fetch("/like",{method:"POST"})</script>';
      await route.fulfill({contentType:"text/html; charset=utf-8",body:page,status:id===ids[1]?403:200});
    });
    const rows = await readSearch(context,"xiaohongshu","浮岛攻略",rednote);
    assert.deepEqual(rows.map(x=>x.visual.status),["opened","restricted","opened"]);
    assert.deepEqual(rows.map(x=>x.body),["配文0","","配文2"]);
    assert.ok(rows.every(x=>x.visual.cover.startsWith("data:image/jpeg;base64,/9j/")));
    assert.equal(rows[2].visual.likes,"3万");
    assert.equal(rows[2].visual.gallery.length,1);
    assert.notEqual(rows[2].visual.cover,rows[2].visual.gallery[0]);
    assert.deepEqual(rows[2].visual.comments,[{text:"云朵",likes:"",reply:false},{text:"下雨",likes:"3",reply:true}]);
    assert.ok(!JSON.stringify(rows).includes("fixture"));
    assert.deepEqual(calls.filter(c=>c.includes("comment/")),["GET "+api+ids[0],"GET "+api+ids[2]]);
    assert.ok(!calls.some(c=>/POST|other\.invalid/.test(c)));
    return "3 covers, 2 galleries + comments, denied middle note and blocked side effects passed";
  } finally {
    await context?.close();
    const resolved = await fs.realpath(dir);
    assert.equal(path.resolve(dir),resolved);
    assert.match(path.basename(resolved),/^voice-fixture-[a-zA-Z0-9]+$/);
    await fs.rm(resolved,{recursive:true,force:true,maxRetries:3});
  }
}

test("Offline edge rednote", verify);
