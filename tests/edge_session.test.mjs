// Real Edge in a disposable profile. Only local fixture responses, no external DNS.
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import {chromium} from "../extensions/companion/voice_companion/reader_engine.mjs";
import {tmpdir} from "node:os";
import path from "node:path";
import {test} from "node:test";

const edge = process.env.VOICE_READER_EDGE || path.join(process.env["ProgramFiles(x86)"] || "", "Microsoft/Edge/Application/msedge.exe");
import {PassThrough} from "node:stream";
import {Session,runSession} from "../extensions/companion/voice_companion/edge_session.mjs";

async function dynamicNote(reader,ctx,calls) {
  const site="xiaohongshu";
  const initial=await reader.step({action:"search",site,query:"动态"});
  const ref=initial.results[0].ref;
  const [list,detail]=ctx.pages();
  const url=list.url();
  const opened=await reader.step({action:"open",ref});
  // The search tab is retained. A virtualized card can move before its cover mounts.
  await list.evaluate(()=>{
    const card=document.querySelector("section");
    card.parentElement.append(card);
    setTimeout(()=>card.querySelector(".cover").innerHTML=
      '<img src="https://sns-img.xhscdn.com/late-cover">',250);
  });
  const cover=await reader.step({action:"cover",ref});
  const more=await reader.step({action:"more"});
  const comments=await reader.step({action:"comments",ref});
  const images=await reader.step({action:"images",ref});
  assert.deepEqual({
    body:opened.body,cover:cover.images.length,more:more.results.map(r=>r.title),
    comments:comments.comments.map(c=>[c.text,c.reply]),images:images.images.length
  },{
    body:"迟到的正文",cover:1,more:["新增"],comments:[["相同",false],["相同",false],["相同",true]],images:2
  });
  assert.equal((await reader.step({action:"comments",ref})).end,true);
  assert.equal((await reader.step({action:"images",ref})).end,true);
  assert.equal(calls.filter(c=>c==="GET "+url).length,1);
  assert.equal(calls.filter(c=>c.includes("/late-cover")).length,1);
  assert.equal(calls.filter(c=>c.startsWith("GET https://sns-img.xhscdn.com/late-slide")).length,2);
  assert.ok(!JSON.stringify([initial,opened,more,comments]).includes("hidden"));
  for(const id of ["row-1","row-2"]){
    await detail.evaluate(id=>{
      document.querySelector(".comments-container").innerHTML=
        '<div class="comment-item" data-comment-id="'+id+'"><span class="content">赞</span></div>';
    },id);
    const rows=(await reader.step({action:"comments",ref})).comments;
    assert.deepEqual(rows.map(c=>c.text),["赞"]);
    assert.ok(!JSON.stringify(rows).includes(id));
  }
  await detail.evaluate(()=>{
    scrollTo(0,0);
    const note=document.querySelector("#noteContainer");
    note.insertAdjacentHTML("afterbegin",'<img class="note-slider-img" width="40" height="40">');
    note.insertAdjacentHTML("beforeend",'<img id="last" class="note-slider-img" width="40" height="40">');
    addEventListener("scroll",()=>{
      const last=document.querySelector("#last");
      if(last.getBoundingClientRect().top<innerHeight)last.src="https://sns-img.xhscdn.com/last";
    });
  });
  assert.equal((await reader.step({action:"images",ref})).images.length,1);
  await detail.evaluate(()=>{
    const box=document.querySelector(".comments-container");
    box.insertAdjacentHTML("beforeend",'<div class="comment-item"><span class="content">尚未交付</span></div>');
    document.body.insertAdjacentHTML("beforeend",'<div class="captcha-container">验证</div>');
  });
  await assert.rejects(reader.step({action:"comments",ref}),/restricted/);
  await detail.evaluate(()=>document.querySelector(".captcha-container").remove());
  assert.deepEqual((await reader.step({action:"comments",ref})).comments.map(c=>c.text),["尚未交付"]);
  await detail.evaluate(()=>history.replaceState({},"","/account"));
  await assert.rejects(reader.step({action:"comments",ref}),/navigation/);
}

export async function verifyCancellation(run) {
  for(const phase of ["launch","step","idle"]){
    const input=new PassThrough();
    let started,release,closed=0,written=0,steps=0;
    const blocked=new Promise(resolve=>{started=resolve});
    const gate=new Promise(resolve=>{release=resolve});
    const session={
      async step(){
        steps++;
        if(phase==="step"){started();await gate}
        return {end:true};
      },
      async close(){closed++;release()}
    };
    const job=run(input,async()=>{
      if(phase==="launch"){started();await gate}
      return session;
    },()=>{written++;started()});
    input.write("{}\n");
    await blocked;
    const ended=new Promise(resolve=>input.once("end",resolve));
    input.end();
    await ended;
    if(phase==="launch")release();
    let timer;
    try{
      await Promise.race([job,new Promise((_,reject)=>{
        timer=setTimeout(()=>reject(Error("EOF blocked in "+phase)),1500);
      })]);
    }finally{clearTimeout(timer);release()}
    assert.equal(closed,1,phase);
    assert.equal(steps,Number(phase!=="launch"),phase);
    assert.equal(written,Number(phase==="idle"),phase);
  }
  return "EOF during launch, blocked step and idle: closed once";
}

export async function verify() {
  await verifyCancellation(runSession);
  const dir=await fs.mkdtemp(path.join(await fs.realpath(tmpdir()), "voice-fixture-"));
  const temp=process.env.TEMP,tmp=process.env.TMP;
  let ctx, reader;
  try {
    process.env.TEMP=process.env.TMP=dir;
    ctx=await chromium.launchPersistentContext(dir+"/profile",{
      env:{...process.env,TMP:dir,TEMP:dir},executablePath:edge,
      headless:true, timeout:12000, chromiumSandbox:true, serviceWorkers:"block",permissions:[],acceptDownloads:false,
      args:["--host-resolver-rules=MAP * ~NOTFOUND","--disable-background-networking","--disable-extensions","--mute-audio"]
    });
    const png=Buffer.from(await ctx.pages()[0].evaluate(()=>{
      const c=document.createElement("canvas");
      return c.toDataURL().split(",")[1];
    }),"base64");
    const target="https://www.rednote.com/explore/";
    const siteFixtures={
      xiaohongshu:[i=>target+String(i).padStart(24,"0")+"?v=hidden",
        '<div class="feeds-container"><section class="note-item"><a class="title" href="LINK">标题</a>'+
          '<div class="cover"><img src="https://sns-img.xhscdn.com/cover"></div></section></div>',
        '<div id="noteContainer"><div id="detail-desc">详情</div>'+
          Array.from({length:7},(_,i)=>'<img class="note-slider-img" src="https://sns-img.xhscdn.com/'+i+'">').join("")+
          Array.from({length:23},(_,i)=>'<div class="comment-item"><div class="content">回复'+i+'</div></div>').join("")+'</div>'],
      bilibili:[i=>"https://www.bilibili.com/video/av"+i,
        '<div class="video-list"><div class="bili-video-card"><a href="LINK"><h3>标题</h3></a></div></div>',
        '<div id="v_desc"><div class="basic-desc-info">详情</div></div>'],
      youtube:[i=>"https://www.youtube.com/watch?v="+String(i).padStart(11,"X"),
        '<ytd-search><ytd-video-renderer><a href="LINK" id="video-title">标题</a></ytd-video-renderer></ytd-search>',
        '<ytd-watch-metadata><div id="description-text">详情</div></ytd-watch-metadata>'],
      reddit:[i=>"https://www.reddit.com/r/sky/comments/abc"+i+"/cloud/",
        '<main><div data-testid="search-post-unit"><a href="LINK" data-testid="post-title">标题</a></div></main>',
        '<main><shreddit-post><div slot="text-body">详情</div></shreddit-post></main>'],
      x:[i=>"https://x.com/cloud/status/12345"+i,
        '<main><div data-testid="primaryColumn"><article data-testid="tweet"><a href="LINK"><span data-testid="tweetText">标题</span></a></article></div></main>',
        '<main><article><a href="LINK"><time>1</time></a><p data-testid="tweetText">详情</p></article></main>']
    };
    let site;
    const calls=[];
    await ctx.route("**/*",async route=>{
      const req=route.request();
      calls.push(req.method()+" "+req.url());
      if(req.resourceType()==="image")return route.fulfill({body:png,contentType:"image/png"});
      const [link,card,body]=siteFixtures[site];
      const index=Array.from({length:60},(_,i)=>link(i+1)).indexOf(req.url());
      const cards=Array.from({length:20},(_,i)=>'<div style="height:300px">'+
        card.replace("LINK",link(i+1)).replace("标题","标题"+(i+1))+'</div>');
      if(site==="xiaohongshu"&&new URL(req.url()).searchParams.get("keyword")==="动态"){
        return route.fulfill({contentType:"text/html; charset=utf-8",body:`
          <div class="feeds-container"><section class="note-item">
            <a class="title" href="${link(51)}">目标</a><div class="cover"></div>
          </section><div style="height:2400px"></div>
          <section class="note-item"><a class="title" href="${link(52)}">另一项</a></section></div>
          <script>addEventListener("scroll",()=>setTimeout(()=>document.querySelector(".feeds-container")
            .insertAdjacentHTML("beforeend",'<section class="note-item"><a class="title" href="${link(53)}">新增</a></section>'),1100),
            {once:true})</script>`});
      }
      if(site==="xiaohongshu"&&index===50){
        return route.fulfill({contentType:"text/html; charset=utf-8",body:`
          <div id="noteContainer"><p id="detail-desc" style="height:40px"></p>
            <img class="note-slider-img" src="https://other.invalid/placeholder" width="50" height="50">
            <div class="slider-container"><img width="100" height="100"></div>
            <div class="note-slider-img"><img width="100" height="100"></div>
            <div style="height:2600px"></div><div class="comments-container" style="height:150px"></div>
          </div><div style="height:2200px"></div>
          <div class="comment-item"><span class="content">无关</span></div><img class="note-slider-img" width="40" height="40">
          <script>
            setTimeout(()=>document.querySelector("#detail-desc").innerText="迟到的正文",250);
            let scrolled=false;
            addEventListener("scroll",()=>{
              const box=document.querySelector(".comments-container");
              if(!scrolled&&box.getBoundingClientRect().top<innerHeight){
                scrolled=true;
                setTimeout(()=>box.innerHTML='<div class="comment-item"><span class="content">相同</span></div>'.repeat(2)+
                  '<div class="comment-item"><div class="reply-list"><div class="comment-item"><span class="content">相同</span></div></div></div>',1100);
              }else if(scrolled&&scrollY<300){
                document.querySelectorAll("#noteContainer img:not([src])").forEach((img,i)=>
                  img.src="https://sns-img.xhscdn.com/late-slide"+i);
              }
            });
          </script>`});
      }
      if(new URL(req.url()).searchParams.get("keyword")==="翻页"){
        return route.fulfill({contentType:"text/html; charset=utf-8",body:cards[0]+
          '<button onclick="window.wrong=true">下一页</button>'+
          '<div class="vui_pagenation--btns">'+
          '<button hidden onclick="window.wrong=true">下一页</button>'+
          '<button aria-disabled="true" onclick="window.wrong=true">下一页</button>'+
          '<form><button onclick="window.wrong=true">下一页</button></form>'+
          '<button id="next">下一页</button></div>'+
          '<script>document.querySelector("#next").onclick=function(){this.disabled=true;'+
          'fetch("/write",{method:"POST"});fetch("/unapproved-data");'+
          'history.pushState({},"",location.href+"&page=2");'+
          'document.querySelector(".video-list").outerHTML='+JSON.stringify(cards[1])+'}</script>'});
      }
      const visible={
        bilibili:'<div class="reply-item"><span class="reply-content">后续讨论</span></div>',
        youtube:'<ytd-comment-thread-renderer><ytd-comment-view-model><span id="content-text">后续讨论</span></ytd-comment-view-model></ytd-comment-thread-renderer>',
        reddit:'<main><shreddit-comment><span slot="comment">后续讨论</span></shreddit-comment></main>',
        x:'<main><article><p data-testid="tweetText">同页另一帖</p></article></main>'
      };
      const html=index===-1?cards.slice(0,10).join("")+
        '<script>addEventListener("scroll",()=>document.body.insertAdjacentHTML("beforeend",'+
        JSON.stringify(cards.slice(10).join(""))+'),{once:true})</script>':
        body.replace("LINK",req.url()).replace("详情","详情"+(index+1))+(visible[site]||"");
      await route.fulfill({contentType:"text/html; charset=utf-8",body:html+
        '<script>fetch("/write",{method:"POST"});fetch("/unapproved-data")</script>'});
    });
    reader=new Session(ctx);
    for(site of Object.keys(siteFixtures)){
      const list=await reader.step({action:"search",site,query:"云海"});
      assert.ok(!JSON.stringify(list).includes("hidden"));
      const [original]=ctx.pages();
      const searchURL=original.url();
      const first=list.results[0].ref;
      assert.equal((await reader.step({action:"open",ref:first})).body,"详情1");
      if(site==="xiaohongshu"){
        const cover=await reader.step({action:"cover",ref:first});
        assert.match(cover.images[0],/^data:image\/jpeg;base64,/);
      }
      const more=await reader.step({action:"more"});
      assert.equal(ctx.pages()[0],original);
      assert.equal(calls.filter(c=>c==="GET "+searchURL).length,1);
      assert.ok(!more.results.some(r=>list.results.some(old=>old.url===r.url)));
      assert.equal((await reader.step({action:"body",ref:first})).body,"");
      const eleventh=more.results.find(item=>item.title==="标题11");
      assert.ok(eleventh, site+" "+JSON.stringify(more.results.map(item=>item.title)));
      const later=await reader.step({action:"open",ref:eleventh.ref});
      assert.equal(later.body,"详情11");
      if(site!=="xiaohongshu"){
        const posts=await reader.step({action:"comments",ref:eleventh.ref});
        assert.equal(posts.comments[0].text,site==="x"?"同页另一帖":"后续讨论");
      }
      for(const index of [4,0,1,2]){
        const ref=list.results[index].ref;
        const row=await reader.step({action:"open",ref});
        assert.equal(row.body,"详情"+(index+1),site+" "+JSON.stringify(row));
        if(site==="xiaohongshu"&&index===4){
          assert.equal((await reader.step({action:"comments",ref})).comments.length,23);
          assert.equal((await reader.step({action:"images",ref})).images.length,7);
        }
      }
    }
    site="bilibili";
    const numbered=await reader.step({action:"search",site,query:"翻页"});
    const ref=numbered.results[0].ref;
    await assert.rejects(reader.step({action:"cover",ref:1}),/invalid/);
    site="xiaohongshu";
    assert.equal((await reader.step({action:"open",ref:1})).body,"详情1");
    site="bilibili";
    assert.equal((await reader.step({action:"cover",ref})).site,site);
    await reader.step({action:"open",ref});
    const [list,detail]=ctx.pages();
    const api="https://api.bilibili.com/x/web-interface/search/type";
    const attempt=page=>page.evaluate(url=>fetch(url).catch(()=>null),api);
    await attempt(list); // background list, even though this is a search endpoint
    await attempt(detail); // an article may not use the search endpoint either
    await list.evaluate(()=>document.querySelector("#next").style.pointerEvents="none");
    assert.equal((await reader.step({action:"more"})).end,true);
    await list.evaluate(()=>document.querySelector("#next").style.pointerEvents="auto");
    const page2=await reader.step({action:"more"});
    assert.deepEqual(page2.results.map(r=>r.title),["标题2"]);
    assert.equal(page2.results[0].ref,ref+1);
    await attempt(detail); // background detail cannot borrow the active list guard
    assert.ok(!calls.includes("GET "+api));
    assert.equal((await reader.step({action:"more"})).end,true);
    assert.equal(await list.evaluate(()=>!!window.wrong),false);
    const extra=ctx.waitForEvent("page",{timeout:1800});
    await list.evaluate(()=>{window.open("about:blank")});
    const popup=await extra;
    if(!popup.isClosed())await popup.waitForEvent("close",{timeout:1800});
    assert.equal(ctx.pages().length,2);
    await list.evaluate(()=>history.replaceState({},"","?keyword=other"));
    await assert.rejects(reader.step({action:"more"}),/navigation/);
    await assert.rejects(reader.step({action:"cover",ref}),/navigation/);
    await assert.rejects(reader.step({action:"open",ref:"https://other.invalid"}));
    site="xiaohongshu";
    await dynamicNote(reader,ctx,calls);
    assert.ok(!calls.some(c=>/POST|other\.invalid|unapproved-data/.test(c)));
    const scaler=reader.scaler;
    await reader.close();
    assert.ok([list,detail,scaler].every(p=>p.isClosed()));
    reader=ctx=null;
    return "5 sites, retained list, delayed body/cover/paging, lazy gallery and nested comments, route isolation and cleanup passed";
  } finally {
    await reader?.close();
    await ctx?.close();
    if(temp===undefined)delete process.env.TEMP;else process.env.TEMP=temp;
    if(tmp===undefined)delete process.env.TMP;else process.env.TMP=tmp;
    const resolved = await fs.realpath(dir);
    assert.equal(path.resolve(dir),resolved);
    assert.match(path.basename(resolved),/^voice-fixture-[a-zA-Z0-9]+$/);
    await fs.rm(resolved,{recursive:true,force:true,maxRetries:3});
  }
}

test("Offline edge session", verify);
