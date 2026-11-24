# 企微本地接收测试

状态：2026-11-10，本机工作台接入 200–204 五台企微专用机。接收服务沿用原账本，回调使用本机模拟 CPS。实际 CPS 回调及线上租约仍待联调。

2026-11-24 整合：86656 的 210、212 仅用于接收个人微信单聊，不开放发送或生产回调。任何 USB 设备都须从仓库外的私有文件取得映射：设置 `PHONECLOUD_LOCAL_WECOM_DEVICE_MAP` 为本机拥有的绝对路径，文件权限 0600，内容是 `{"212":"<USB设备序列号>"}` 这类映射。示例须替换为实机确认的序列号；不会从库存或旧常量自动选择设备。此目录不进入业务部署包，未加入平台路由或常驻服务。

只有需要复核历史原生页面时，才在受限本机工作树按需放入原 `fixtures/`。此目录不纳入 Git，缺失时相关历史回放用例明确跳过；86656 合成用例与缺省授权保护不依赖这些记录。

使用现有 Mac ADB 和已安装的 Poco。首次为企微消息列表中的会话建档，之后按会话角标增量同步，也可手动回查指定会话。没有角标不能证明没有新消息。

## 新手机首次初始化

初始化范围是**企微消息首页可以滚动到的全部会话**，含微信客户、其他外部联系人、内部单聊和群聊。范围标识为 `recent_chats_v2`。升级会重新核对消息列表，保留旧会话标识、历史、检查点和回传记录。

将白名单中的手机配置为 `"phones":{"200":[]}`，或显式设置 `"autoDiscover":true`，即可自动发现消息列表，无需事先填客户 ID。初次扫描核对两遍名单。新会话建立历史检查点，已经同步的会话沿用原检查点。重启继续未完成的核对。物理适配器登记本地 200–204，实际启用以本地聊天白名单为准。203 已装 Poco 并绑定账号，遇到企微登录页时等待手机端登录。

1. 扫描近期列表，并把名单与游标持久化；完整扫描两遍核对成员。近期消息导致排序变化可以接受，成员变化须重新核对。列表对齐失败最多从头重试两次，不重置已有消息检查点。
2. 每个可唯一定位的会话都纳入建档。上报 `user_name` 使用列表显示名称，只有可核实的微信客户备注 ID 写入 `lead_id`。同名或身份不明的条目单独待核对。
3. 每个会话单独分页读取本机历史。初次最新位置作为历史边界，历史草稿、最旧边缘和版本持久化，每片段让出手机。普通重启保留名单及草稿，其他会话或人工操作改变位置时先寻找原边缘，找不到则报缺口。
4. 该会话历史完成后，在同一事务保存消息、outbox和正式检查点，并立即逐条回传，不等整台手机或整轮完成。期间新到且在冻结边界之后的消息留待随后增量读取；不能确认历史/实时边界时不触发CPS自动回复。
5. 初次读取按会话分段运行。没有可执行的历史任务时也能检测角标，避免一个待核对会话阻塞其它会话。设备各自调度。

状态分别为`discovering`（扫描中）、`backfilling`（历史导入中）、`needs_mapping`（已有就绪会话，但仍有待关联条目）、`ready`（本轮范围内已处理完）。`inventoryComplete`只表示名单核对完，不代表所有历史或CPS交付完成。状态还包含扫描遍数/页数、已发现条目、已排除条目、已关联/就绪会话、历史草稿和积压数量；待关联名称只保留在受限数据库，不输出到普通日志。

同一设备上无法唯一识别的同名条目保留待核验。已确认的非聊天功能入口会退出同步队列。只显示时间和空卡片容器的会话保留待核对，只有正文实际可读才会入账。历史分页会分段接续。只读系统卡片保留已验证布局的可见文字，使用 `direction=system`、`msg_type=system_card` 和 `event_type=message.system_observed`，不能当作客户来信触发自动回复。

202 真机确认客户联系、行业资讯、打卡属于功能入口。使用已知页面类型或已验证的只读布局和精确标题识别，确认后记录排除状态，后续角标也不重试。历史草稿以同一次读取的消息和页面指纹定位，避免内容相同但滚动位置不同导致反复回到旧位置。

201、204 真机的 Poco 读取会话在滑动后可能无响应。两台在同一手机锁内先核验并关闭本次读取器，再滑动一次，等待 0.8 秒后从同一企微页面建立新读取会话。再次确认页面后才继续读取。检测到 Appium 或 UI Automator 占用时等待释放。

首次历史与名单进度存入独立的三个`bootstrap_*`表，旧接收账本只做新增表升级，保留原消息编号及ACK。单个会话最多暂存100000条，超过容量或遇无法对齐/未支持的媒体明确停止该会话，不假报全量；删除的聊天或手机未保存的内容不能恢复。同名等无法唯一定位的条目需要另行核验；没有ID本身不阻断。后续新增会话的持续自动发现与正式CPS协议另行完善，不把当前固定初始化名单当成永久全客户覆盖。

## 接收链路

1. 首轮之后处理角标唯一命中的会话，或用户指定的主动回查。后台会分段扫描消息列表的不同屏幕，发现未知会话角标时重新核对名单。
2. 取得现有本地开发设备互斥，确认ADB进程身份未变、无其他开发任务、无既有Poco reader，必要时唤醒无密码锁屏。
3. 微信客户有可核实备注 ID 时仍可按完整 ID 搜索。其他会话按消息列表中的唯一标题打开。进入后核对聊天页结构和标题，已验证的群聊允许标题附带人数。接收范围和测试回复授权独立配置。
4. 到最新消息窗口，再向旧页读取并寻找持久检查点。首次历史必须读取到可确认的边界；跨页无法对齐、同文窗口含糊、未支持的媒体或超出预算时保留检查点并报错。
5. 每条消息分配独立发生序号、message_id及event_id，和回传队列在同一事务落库后推进检查点。相同文字不按哈希合并。
6. 本地CPS模拟端持久化后ACK；失败只重投同一event_id，不能重新采集生成第二份。出站观察单独标记，不作为客户来信触发自动回复。

首次导入标`backfill`，已有检查点后确认新增的消息标`live`。没有原始msgid，UI历史删除、周期性同文及页面缺失仍可能无法唯一对齐；错误必须可见，不能承诺绝对全量。群聊成员的原生身份、消息原发送时间及媒体原文件尚未完整取得，当前仅按会话归属和可见收发方向保存。当前回调是本地测试协议，尚不是可交付CPS调用的正式聊天API。

200实测的语音布局可读取时长和已显示的转写，按`msg_type=voice`单独上报：`content`为空、`duration_seconds`为时长、`transcript`为可空页面转写、`media_status=not_collected`明确未取得原音频。不播放、下载或将转写冒充普通文本；连续同文/同语音仍保留独立发生项，含糊上下文仍报错。其他未知媒体保持`chat_message_type_unsupported`，不跳过；会话消息序列就绪不代表媒体文件完整。

200实测的小程序卡片按`msg_type=mini_program`上报，`display_texts`只保留两项可见文字，`content`为空且`media_status=not_collected`。不猜卡片URL或app_id，不点击卡片，不将其当作普通文本；缺少“小程序”标签或不符合已核验布局的卡片仍拒绝猜测。上述元数据不是完整语音/卡片转发协议，正式CPS须确认支持后才能启用。

聊天向旧页采用短距离慢拖动，保留长气泡两侧的完整消息重叠；近期列表仍使用原列表手势。跨页对齐继续要求至少两条非同文上下文，不以单条内容相同或忽略缺口拼接。恢复草稿时最多寻位24步，单次手机任务总上限仍为120秒；超预算保留草稿，不能宣称无限历史一定在一轮完成。接近任务总预算前主动保存草稿/寻位阶段并释放本次租约。首页临时显示“收取中…”时，还须同时存在近期列表、搜索入口和底部菜单，搜索覆盖页及聊天页不能冒认首页。

长文字贴边且头像移出屏幕时，原始可读文字先作为`direction=null`的待确认观测保存在历史草稿；重叠页至少两条不同的有序内容对齐后，才用实际可见头像补齐方向。已知方向冲突、单条或全同文窗口仍拒绝合并；未确认方向不能进入正式消息表或outbox。普通增量只可省略已确认旧检查点之前的待确认前缀，不能省略新增消息。残缺卡片缺类型标签时等重叠页确认；若最新边界仍残缺则明确报错，不能把最新一条丢掉后宣布完成。

## 接收上报的名称字段

本地聊天事件新增`user_name`，原样使用对应会话显示名称；`lead_id`可以为空。示意业务字段：

```json
{
  "conversation_id": "<本方持久化会话编号>",
  "user_name": "客户显示名称",
  "lead_id": null,
  "msg_type": "text",
  "content": "消息正文"
}
```

`conversation_id`仍用于区分会话，`event_id`用于回调去重。已有数字备注 ID 及原消息编号保留，新增群聊和内部会话使用本地会话编号，其 `lead_id` 为空。重扫使用原账本标识，不改写已生成的消息或回调体。

这项仅改变接收及本地回调草案，不启用回复发送。后续发送不能只按可能重名的显示名称猜收件人，正式CPS聊天协议仍须定稿。

## 主动同步单个会话

给 CPS 联调时可在隔离账本启用一个签名账号，配置见[本地聊天 API 联调契约](contract/cps-wecom-chat-api.md)。该契约不从主平台对外提供，现有工作台继续使用下述本地 Bearer 入口。

在本地接收进程加上 `--query-port 8799` 开启 `POST /api/v1/chat/conversations/sync`，地址仅监听 `127.0.0.1`。在权限为 0600 的本地配置里设置随机生成的 64 位小写十六进制 `queryToken`，调用时通过 `Authorization: Bearer <token>` 传入。测速时加 `--query-only` 暂停首轮和红点检查，回调队列继续处理。

```json
{
  "conversation_id": "<聊天事件中的会话 ID>",
  "after_occurrence": 14,
  "limit": 20
}
```

每次请求按事件里的会话 ID 定位已建档会话，现场读取并核对上次检查点。事务提交后按序号返回本方账本记录。显式传 `after_occurrence` 时只返回比该值大的记录，从旧到新排列。省略时返回最新一页。`limit` 为 1 到 100，默认 20。用 `next_after_occurrence` 续取，`has_more` 表示还有已存记录待取。重复读取使用原事件 ID，CPS 可以与回调共用去重规则。

成功响应的 `new_messages` 是本次从手机新增入库数，`messages` 是按请求游标返回的记录，两者可以不同。返回 `checked_at` 作为本次核对时间。`timing_ms` 分别报告 `setup_ms`（占用检查、唤醒和启动）、`read_ms`（进入会话和核对）、`cleanup_ms`（释放 reader）及 `server_ms`（处理请求到准备响应）。调用端应从发请求计时到读完响应体。

接口和后台轮询共用进程内每台手机的操作锁，以及原有本机开发设备锁。手机占用、历史未就绪或游标领先时返回 409，未知会话返回 404，采集缺口及其他设备错误返回 503 和具体错误码。只有成功核对后才返回 `status: synced`。正式 CPS 的认证、云端路由和忙时的异步任务协议另行对接。

在请求体里加 `"mode":"background"` 可先取已有记录。HTTP 202 返回 `status: cached`、原有分页字段和 `refresh.id`。请求返回时，`refresh.status: pending` 表示手机核对仍待完成。同一会话已有待完成任务时，后续请求返回同一个任务 ID。任务写入本地 SQLite，重启后可以接着处理。设备临时被占用时最多尝试五次，仍未取得设备或发现采集缺口时记录失败。

只查账本或读取后续页时传 `"mode":"cache"`，HTTP 200 返回同样的分页字段和 `status: cached`。此模式不返回回查任务、不创建任务、不占用手机。显式回查一次后用纯缓存方式翻页。

`GET /api/v1/chat/conversations/sync/<conversation_id>` 返回该会话最新回查任务，使用同一个 Bearer 授权头。`refresh.status: synced` 表示手机核对完成，`new_messages` 为本次新增数。状态为 `failed` 时可看 `error`。每条新增消息和待回调事件随采集检查点一起提交，CPS 按 `event_id` 去重并确认。已建档会话的主动回查成功时可同时完成其首轮核对。核对完成与 CPS 确认投递分别记录。

可用以下命令测本机 HTTP 往返时间。将与本地配置匹配的 `Authorization: Bearer …` 授权头放在权限为 0600 的本机文件。响应内含聊天记录，示例将响应体丢弃，只显示状态码和总耗时。

```sh
curl -sS -o /dev/null -w 'HTTP %{http_code} %{time_total}s\n' \
  -X POST http://127.0.0.1:8799/api/v1/chat/conversations/sync \
  -H 'Content-Type: application/json' -H @/private/path/chat-auth-header \
  --data '{"conversation_id":"<conversation_id>","after_occurrence":14}' --max-time 155
```

## 本地运行

使用现有已具备Poco和psutil的Python环境；不在此入口自动安装依赖、Poco或管理ADB。仓根运行：

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/wecom-chat-receiver:windows-agent/scripts python3 -m unittest discover -s tools/wecom-chat-receiver -p 'test_*.py'
```

将下列示例补齐后保存到仓库之外的受限目录；账户手机号、聊天数据库和真实回调凭据不能提交Git。现有本地加好友开发服务和本入口须使用同一个`mutexDirectory`，且提供该服务真实账本作为占用检查。未知占用不自动清除。

```json
{
  "phones": {"200": ["61110200"]},
  "developmentDeviceAllowlist": ["200"],
  "accounts": {"200": "<实际企微登录手机号>"},
  "ledger": "/private/path/receive.private.db",
  "mutexDirectory": "/private/path/existing-device-locks",
  "developerLedger": "/private/path/existing-developer-ledger.private.json",
  "callback": "http://127.0.0.1:8798/chat/events",
  "tickSeconds": 5
}
```

`phones` 和 `accounts` 用于登记设备及企微账号，`developmentDeviceAllowlist` 决定哪些已登记设备能使用企微聊天。名单使用手机编号字符串，变更后重启本地聊天接收器。缺省或空名单会暂停所有设备的聊天轮询、回查、回复和待回传事件。移除设备时保留历史、原任务及回执。旧的单会话测试回复仅支持 200 号；管理员聊天窗口可按下节显式启用白名单内的已核验客户单聊。工作台通过本地接收器查询生效名单。

## 本地聊天窗口与手动发送

`chat-window.js/css` 提供会话搜索、聊天气泡、已有历史翻页和底部发送区；由原本地管理员网关提供数据，生产页面和 API 不变。`prepare-chat-window.py --base <原本地网关目录> --output <独立暂存目录>` 仅生成指定基线的最小补丁和静态文件，不直接更新服务。应用前备份并检查文件哈希；浏览器需要刷新以加载新版本。

在原受限接收器配置中显式设置 `workbenchReplyEnabled: true` 可启用本地管理员回复，不能同时配置旧 `replyTestLead` 或 `cpsChat`。发送沿用 `POST /api/v1/chat/messages/send` 的 `conversation_id`、`client_message_id`、`text`，查询沿用 `GET /api/v1/chat/messages/send/{message_id}`。本地网关继续校验管理员、Host 和 Origin，再代理 Bearer 请求。CPS 签名模式和权限不因此扩展。

仅允许开发白名单内、已建档且完整显示名称等于数字备注 ID 的客户单聊。任务冻结手机、账号、会话和正文，使用 `workbench_reply` 持久化状态。同请求号同正文返回原任务，改会话/正文冲突；未知发送结果阻止该会话后续发送。每台手机按自己的队列处理，与接收共用物理租约；最多连续两次回复后给回查或角标检测一次机会。进入聊天后即使发送前失败，也安排一次接收回查，避免打开会话消掉红点后漏采。

页面以当前登录用户和会话隔离草稿与原请求号；网络超时后查原任务，手动重试仍复用原请求号。`unknown` 不自动重发。仅支持最多 100 个 Unicode 字符的单行文本，中文输入法确认回车不触发发送。原生设备使用独立、哈希固定的 `wecom-reply-action.jar` 设置文本或执行一次发送动作；先确认客户、页面、文本和按钮，再持久化发送声明。原生窗口树短暂为空时只重试读取，不重放写入或点击。实现依据为 Android 官方 [ACTION_SET_TEXT](https://developer.android.com/reference/android/view/accessibility/AccessibilityNodeInfo.AccessibilityAction#ACTION_SET_TEXT)。此发送组件独立于只读快照，不修改投屏控制链路。

自动初始化可将上例`phones`改成`{"200":[]}`，并增加`"autoDiscover":true`；`inventoryPageBudget`默认3页，`historyPageBudget`默认3页。真机断点验收使用每片段1页，刻意验证跨进程接续，不将测试参数当固定生产配置。

两个终端分别启动模拟CPS与接收测试，路径均指向自己的受限测试目录：

```sh
python3 tools/wecom-chat-receiver/mock_cps.py --database /private/path/cps-mock.private.db --port 8798 --fail-first 1
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/wecom-chat-receiver:windows-agent/scripts python3 tools/wecom-chat-receiver/run.py --config /private/path/pilot.private.json --seconds 120
```

回调只允许IPv4 loopback，不跟随重定向、不访问CPS真实地址。可在受限配置中增加`callbackSecret`，模拟端的程序接口支持相同测试密钥验签；不会沿用或修改原加好友凭据。`--fail-first 1`让模拟端保存第一条事件后返回503，验证丢ACK时重试不会生成重复事件。

`tickSeconds` 是检查企微消息列表角标和待办的间隔。系统通知不会触发同步，旧配置中的 `notificationSource`、`foregroundUnread` 和 `reconcileSeconds` 不再参与调度。需要查漏时，主动同步接口可以刷新指定会话。

手机亮屏、未锁屏且在企微消息列表时，检查 `db5` 内各行的 `lb8` 角标，并在进入前重新核对。同屏的角标依次处理，列表还会分段滚动以覆盖屏外的行。一轮巡扫回到列表顶部后休息 60 秒，普通可见角标检测继续。底栏总角标不属于任何会话。已有 Appium 或 Poco 读取任务占用时跳过检测。

已识别的图片样式或卡片保存为附件记录，保留可见标签及 `media_status=not_collected`。只读入口若只暴露时间和空容器，状态显示待核对。已确认的“消息(未连接)”标题可以用于读取手机缓存，但不能据此证明网络已恢复或新来消息可达。

专用本地设备可显式设置 `"autoRecoverMessageList":true`。取到设备锁并核对开发任务/独立读取器后，息屏用正常唤醒键，确认已亮屏才请求关闭无密码锁屏；无操作至少 15 秒时，从系统桌面打开企微，或在企微停在其他页面时仅重启企微。恢复后重新识别消息列表；唤醒与页面恢复各自每 15 秒最多尝试一次，连续两次重启仍未确认列表则停止重启，直到重新观察到消息列表。其他应用、密码锁、未知系统窗口或已知占用保持等待。接收器结束时的 `badgeMonitor` 记录最后观察状态。

每台手机同一时刻只处理一项页面任务，另有独立回传线程。首次建档按片段接续，历史检查点完成后补做一次增量核对。待核对进度、消息和待回调事件同时提交。单个会话连续读取失败时，按 15、30、60、120 秒退避，重启后继续原退避，成功后清零。首轮未完成时，其他近期会话仍可继续核对。日常阶段每做一次旧任务重试，就给新红点一次检查机会。

Ctrl+C停止接收入口，等待在途读取收尾；只关闭自己创建的RPC、reader和forward。不会重启ADB、切身份、改key或重载共享Agent；不改投屏、短信、查名和加好友生产代码。它尚未与生产物理租约服务接通，禁止将此本地入口直接放入线上共享Agent运行。

## 结果与排错

结束时仅输出统计、会话状态和错误码；正文、通知原文、账号信息及mock回调保存在受限SQLite中。设备状态、最后成功对账、待回传数量和同步缺口分别判断。

| 错误 | 含义与处理 |
| --- | --- |
| `chat_device_busy` / `local_developer_task_busy` | 其他本地任务占用，等待归还；不删锁 |
| `local_adb_changed` | 原ADB身份或进程变化，停止本入口，不自行恢复server |
| `chat_unlock_requires_user` | 密码锁或无法确认锁屏，等待用户解锁 |
| `chat_wecom_login_required` | 企微停在登录页，等待用户登录 |
| `chat_home_navigation_failed` / `chat_search_control_unknown` | 首页/搜索入口未确认，停止该次导航 |
| `chat_contact_not_found` / `chat_contact_ambiguous` | 找不到精确外部联系人或结果不唯一，不猜客户 |
| `chat_anchor_missing` / `chat_anchor_ambiguous` | 无法唯一对齐原检查点，不补造消息 |
| `chat_page_overlap_missing` / `chat_page_overlap_ambiguous` | 相邻历史页没有足够或唯一的重叠；保留草稿和错误，不跳页标完成 |
| `chat_clipped_message_unresolved` | 最新消息仍为无法确认类型的残缺卡片；不把它省略后推进检查点 |
| `chat_direction_unresolved` | 历史边界到了仍未取得某条观测的真实收发方向，不上报猜测结果 |
| `chat_history_budget_exceeded` / `chat_initial_history_incomplete` | 本次历史没有完成，保留原状态 |
| `chat_message_type_unsupported` / `chat_oversize_text_requires_reconciliation` | 当前窗口存在未支持的内容，不假报采集完整 |
| `chat_readonly_content_unavailable` | 只读消息行缺少可读取正文或已验证卡片结构，保留待核对，不把时间当正文或空会话 |
| `chat_reader_cleanup_unconfirmed` | 自建reader收尾未获证明，记录异常，不扩大为全局清理 |
| `bootstrap_inventory_scope_changed` | 当前游标不属于近期列表，拒绝混用旧全客户扫描结果 |
| `bootstrap_inventory_anchor_missing` / `bootstrap_inventory_anchor_ambiguous` | 列表重排或无法唯一定位；保留证据并进行有界重扫，已有消息不回退 |
| `bootstrap_history_resume_anchor_missing` | 历史草稿边缘无法找回，不从头重复创建消息 |
| `bootstrap_history_revision_changed` | 草稿已被其他写入推进，拒绝覆盖 |

## 可选监听组件

`android-agent/WecomReceiver` 是历史实验用的独立通知监听组件。当前接收器不连接该组件，也不需要安装它。

架构与协议的原始设计保留在独立接收器源分支；本版本仅合入本机入口和隔离联调材料。
