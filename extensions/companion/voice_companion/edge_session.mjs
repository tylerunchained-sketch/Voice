// A browser for one conversation turn. The model only knows opaque result numbers.
// Site navigation parameters never cross the browser process boundary.
import {createInterface} from "node:readline";
import {realpathSync} from "node:fs";
import {pathToFileURL} from "node:url";
import {launchReader,readSearch,sameSearch} from "./edge_reader.mjs";
import {TITLE_LIMIT,titlePreview} from "./browser_text.mjs";
import {article,destination,pages} from "./edge_chat.mjs";
import {allowed,encode,photos,rednote,sameNote} from "./edge_rednote.mjs";

const sources = {
  xiaohongshu: [".note-slider-img,.note-slider-img img,.swiper-slide img,.note-slider img,.slider-container img,.video-container img.poster",
    ".comment-item", ".content,.comment-content", ".comments-container", ".note-slider,.slider-container"],
  bilibili: [".bpx-player-video-poster img,.video-desc-container img", ".reply-item,.sub-reply-item", ".reply-content",
    "#comment,.reply-list", ".bpx-player-video-poster,.video-desc-container"],
  youtube: ["ytd-watch-metadata #description img,.ytp-cued-thumbnail-overlay-image",
    "ytd-comment-view-model,ytd-comment-renderer", "#content-text", "ytd-comments"],
  reddit: ["main shreddit-post img[alt],main shreddit-post img[slot='post-media-image']",
    "main shreddit-comment", "[slot='comment'],[slot='text-body']", "main shreddit-comment-tree"],
  x: ["main article [data-testid=tweetPhoto] img","main article","[data-testid=tweetText]"]
};
function media(site,url) {
  const host=url.hostname;
  switch(site) {
    case "xiaohongshu": return rednote.images(url);
    case "bilibili": return /^i\d+\.hdslb\.com$/.test(host);
    case "youtube": return /^i\d*\.ytimg\.com$/.test(host);
    case "reddit": return ["preview.redd.it","i.redd.it","external-preview.redd.it"].includes(host);
    case "x": return host==="pbs.twimg.com" && url.pathname.startsWith("/media/");
    default: return false;
  }
}
const exclude = '[aria-label*="protected" i],[aria-label*="private" i],[aria-label*="私密"],[aria-label*="私有"],'+
  '[aria-label*="受保护"],[data-testid*="lock" i],[icon-name*="lock" i],[subreddit-type="private"],'+
  '[data-testid="placementTracking"],[is-promoted],[promoted]';
const blocked = ".login-modal,.captcha-container,#captcha,[role=dialog] form";

// Wait only for rendering in the selected document. Never repeat a scroll,
// navigation, button press or image request while waiting for the next batch.
async function waitForBatch(page,read,ready,timeout=1800) {
  const deadline=Date.now()+timeout;
  while(true) {
    const value=await read();
    const remaining=deadline-Date.now();
    if(ready(value)||remaining<=0)return value;
    await page.waitForTimeout(Math.min(150,remaining));
  }
}

// Each existing single-page reader sees its own tab only while the exact pair is
// intact. A single context route dispatches to the active reader's original guard.
function readerSlot(context,page,peer) {
  const slot={
    page,
    pages() {
      const tabs=context.pages();
      return tabs.length===2&&tabs.includes(page)&&tabs.includes(peer)?[page]:[];
    },
    images:url=>media(slot.site,url),
    on:(...args)=>context.on(...args),
    routeWebSocket:(...args)=>context.routeWebSocket(...args),
    setOffline:value=>context.setOffline(value),
    track() {}, // article normally records guards for unroute. Each slot only stores one.
    async route(pattern,guard) {
      if(pattern!=="**/*")throw Error("invalid");
      this.guard=guard;
    }
  };
  return slot;
}

// Return only visible article fields. No page HTML, account menus or author profiles.
function fields({site,section,selectors,bodySelector,exclude,path,scroll}) {
  const visible = n=>n.getClientRects().length && n.checkVisibility({checkVisibilityCSS:true});
  const clean = s=>(s||"").replace(/\p{Cf}/gu,"").replace(/\s+/gu," ").trim();
  const pick = (parent,sel,owner)=>clean([...parent.querySelectorAll(sel)]
    .find(n=>visible(n)&&(!owner||n.closest(owner)===parent)&&clean(n.innerText))?.innerText);
  const accepted = n=>visible(n)&&!n.closest(exclude)&&!n.querySelector(exclude);
  const sameTweet = n=>[...n.querySelectorAll("a[href]")].some(a=>a.pathname===path&&a.querySelector("time"));
  let root=document;
  if (site==="xiaohongshu") root=[...document.querySelectorAll("#noteContainer,.note-container")].find(accepted);
  if (site==="x") root=[...document.querySelectorAll("main article")].find(n=>accepted(n)&&sameTweet(n));
  if (site==="reddit") root=[...document.querySelectorAll("main shreddit-post")].find(accepted);
  if (!root) return null;
  const [pictures,comments,content,commentBox,imageBox]=selectors;
  const discussion=site==="xiaohongshu"?root:document;
  const replies=[...discussion.querySelectorAll(comments)]
    .filter(n=>accepted(n)&&n!==root);
  const slides=[...root.querySelectorAll(pictures)].filter(n=>accepted(n)&&!n.closest(".author,.comment-item"));
  const source=n=>n instanceof HTMLImageElement?(n.complete&&n.naturalWidth?n.currentSrc:""):
    getComputedStyle(n).backgroundImage.match(/^url\("(.+)"\)$/)?.[1];
  let scrolled=false;
  if(scroll) {
    const container=(parent,sel)=>sel&&[...parent.querySelectorAll(sel)].find(accepted);
    const anchor=section==="comments"?replies.at(-1)||container(discussion,commentBox):
      slides.find(n=>{
        if(!(n instanceof HTMLImageElement)||n.complete&&n.currentSrc)return false;
        const box=n.getBoundingClientRect();
        return box.top>=innerHeight||box.bottom<=0||box.left>=innerWidth||box.right<=0;
      })||
        slides.at(-1)||container(root,imageBox);
    anchor?.scrollIntoView({block:"nearest",inline:"nearest",behavior:"instant"});
    scrolled=!!anchor;
  }
  const gallery=slides.map(source).filter(src=>src?.startsWith("https://"));
  if(section==="images")return {scrolled,items:[...new Set(gallery)]};
  if(section==="comments")return {scrolled,items:replies.map(n=>({
    // Only for the local read cursor. A virtual list may replace a row
    // with another comment containing identical text.
    rowKey:(n.getAttribute("data-comment-id")||n.getAttribute("comment-id")||
      n.getAttribute("data-rpid")||n.getAttribute("thingid")||n.id||"").slice(0,128),
    text:pick(n,content,comments).slice(0,1200),
    likes:pick(n,".like-wrapper .count,.like-wrapper,.reply-like .like-count,#vote-count-middle",comments).slice(0,16),
    reply:!!n.closest(".sub-comment,.reply-container,.sub-comments,.reply-list,.sub-reply-item")
  })).filter(c=>c.text)};
  const info={loadedImages:new Set(gallery).size,loadedComments:replies.length};
  const body=[...root.querySelectorAll(site==="x"?'[data-testid="tweetText"]':bodySelector)]
    .find(n=>accepted(n)&&clean(n.innerText));
  const result={...info,body:clean(body?.innerText).slice(0,150000)};
  if(site==="xiaohongshu") {
    result.heading=pick(root,"#detail-title,.note-content .title");
    for (const [key,sel] of Object.entries({likes:".like-wrapper",collects:".collect-wrapper",commentCount:".chat-wrapper"})) {
      const n=[...root.querySelectorAll(sel)].find(n=>visible(n)&&!n.closest(".comment-item,.comments-container"));
      if(n) result[key]=(pick(n,".count")||clean(n.innerText)).slice(0,16);
    }
  }
  return result;
}

export class Session {
  constructor(context) {
    this.context=context;
    this.refs=new Map();
  }
  async prepare() {
    const {context}=this;
    const [list]=context.pages();
    if(!list||context.pages().length!==1)throw Error("navigation");
    await context.setOffline(true);
    await context.route("**/*",route=>{
      const slot=this.active;
      if(!slot?.guard||!slot.pages().length)return route.abort().catch(()=>{});
      // Each guard also checks the requesting frame against its own main frame.
      return slot.guard(route);
    });
    // Create both while offline, before readSearch installs its popup closer.
    const detail=await context.newPage();
    this.list=readerSlot(context,list,detail);
    this.detail=readerSlot(context,detail,list);
  }
  async reset(slot,site) {
    this.active=null;
    this.current=null;
    await this.context.setOffline(true);
    const {page}=slot;
    slot.guard=null;
    if(page.url()!=="about:blank") await page.goto("about:blank",{timeout:2500});
    if(page.url()!=="about:blank"||!slot.pages().length)throw Error("navigation");
    slot.site=site;
    rednote.start(page,slot.images);
    this.active=slot;
  }
  async jpeg(page,src,size,attempted) {
    if(!src||attempted.has(src))return "";
    const [buf]=await photos(page,[src],1);
    if(!buf) return "";
    attempted.add(src);
    if(!this.scaler) {
      // Never put decoded pixels from one origin into a different site's document.
      this.scratch=await this.context.browser().newContext({offline:true,serviceWorkers:"block",permissions:[],acceptDownloads:false});
      this.scaler=await this.scratch.newPage();
    }
    return encode(this.scaler,buf,size);
  }
  async close() {
    this.active=null;
    try {await this.scratch?.close();}
    finally {await this.context.close();}
  }
  verifyList() {
    const {spec,target}=this.search;
    if(!this.list.pages().length||!sameSearch(new URL(this.list.page.url()),spec,target))throw Error("navigation");
  }
  async more() {
    if(!this.search)throw Error("invalid");
    this.verifyList();
    this.active=this.list;
    // Drain the previous batch before scrolling a virtualized list out of view.
    let batch=await this.results();
    if(!batch.end)return batch;
    const {page,site}=this.list;
    // The retained tab can be in the background, where animation frames used by
    // scrollIntoViewIfNeeded's stability check may be suspended.
    await this.search.cards.evaluateAll((cards,exclude)=>{
      const last=cards.filter(c=>!c.closest(exclude)&&!c.querySelector(exclude)).at(-1);
      last?.scrollIntoView({block:"nearest",inline:"nearest",behavior:"instant"});
    },exclude);
    const next=()=>waitForBatch(page,()=>this.results(),value=>!value.end,2600);
    batch=await next();
    if(!batch.end||site!=="bilibili")return batch;
    // Only an unambiguous, visible in-page Bilibili pager. Never follow a URL,
    // submit a form or authorize a new document for pagination.
    if(await page.locator(blocked).filter({visible:true}).count())return batch;
    this.verifyList();
    const advanced=await page.evaluate(exclude=>{
      const buttons=[...document.querySelectorAll(".vui_pagenation--btns button,button.vui_pagenation--btn-side")]
        .filter(b=>!b.form&&!b.closest("a,form,[role=dialog],[disabled],[aria-disabled=true],[aria-hidden=true],[inert],"+exclude)&&
          b.getClientRects().length&&b.checkVisibility({checkVisibilityCSS:true,checkOpacity:true})&&
          /^(下一页|下一頁|Next|Next page)$/i.test(b.innerText.trim()));
      if(buttons.length!==1)return false;
      const [button]=buttons;
      button.scrollIntoView({block:"center",behavior:"instant"});
      const rect=button.getBoundingClientRect();
      if(!button.contains(document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2)))return false;
      button.click();
      return true;
    },exclude);
    if(!advanced)return batch;
    return next();
  }
  async records() {
    const {cards,spec}=this.search;
    const records=await cards.evaluateAll((els,{spec,exclude,windowSize})=>els.flatMap(el=>{
      const visible=n=>n.getClientRects().length && n.checkVisibility({checkVisibilityCSS:true});
      if(!visible(el)||el.closest(exclude)||el.querySelector(exclude))return [];
      const text=sel=>sel&&[...el.querySelectorAll(sel)].find(visible)?.innerText.replace(/\s+/gu," ").trim()||"";
      const img=[...el.querySelectorAll("a.cover img,.cover img,img.cover,ytd-thumbnail img,.bili-video-card__image img,[data-testid=tweetPhoto] img,img[slot=thumbnail]")]
        .find(n=>visible(n)&&(n.currentSrc||n.src)?.startsWith("https://"));
      const cover=img?.currentSrc||img?.src||[...el.querySelectorAll("section.note-item .cover")].filter(visible)
        .map(n=>getComputedStyle(n).backgroundImage.match(/^url\("(.+)"\)$/)?.[1]).find(Boolean)||"";
      const title=text(spec.title);
      // Bound the transfer even for a page that renders its entire body as a title.
      const ends=title.length>2*windowSize ? title.slice(0,windowSize)+title.slice(-windowSize) : title;
      return [{title:ends,description:text(spec.description).slice(0,180),
        likes:text(".footer .like-wrapper").slice(0,16),
        hrefs:[...el.querySelectorAll("a[href]")].filter(visible).map(a=>a.href),cover}];
    }),{spec:{title:spec.title,description:spec.description},exclude,windowSize:2*TITLE_LIMIT});
    this.verifyList();
    return records.map(({hrefs,...row})=>({...row,title:titlePreview(row.title),
      link:hrefs.map(h=>destination(this.list.site,h)).find(Boolean)}));
  }
  async results() {
    const {spec}=this.search;
    const {site}=this.list;
    const results=[];
    let chars=0;
    for(const row of await this.records()) {
      const {link}=row;
      const key=link?.citation||row.title;
      if(!row.title||this.seen.has(key))continue;
      this.seen.add(key);
      const ref=this.refs.size+1;
      this.refs.set(ref,{site,spec,link,cover:row.cover,title:row.title,search:this.search});
      results.push({ref,title:row.title,description:row.description,likes:row.likes,url:link?.citation||""});
      chars+=row.title.length+row.description.length+80;
      if(chars>=4000)break;
    }
    return {site,results,end:!results.length};
  }
  async open(entry) {
    const {site,spec,link}=entry;
    if(!link)return {reason:"no_link"};
    const context=this.detail;
    await this.reset(context,site);
    const {page}=context;
    // Never take a URL from the request. Only one exact navigation per issued link.
    if(site==="xiaohongshu") {
      const slot={target:link,used:false};
      const guard=async route=>{
        let ok=false;
        try {ok=allowed(route.request(),page,spec,slot);}catch{}
        await (ok?route.fallback():route.abort()).catch(()=>{});
      };
      await context.route("**/*",guard);
      await context.setOffline(false);
      const res=await page.goto(link.href,{waitUntil:"domcontentloaded",timeout:10000});
      if(!res?.ok()||res.request().redirectedFrom()||!slot.used)return {reason:"restricted"};
    } else {
      // article installs its own exact route before navigation.
      if(!await article(context,page,site,spec,link,null,context))return {reason:"navigation"};
    }
    await page.locator(pages[site][2]).filter({visible:true,hasText:/\S/u}).first()
      .waitFor({timeout:1700}).catch(()=>{});
    this.current=entry;
    this.progress={body:0,comments:new Set(),images:new Set()};
    return this.read("body");
  }
  async verified() {
    const {link,site}=this.current;
    const {page}=this.detail;
    if(!this.detail.pages().length || (site==="xiaohongshu"?!sameNote(link,page.url()):
      destination(site,page.url())?.citation!==link.citation))throw Error("navigation");
    if(await page.locator(blocked).filter({visible:true}).count())throw Error("restricted");
  }
  async read(section) {
    await this.verified();
    this.active=this.detail;
    const {page}=this.detail;
    const {site,link}=this.current;
    const snap=(scroll=false)=>page.evaluate(fields,{site,section,scroll,selectors:sources[site],
      bodySelector:pages[site][2],exclude,path:new URL(link.citation).pathname});
    const result={site,url:link.citation,title:this.current.title};
    if(section==="body"){
      const data=await snap();
      await this.verified();
      if(!data)return {reason:"no_content"};
      if(data.heading)data.heading=titlePreview(data.heading);
      const from=this.progress.body;
      this.progress.body+=data.body.slice(from,from+6000).length;
      Object.assign(result,data,{body:data.body.slice(from,this.progress.body),moreText:this.progress.body<data.body.length});
    } else {
      const seen=this.progress[section];
      const pending=new Set();
      const attempted=new Set();
      let scroll=false;
      result[section]=[];
      const collect=async()=>{
        if(scroll)await this.verified();
        const data=await snap(scroll);
        await this.verified();
        if(!data)return false;
        if(data.scrolled)scroll=false;
        let bytes=0;
        const counts=new Map();
        for(const item of data.items) {
          let key=item;
          if(section==="comments"){
            // Equal text can be independent comments. Ignore changing like counts.
            const label=JSON.stringify([item.text,item.reply,item.rowKey]);
            delete item.rowKey;
            const ordinal=(counts.get(label)||0)+1;
            counts.set(label,ordinal);
            key=label+ordinal;
          }
          if(seen.has(key))continue;
          const value=section==="images"?await this.jpeg(page,item,1100,attempted):item;
          if(!value)continue;
          bytes+=section==="images"?value.length:JSON.stringify(value).length;
          result[section].push(value);
          pending.add(key);
          if(bytes>=(section==="images"?1100000:4500))break;
        }
        return true;
      };
      await collect();
      if(!pending.size) {
        // A visible URL alone doesn't establish that the response is usable.
        // Wait for actual pixels or comments, scrolling at most once.
        scroll=true;
        if(!await waitForBatch(page,collect,()=>pending.size))return {reason:"no_content"};
      }
      await this.verified();
      for(const key of pending)seen.add(key);
      result.end=!result[section].length;
    }
    return result;
  }
  async step({action,site,query,ref}) {
    if(action==="search"){
      if(!Object.hasOwn(sources,site))throw Error("invalid");
      this.search=null;
      this.seen=new Set();
      if(!this.list)await this.prepare();
      await this.reset(this.detail,null);
      await this.reset(this.list,site);
      return readSearch(this.list,site,query,{images:this.list.images,start:()=>{},
        scan:search=>{this.search=search;return this.results();}});
    }
    if(action==="more")return this.more();
    const entry=this.refs.get(ref);
    if(!entry)throw Error("invalid");
    if(action==="cover"&&entry.search===this.search){
      this.verifyList();
      this.active=this.list;
      const {page}=this.list;
      const attempted=new Set();
      // Rebind a delayed cover by its issued link, never by a recycled card index.
      const img=await waitForBatch(page,async()=>{
        if(entry.link){
          const row=(await this.records()).find(r=>r.link?.href===entry.link.href&&r.cover);
          if(row)entry.cover=row.cover;
        }
        return this.jpeg(page,entry.cover,600,attempted);
      },Boolean);
      this.verifyList();
      return {site:entry.site,title:entry.title,images:img?[img]:[],end:!img};
    }
    if(action==="open")return this.open(entry);
    if(this.current!==entry||!["body","comments","images"].includes(action))throw Error("invalid");
    return this.read(action);
  }
}

export async function runSession(input=process.stdin, launch=async()=>new Session(await launchReader()),
                                 write=line=>process.stdout.write(line)){
  const lines=createInterface({input});
  let session, closing, cancelled=false;
  const close=()=>{
    if(session)closing??=session.close();
    return closing;
  };
  // EOF must close the context even while navigation is awaiting a page.
  lines.once("close",()=>{
    cancelled=true;
    close()?.catch(()=>{});
  });
  try {
    for await(const line of lines){
      if(cancelled)break;
      session??=await launch();
      if(cancelled)break;
      let answer;
      try {answer=await session.step(JSON.parse(line));}
      catch(err){answer={reason:["no_cards","restricted","navigation"].includes(err.message)?err.message:"unavailable"};}
      if(cancelled)break;
      write(JSON.stringify(answer)+"\n");
    }
  } finally {
    lines.close();
    await close();
  }
}
if(process.argv[1]&&import.meta.url.toLowerCase()===pathToFileURL(realpathSync(process.argv[1])).href.toLowerCase())
  runSession().catch(()=>{process.exitCode=1;process.stdin.destroy();});
