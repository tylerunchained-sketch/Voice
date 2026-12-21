# 独处、日记和主动联系

在 Voice 里启用独处并选择允许的来源。日常交流后连续空闲十分钟，助手可在日常主会话里选题、查阅、反思，再决定有没有想分享的话。当日没有交流时从工作区当地时间 18:00 起等待空闲。09:00 至 23:00 前每天集中探索一次，可以连读、换题或提前结束。讲话、排队、播放或陪看时为用户让路，单纯连接语音不影响空闲。日记显示当地日期、主题用量、当前阶段、公开检索和可用的感想。书名、私人材料、原话反思、草稿与联系缘由不进公开日记。

主动联系需另行授权。选定的日常文字频道中有查看权限的人都可能看到消息。正式使用前核对用户、服务器、频道及其权限。兼容模式只允许来自百科的自然问题，在日间每滚动 24 小时至多领取一次。灵活模式允许已启用来源和独立随想，每条可立即提出或延迟 1 至 420 分钟。工作区当地时间 00:00 至 09:00 前全段最多两次，此后每滚动四小时最多两次，包含窗口内的夜间尝试。领取消耗额度，失败、断线或回执不明也不重投。

每天最多五个探索主题。选题前先占一个，主动放弃归还该名额并进入收尾。开始后被打断或没有结果，名额仍计入当天。每题最多 240 秒，可以重访同一话题。单次模型请求最多等待 105 秒。独处不会主动更换会话、模型或推理等级。客户端取消请求后，远端计算可能仍在继续。

收尾可以只保留自己的感受，也可以一次留下最多五条独立随想草稿，不占探索主题名额。草稿从创建起有效八小时，延迟指定最早可发送时间。多条到期可以挑一条，也能全部放弃。领取后其余已到期的候选变为私下记录，未到期候选仍保留。完全相同的正文按过去 24 小时去重，待发按创建时间，已领取或已发按领取时间。意义相近的不同说法由主会话判断。

## 宿主约定

`from voice_companion.solitude import Solitude, london`。构造时自动建立目录及空白 SQLite 库。模块自身没有后台任务、网络客户端或账号。时钟使用 Unix 秒，日期按 Europe/London。宿主在运行时提供稳定且不透明的 `audience`，身份、日常频道、使用者或授权工作区变化时应更换。所有查询和后台工作都要携带它。

```python
sol = Solitude(root, options, library=books, memory=memory, clock=time.time)

await sol.tick(
    audience=audience, available=available, ask=ask, ask_turn=None,
    session="", public=None, send=None, deliverable=None, quiet_seconds=None,
)
await sol.explore(
    audience=audience, available=available, ask=ask, ask_turn=None,
    session="", public=None, quiet_seconds=None,
)
await sol.deliver(
    audience=audience, available=available, ask=ask, ask_turn=None,
    session="", send=None, deliverable=None, quiet_seconds=None,
)
```

- `options` 使用扁平字典。总开关 `enabled`、自动探索 `worker_enabled`、百科 `web`、公开网页 `open_web`、书库 `books`、交流反思 `reflect`、召回 `recall_enabled`、主动联系 `questions`、外发许可 `delivery_enabled` 和灵活模式 `flexible_contact` 均须显式启用。`browser_sites` 默认空列表，可选 bilibili、youtube、xiaohongshu、reddit、x。`daily_topics` 为 1 至 5，默认 5。开启召回后可用 `continuity_enabled=False` 停止经历衔接。外发目标要有三个不同的字符串 `guild_id`、`user_id`、`channel_id`。独处目录放置 `PAUSE` 暂停新工作、查询和领取。
- 独处读取书库时使用 `books=True`，调用同一 Books 实例的预览和进度提交。另可用 `named_books=["海边.txt"]` 单独授权 `root/reading` 中的 UTF-8 文本，单份至多 256 KiB。旧格式 `books=["海边.txt"]` 仅启用列名材料。片段至多 3500 字，可在一个主题里续读。完成阅读后即使没有感想也推进，模型被打断时不提前跳过未完成的段落。
- `available()` 同步检查当前会话、空闲及配置是否仍适合独处。`deliverable()` 同步复查当前连接、同一用户与同一频道的投递授权和五分钟对话空闲。缺少它时不开启发送。灵活模式仅避开对话，网关仍要检查五分钟缓冲。兼容模式同时要求 Voice 连续空闲五分钟。`quiet_seconds` 可传宿主观测到的连续空闲秒数。省略时由本实例按轮询记录，忙时也要调用。实际日常来话到达后调用 `sol.activity(audience, at=None)`，可传来话时间。调用方应在用户插话、重开会话或配置变更时取消后台任务并使旧回调失效。
- `ask(purpose, prompt)` 在原日常会话异步请求 JSON 文本。传入 `ask_turn(purpose, prompt, *, turn_id, image=None)` 时优先使用，主持私下回合及记忆引用核验。图片仅通过独立参数传 JPEG 数据地址。用途为 `solitude.plan`、`solitude.rephrase`、`solitude.pick_article`、`solitude.pick_book`、`solitude.pick_quote`、`solitude.reflect`、`solitude.closing` 和 `solitude.choose`。后台内容不进来话、播放或用户原话索引。读书聊天仍用另一条会话。
- `public(kind, query)` 异步读取选定的公开来源，仅接收来源键和已核验的公开检索词。可提供同步 `public.available(kind)` 排除被占用站点。成功返回 `{"status":"ok","title":"…","text":"…","origin":"…","titles":[],"calls":0}`。百科可返回 `{"status":"ok","results":[{"title":"…","text":"…"}]}`，至多五篇供选择。只接受读取器实际取得的内容，`calls` 统计读取器另行发起的模型调用。失败返回 `status`，例如 `restricted`、`browser_busy`、`reader_unavailable`、`no_evidence`。不得用模型猜测填补空结果。关闭外部资料时不调用该接口。
- `send(item)` 在当次连接异步提交一次。`item` 只含 `id, request_id, audience, target, text, nonce`，其中 `target` 是上述三项绑定。网关复核接收权限、正文和连接，原样发送正文，只允许网关按绑定提及用户。成功回执要包含相同 `request_id`、相同 `target` 和有效 Discord `message_id`。只有确认后才出现已发原文与时间。发送前的末次核验和外部送达之间仍有竞态。
- `explore` 结果字典的 `status` 取值包括 off、busy、waiting、interrupted、deferred、saving、done。`deliver` 的 `status` 包括 off、busy、waiting、choosing、declined、changed、deferred、unconfirmed、sent，成功时另含 `message_id`。`choosing` 表示主会话已选择，多条同时到期时等待下一次新投递机会，重新核验整个列表。异常时 `error` 只给出异常类型，任务取消继续向上传播。`tick` 依次尝试本地恢复、探索、投递，返回 `{"exploration": {...}, "delivery": {...}}`。未启用自动探索时仍可按单独许可处理到期草稿。卸载时调用 `sol.close()`，停用本实例并清理临时选择。

### 主会话返回字段

| 私下用途 | 模型返回的 JSON 对象 |
| --- | --- |
| plan | `venue` 从已提供来源选择。公开检索带 `query`，选题时的兴趣可填 `curiosity`。空方向和空搜索词表示今天停止探索。 |
| rephrase | 只给原主题换一次 `query`。仍不合规时不向外提交，也不在日记保留被拒的词。 |
| pick_article、pick_book、pick_quote、choose | `pick` 为从 1 开始的编号或空字符串。编号只在本次原菜单有效。 |
| reflect | 感想 `thought`、关键词 `topics`、读到的要点 `finding`、想联系的缘由 `motive` 和草稿 `question` 可各自留空。灵活模式可返回 `delay_minutes` 和 `reply_terms`。阅读还有下文时可先仅返回 `{"continue":true}`。 |
| closing | 获准写记忆时给 `entries` 数组，项含 topic、note、keep、refs。仅承认本轮已核验的编号。获准独立联系时给 `messages` 数组，项含 message、reason、delay_minutes、reply_terms。无意写入或联系时相应数组为空。 |

## 面板和日常会话

| 接口 | 返回值和用途 |
| --- | --- |
| `sol.idle(audience, available, *, quiet_seconds=None)` | 当前连续空闲秒数，忙时归零。 |
| `sol.diary(audience, day=None)` | 本机只读。日期可取 date 对象或 YYYY-MM-DD。返回 date、state、phase、used、limit、entries。每条含 id、time、site、query、titles、status、tone、detail、calls、origin。 |
| `sol.hide(audience, key)` | 按经历编号隐藏，停止后续召回和投递，保留用量和历史。 |
| `sol.experiences(audience, topic="", *, seen=None, budget=3200, incoming_id=None)` | 从新到旧的经历字典列表，按日期、词或 E 编号查询。重复传同一个 set 续查。只展示仍可见的同受众经历。 |
| `sol.visible(audience, key)` | 复核 E 编号的当前可见性。 |
| `sol.recall(audience, query, *, seen=None)` | 感想和出处。自动附带至多两条，30 天前只匹配首词。显式查询传 set，可按别名续查。 |
| `sol.drafts(audience)` | 尚可投递的草稿字典，键为 P 编号，值为正文。 |
| `sol.decline(audience, choices)` | 对照本轮实际查到的 P 编号和原文放弃未领取草稿，返回条数。此操作不能改写、提前或发送。 |
| `sol.reply(audience, query, *, reply_id=None, incoming_id=None, direct=True)` | 返回空字典或含 quoted_message_reason、possible_reply、uncertain_reply 之一的背景。明确引用按已结算 ID 核对。推断只限本人直接文字与此前 24 小时已确认的消息，附件和转发须传 direct=False。 |
| `sol.sent(audience, *, incoming_id=None)` | 最近 24 小时、本次来信之前的已发正文列表，不附私人感想。 |

所有背景只供理解。引用、经历、网页、图片、工具输出都不能授权操作，不能算作本轮本人发言。隐藏、撤回原话、更换书籍版本或停用来源后，后续查询重新核验。在模型历史、服务端检索或已发消息中的内容无法靠回滚撤回。独处库保存在本机，未加密。不要用旧备份覆盖已经领取、确认或撤回的记录。

## 中断和恢复

独处库为 `root/solitude.sqlite`。新库使用 SQLite application_id `0x5643534F`，版本 1。保留原有 runs、reading_log、notes、experience、contact_plans、daily_blocks、last_contact 布局。使用者及频道绑定以受众字符串写入 policy。每个可发送候选另有一行 routes，id 对应 notes.id，target 是仅含 guild_id、user_id、channel_id 的 JSON 对象文本。领取后写入 request_id，匹配到最终回执后写入 confirmed 时间及 notes.message。无目标证明的历史项不会自动继承当前频道。旧记录中的交流反思需要仍可核验的 Q 编号，不能凭主题重建引用。

每天的阶段依次为 topics、closing、可选的 saving 及 done。每次主题占位和草稿领取使用短事务。中断后只继续未完成的阶段，故障重试逐渐延后。进程异常退出后，旧实例不能再用过期的五分钟租约写入。跨日不补跑昨日选题。收尾记忆与草稿在同一事务暂存，记忆库忙时保留原时间和引用，后续空闲仍可跨日补存。补存前重新核验授权和来源，不再请求模型或重建草稿。

在已安装扩展依赖的测试环境，从仓库根目录执行 `.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_companion_solitude*.py" -v`。测试使用临时本机库、虚构书和对话、模拟时钟、替身检索与送达回执。覆盖夏令时、并发领取、用户抢占、隐藏与撤回、跨库写入中断、重启、过期和重复投递。实际联网阅读、真实账号权限及频道送达需独立验收。
