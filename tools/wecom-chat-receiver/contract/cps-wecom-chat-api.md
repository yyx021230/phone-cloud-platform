# CPS 企微聊天对接文档（本地联调）

> 版本：v1.0（联调确认稿）
> 日期：2026-11-16
> 适用范围：聊天消息上报、回复下发、回复结果查询、聊天记录查询及指定会话回查
> 本文按当前聊天接口实现整理，双方据此确认能力并开展联调；不代表生产入口已经开放。
> 本分支只将本文作为本机隔离联调契约，不新增主平台路由、线上监听或正式回调。

## 1. 对接范围与流程

| 接口 | 方向 | 方法 | 路径 |
| --- | --- | --- | --- |
| 聊天消息上报 | 云手机平台 → CPS | POST | CPS 接收地址，建议 /api/v1/chat/events |
| 回复下发 | CPS → 云手机平台 | POST | /api/v1/chat/messages/send |
| 回复结果查询 | CPS → 云手机平台 | POST | /api/v1/chat/messages/query |
| 聊天记录查询及回查 | CPS → 云手机平台 | POST | /api/v1/chat/conversations/sync |

业务流程：

1. 云手机平台首次读取新接入手机的近期聊天及实际保留的可读历史，逐会话上报历史消息。
2. 后续检测企微消息列表的未读红点，打开对应聊天，同步新增记录并上报 CPS。
3. CPS 验签、按 event_id 去重入库，返回确认；按 conversation_id 管理会话，按 occurrence 排列消息。
4. CPS 需要回复时，下发会话 ID、业务回复号和文本；平台先返回受理结果，再操作手机发送。
5. CPS 使用原业务回复号查询发送结果，不能将“已受理”当作“已发出”或“对端已收到”。
6. 查看聊天先读平台已有记录；需要刷新某个会话时提交后台回查，有新增消息再上报 CPS。

conversation_id 是平台返回的会话关联标识，CPS 必须原样保存，不能按名称或手机号自行生成。client_message_id 是 CPS 为一条回复分配的业务号，受理、重复请求和结果查询均使用相同值。

本次聊天接口不包含企微加客户。加客户及全部设备状态查询见[企微客户对接文档](./cps-wecom-integration-api.md)，字段与响应格式分别处理。

## 2. 通信与数据约定

| 项目 | 约定 |
| --- | --- |
| 传输协议 | HTTP POST；完整地址及是否由 HTTPS 代理接入，在联调前确认，以实际发放地址为准 |
| 请求格式 | JSON，Content-Type: application/json; charset=utf-8 |
| 字符编码 | UTF-8 |
| 参数位置 | CPS 调用平台时，业务和公共签名参数均放在 JSON Body；不使用 Authorization 或查名接口的 Header 签名 |
| 字段命名 | 严格使用本文字段名，区分大小写 |
| 会话 ID | conversation_id 为 24 位小写十六进制字符串，原样保存 |
| 回复业务号 | client_message_id 为 1–100 位字母、数字、下划线或连字符；同一条回复重试不换号 |
| 消息与事件 ID | message_id、event_id 为字符串 UUID；消息回调 message_id 与回复任务 message_id 属于不同对象，不用二者直接关联 |
| 线索 ID | 事件中的 lead_id 为 STRING / NULL；不转换成数字，不要求所有会话都有线索 ID |
| 时间戳 | 公共 timestamp 为毫秒整数；observed_at、checked_at 等观察时间为 Unix 秒，可含小数 |
| 请求限制 | CPS 请求为扁平 JSON，最多 4096 字节；不接受数组、嵌套对象、浮点数、重复字段或危险属性名；整数绝对值小于 2^53 |
| 响应格式 | 聊天成功响应直接返回业务对象；失败为 HTTP 错误状态及 error 字段，不套用加客户的 success/code/result 包装 |

平台地址与 CPS 回调地址分别提供。平台不提供客户密码或管理员令牌；app_id、请求签名密钥及回调验签密钥通过双方约定渠道单独交换。

## 3. 签名规则

### 3.1 CPS 调用平台的公共字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| app_id | STRING | 是 | 双方约定的接入应用标识 |
| timestamp | INT64 | 是 | 当前请求时间，单位毫秒；与服务端相差不超过 5 分钟 |
| nonce | STRING | 是 | 每次请求新生成，8–100 位字母、数字、下划线或连字符；不能复用 |
| sign | STRING | 是 | 以下 SHA256 算法结果，64 位小写十六进制 |

secret 只用于计算签名，不放入请求 Body。

### 3.2 计算步骤

1. 取 Body 顶层全部字段，排除 sign、值为 JSON null 或空字符串的字段。
2. 将剩余字段按字段名的字典序升序排列。
3. 按 key=value 拼接，以 & 连接，末尾追加 &secret=密钥。
4. 对完整字符串按 UTF-8 计算 SHA256，输出小写十六进制。

字符串使用原始值，不做 URL 编码、不加 JSON 引号、不裁剪首尾空格；整数为十进制，布尔为小写 true/false。0 和 false 参与签名。中文直接按 UTF-8 编码。额外字段也参与签名，但业务接口只接受本文定义的字段集合。

每次 HTTP 重试必须使用当前 timestamp、新 nonce 和新 sign，原业务号、会话和正文不变。通过签名校验后，即使业务参数不合法，该 nonce 也已使用。

```text
参数 = Body 去掉 sign、null 和空字符串字段
待签名串 = 按字段名升序，用 & 连接各项 key=value，再追加 &secret=密钥
sign = SHA256_HEX_LOWER(UTF8(待签名串))
```

### 3.3 可复现签名样例

以下是公开演示数据，不是实际接入凭据：app_id=cps-test，secret=fixture-secret-32bytes。

请求中除 sign 外的字段：

```json
{
  "app_id": "cps-test",
  "timestamp": 1794196800000,
  "nonce": "nonce_vector",
  "conversation_id": "0123456789abcdef01234567",
  "client_message_id": "cps-chat-001",
  "text": "你好 & 收到"
}
```

待签名字符串为一整行，无首尾空格：

```text
app_id=cps-test&client_message_id=cps-chat-001&conversation_id=0123456789abcdef01234567&nonce=nonce_vector&text=你好 & 收到&timestamp=1794196800000&secret=fixture-secret-32bytes
```

对应 sign：

```text
3e40ace6efcbf48ff678cc03fee5aaccda2d30afaf15dca28f352bbd920506ff
```

本节及后面三个平台请求样例均使用该公开密钥，固定 timestamp 只用于离线核对。实际请求必须替换应用、密钥、当前毫秒时间和新 nonce，再计算签名。

### 3.4 平台上报 CPS 的验签

消息上报使用独立回调密钥，对原始 HTTP Body 字节计算 HMAC-SHA256，放入 X-Chat-Signature；X-Event-ID 必须与 Body 中的 event_id 相同。

它与前述 Body SHA256 是两种算法。CPS 必须保留原始请求字节先验签，不能解析后重新序列化再验签。回调不携带 app_id/timestamp/nonce/sign 四个字段，不套用加客户回传的 Body 签名。

## 4. 接口一：聊天消息上报（云手机平台 → CPS）

### 4.1 接口地址

```text
POST {CPS提供的完整接收地址}
建议路径：/api/v1/chat/events
Content-Type: application/json
X-Event-ID: 正文中的event_id
X-Chat-Signature: 对原始正文计算的HMAC-SHA256小写值
```

CPS 在联调前提供完整地址。该路由由 CPS 接收，不是平台提供的调用接口。

### 4.2 请求字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| event_id | STRING | 是 | 事件 UUID，CPS 按此幂等入库 |
| event_type | STRING | 是 | message.received、message.outbound_observed 或 message.system_observed |
| message_id | STRING | 是 | 消息 UUID；不同消息即使正文相同也有不同 ID |
| conversation_id | STRING | 是 | 会话 ID，后续查询和回复使用原值 |
| device_number | STRING | 是 | 来源手机编号，展示和排查用；回复时不再提交 |
| wecom_phone | STRING | 是 | 来源企微登录手机号，用于关联执行账号 |
| user_name | STRING | 是 | 读取到的会话名称或备注，不保证为数字 ID |
| lead_id | STRING / NULL | 是 | 可识别数字线索备注时提供字符串，否则 null |
| direction | STRING | 是 | inbound 入站、outbound 本方已发、system 系统事件 |
| msg_type | STRING | 是 | text、voice、mini_program、attachment、system_card |
| content | STRING | 是 | 文本正文；非文本可为空，不代表完整媒体内容 |
| history_mode | STRING | 是 | backfill 首轮历史；live 已建档后的新增记录 |
| occurrence | INTEGER | 是 | 同会话从 1 递增的发生序号，排序和断点续取用 |
| observed_at | NUMBER | 是 | 平台观察时间，Unix 秒，可含小数，不是微信原始发送时间 |
| media_status | STRING | 条件必填 | 非文本为 not_collected，表示未获取原始媒体 |
| display_texts | ARRAY | 条件必填 | 小程序、附件及系统卡片的可见摘要文本列表 |
| attachment_kind | STRING | 条件必填 | attachment 时为 card 或 visual |
| duration_seconds | INTEGER | 条件必填 | voice 时为语音秒数 |
| transcript | STRING / NULL | 条件必填 | voice 时的可读转写，没有时为 null |

### 4.3 请求示例

```json
{
  "event_id": "00000000-0000-4000-8000-000000000001",
  "event_type": "message.received",
  "message_id": "00000000-0000-4000-8000-000000000002",
  "conversation_id": "0123456789abcdef01234567",
  "device_number": "203",
  "wecom_phone": "13900139000",
  "user_name": "测试客户",
  "lead_id": "123456",
  "direction": "inbound",
  "msg_type": "text",
  "content": "你好",
  "history_mode": "live",
  "occurrence": 18,
  "observed_at": 1794196800.125
}
```

示例手机号为演示数据。实际事件可表示客户、内部单聊或群聊；经确认的应用入口不作为聊天会话上报。当前不包含图片、文件、语音的原始媒体下载内容。

### 4.4 CPS 响应

CPS 验签后，按 event_id 去重并持久化，再返回 HTTP 200：

```json
{
  "accepted": true,
  "event_id": "00000000-0000-4000-8000-000000000001"
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| accepted | BOOLEAN | 是 | 必须为 true，表示事件已保存 |
| event_id | STRING | 是 | 与收到的原事件 ID 完全相同 |

平台请求超时为 2 秒，CPS 应在持久化后尽快 ACK，其他业务异步处理。仅返回 OK、空正文或 success=true 均不算确认。重复事件且内容相同，应返回相同成功 ACK，不重复触发业务。

### 4.5 处理语义

- 同一会话按 occurrence 排序，不能按到达时间排序或按正文去重。
- 首次同步只覆盖手机近期会话中实际保留的可读历史，不代表无限历史导出。
- backfill、outbound 和 system 主要用于展示；不应默认触发自动回复。
- 平台只确认本机读取结果，不能将观察时间当成原消息时间；旧应用历史已回传的不会撤回。
- 上报失败只重试同一事件，不重新采集消息，也不重新执行回复。

## 5. 接口二：回复下发（CPS → 云手机平台）

### 5.1 接口地址

```text
POST {平台地址}/api/v1/chat/messages/send
Content-Type: application/json; charset=utf-8
```

### 5.2 请求字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| conversation_id | STRING | 是 | 原会话 ID，必须已建档并开放发送 |
| client_message_id | STRING | 是 | CPS 回复业务号，1–100 位允许字符，重试使用原值 |
| text | STRING | 是 | 1–100 个 Unicode 码点的单行文字；不允许首尾空格、换行、控制及格式字符 |
| app_id | STRING | 是 | 见第 3 章 |
| timestamp | INT64 | 是 | 见第 3 章 |
| nonce | STRING | 是 | 见第 3 章 |
| sign | STRING | 是 | 见第 3 章 |

### 5.3 请求示例

```json
{
  "app_id": "cps-test",
  "timestamp": 1794196800000,
  "nonce": "demo_chat_send_001",
  "sign": "950d64341adbdd213303434094905a81ce446c74bb5dcd8428009eddc2db38da",
  "conversation_id": "0123456789abcdef01234567",
  "client_message_id": "cps-chat-000001",
  "text": "你好，已收到。"
}
```

### 5.4 平台响应

首次受理或同业务重试均返回 HTTP 202。重试返回原任务当时状态，不保证仍为 queued。

```json
{
  "message_id": "00000000-0000-4000-8000-000000000003",
  "client_message_id": "cps-chat-000001",
  "conversation_id": "0123456789abcdef01234567",
  "status": "queued",
  "error": null
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| message_id | STRING | 平台发送任务 UUID，与消息上报里的消息 UUID 不同 |
| client_message_id | STRING | CPS 原业务号，查询结果使用它 |
| conversation_id | STRING | 原会话 ID |
| status | STRING | 任务状态，见第 6.5 节 |
| error | STRING / NULL | 任务错误；正常为 null |

该响应只表示已受理或找回原任务。平台按 app_id + client_message_id 防重：同号同会话同正文不重复发送，同号改会话或正文返回 HTTP 409。

### 5.5 执行要求

1. 平台按原会话绑定定位手机和企微账号，CPS 不传手机编号、分身或执行次数。
2. 同机收发任务互斥，手机之间独立调度，不抢占正在执行的任务。
3. 同一会话有未解决发送时，后续新业务号会被拒绝，不能通过换号绕过。
4. 自受理起约 120 秒仍未声明发送，会在后续调度或声明检查时以 chat_reply_expired 停止；不承诺精确 120 秒完成。
5. 声明发送后最多点击一次；结果不能确认则保留 unknown，不能自动重复点击。
6. 本机确认发出不等于对端已收到或已读；对端收件需另行核对。

## 6. 接口三：回复结果查询（CPS → 云手机平台）

### 6.1 接口地址

```text
POST {平台地址}/api/v1/chat/messages/query
Content-Type: application/json; charset=utf-8
```

### 6.2 请求字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| client_message_id | STRING | 是 | 下发回复时的原业务号，不是平台 message_id |
| app_id | STRING | 是 | 见第 3 章 |
| timestamp | INT64 | 是 | 见第 3 章 |
| nonce | STRING | 是 | 见第 3 章 |
| sign | STRING | 是 | 见第 3 章 |

### 6.3 请求示例

```json
{
  "app_id": "cps-test",
  "timestamp": 1794196800000,
  "nonce": "demo_chat_query_001",
  "sign": "7712bf28e102868cc2322a514f0e1fa48b67d371a9ff8da34ec4300857aadcc5",
  "client_message_id": "cps-chat-000001"
}
```

### 6.4 平台响应

HTTP 200，字段与回复下发响应一致。此 HTTP 成功只表示原任务读取成功：

```json
{
  "message_id": "00000000-0000-4000-8000-000000000003",
  "client_message_id": "cps-chat-000001",
  "conversation_id": "0123456789abcdef01234567",
  "status": "client_confirmed",
  "error": null
}
```

### 6.5 状态值与处理语义

| status | 平台状态 | CPS 处理 |
| --- | --- | --- |
| queued | 等待手机执行 | 建议每 2–5 秒查询原业务号 |
| preparing | 正在定位会话和准备输入 | 继续查询原业务号 |
| send_claimed | 已保存一次发送声明，正在执行或核对 | 不重发，继续查询 |
| client_confirmed | 已取得企微本机发出证据 | 本机发送确认，对端收件另行核对 |
| failed_before_send | 发送前停止 | 保留原任务，核对 error 并处理原因后再安排业务 |
| unknown | 声明发送后结果不能确认 | 禁止自动重发，该会话后续发送暂停，需维护核对 |

当前没有发送终态专用回调。消息上报中的 outbound 是出站观察，不能替代本接口的任务确认。没有对外取消或解除 unknown 的接口。

## 7. 接口四：聊天记录查询及回查（CPS → 云手机平台）

### 7.1 接口地址

```text
POST {平台地址}/api/v1/chat/conversations/sync
Content-Type: application/json; charset=utf-8
```

### 7.2 请求字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| conversation_id | STRING | 是 | 已建档且未被排除的原会话 ID |
| mode | STRING | 否 | 默认 cache，读取已有记录；background 提交后台回查；不支持 sync |
| after_occurrence | INTEGER | 否 | 返回大于此序号的记录；0 从头读取；省略取最新一页 |
| limit | INTEGER | 否 | 每页 1–100，默认 20；不能传字符串 |
| app_id | STRING | 是 | 见第 3 章 |
| timestamp | INT64 | 是 | 见第 3 章 |
| nonce | STRING | 是 | 见第 3 章 |
| sign | STRING | 是 | 见第 3 章 |

### 7.3 请求示例

```json
{
  "app_id": "cps-test",
  "timestamp": 1794196800000,
  "nonce": "demo_chat_sync_001",
  "sign": "66207d8ed7f5d85a97e18896f3198a8be6229adc6d44f5a2e15415c0c5583e47",
  "conversation_id": "0123456789abcdef01234567",
  "mode": "cache",
  "after_occurrence": 17,
  "limit": 20
}
```

需要核对手机时，把 mode 改为 background，使用新时间、新 nonce 重新签名，其余业务参数按实际需要保留。

### 7.4 读取已有记录响应

mode=cache 返回 HTTP 200。以下表示游标 17 之后当前没有新入库记录，不代表手机没有尚未采到的消息：

```json
{
  "conversation_id": "0123456789abcdef01234567",
  "status": "cached",
  "checked_at": 1794196800.125,
  "messages": [],
  "latest_occurrence": 17,
  "next_after_occurrence": 17,
  "has_more": false,
  "timing_ms": {
    "server_ms": 1.2
  }
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| conversation_id | STRING | 原会话 ID |
| status | STRING | 固定 cached，表示返回已有记录，不是手机回查完成状态 |
| checked_at | NUMBER / NULL | 最近成功核对的 Unix 秒；当前会话存在读取错误时为 null |
| messages | ARRAY | 消息事件列表，每项字段见第 4.2 节，按 occurrence 升序 |
| latest_occurrence | INTEGER | 当前最大已入库序号 |
| next_after_occurrence | INTEGER | 本页末尾序号，下一页原样作为 after_occurrence |
| has_more | BOOLEAN | true 时继续分页，false 表示当前缓存已追平 |
| timing_ms.server_ms | NUMBER | 当前 HTTP 处理毫秒，不是手机执行时间 |

CPS 按最大连续已保存 occurrence 推进游标。重复读取返回原消息 ID，不会生成重复消息或回调。

### 7.5 后台回查响应

mode=background 返回 HTTP 202，先返回已有记录，并增加 refresh：

```json
{
  "conversation_id": "0123456789abcdef01234567",
  "status": "cached",
  "checked_at": 1794196800.125,
  "messages": [],
  "latest_occurrence": 17,
  "next_after_occurrence": 17,
  "has_more": false,
  "refresh": {
    "id": "00000000-0000-4000-8000-000000000004",
    "status": "pending",
    "requested_at": 1794196810.125,
    "finished_at": null,
    "new_messages": null,
    "error": null
  },
  "timing_ms": {
    "server_ms": 1.8
  }
}
```

| refresh 字段 | 类型 | 说明 |
| --- | --- | --- |
| id | STRING | 回查任务 UUID，同会话 pending 期间重复请求合并 |
| status | STRING | pending、synced、failed |
| requested_at | NUMBER | 请求受理时间，Unix 秒 |
| finished_at | NUMBER / NULL | synced 或 failed 后记录完成时间 |
| new_messages | INTEGER / NULL | synced 时的新增数量，0 也可表示核对成功 |
| error | STRING / NULL | 回查错误，例如 chat_device_busy 或 chat_page_overlap_missing |

CPS 以新增事件及后续缓存、checked_at 更新接续。当前没有独立公开的回查任务状态查询接口；cache 不返回 refresh。GET /api/v1/chat/conversations/sync/{conversation_id} 仅为本地 Bearer 维护入口，不属于本文对外接口。

不要用重复 background 当只读轮询：pending 时合并，原任务完成后再请求会新建一次回查。零新增不触发专用完成回调；没有新的回调也不能据此判定该回查失败或手机无消息。

## 8. 错误码与异常处理

### 8.1 HTTP 请求错误

错误响应格式如下，不能只判断 HTTP 请求是否返回了 JSON：

```json
{"error":"chat_cps_signature_invalid"}
```

| HTTP | error | 处理建议 |
| --- | --- | --- |
| 400 | chat_cps_invalid_body | 检查 JSON、字段类型、大小、重复键及整数精度 |
| 400 | chat_cps_nonce_invalid | 使用 8–100 位允许字符的新 nonce |
| 400 | chat_reply_request_invalid / chat_reply_request_id_invalid | 检查精确业务字段及业务号格式 |
| 400 | chat_reply_text_invalid | 检查单行文本、码点数、首尾空格及控制字符 |
| 400 | chat_query_invalid | 检查会话 ID、mode、游标及 limit |
| 401 | chat_cps_signature_invalid | 核对 app_id、密钥、排序和空值规则，勿混用回调 HMAC |
| 401 | chat_cps_timestamp_expired | 校准时间，更新毫秒时间戳后重签 |
| 403 | chat_reply_test_conversation_only | 该会话未开放回复，联系平台核对范围 |
| 404 | chat_reply_not_found | 核对应用、环境和原业务号，再按原业务对账 |
| 404 | chat_conversation_not_found | 会话未建档、不属于绑定手机或已被排除 |
| 404 | chat_query_route_not_found | 检查路径、方法和服务实例模式 |
| 409 | chat_cps_nonce_replayed | 更新 nonce、timestamp 后重新签名，业务号不变 |
| 409 | chat_reply_id_conflict | 同业务号参数冲突，不能覆盖原任务 |
| 409 | chat_reply_previous_unresolved | 先核对该会话未解决的原任务 |
| 409 | chat_reply_binding_changed | 账号或会话绑定改变，停止新增回复并核对 |
| 409 | chat_history_not_ready | 首轮尚未就绪，等待平台核对 |
| 409 | chat_cursor_ahead | 游标超过当前账本，核对环境和会话 |
| 409 | chat_device_busy / local_developer_task_busy / chat_reader_already_running | 读取类请求设备忙，先使用缓存 |
| 415 | chat_query_content_type_invalid | 使用 application/json |
| 503 | chat_cps_unavailable | 服务异常，保留原业务号，先查询对账 |
| 503 | chat_sync_failed 或读取器扩展码 | 读取异常待排查，不能当成没有消息 |

### 8.2 任务执行错误

任务为 failed_before_send 或 unknown 时，结果查询本身仍可返回 HTTP 200；以任务 status 和 error 判断：

| error 示例 | 说明 |
| --- | --- |
| chat_reply_expired | 声明发送前超过受理时限 |
| chat_reply_existing_draft | 手机已有草稿，停止以避免覆盖人工内容 |
| chat_reply_binding_changed | 原账号或会话身份变化 |
| chat_reply_interrupted | 服务中断后恢复的任务，按实际状态核对 |
| chat_reply_send_unconfirmed | 没有取得发出证据，不自动重发 |
| chat_badge_context_changed / chat_wrong_foreground | 当前窗口或前台与预期不一致，流程未完成 |
| chat_page_overlap_missing / chat_anchor_missing | 历史记录衔接失败，旧记录保留 |
| chat_history_budget_exceeded | 本轮手机回查达到时间或页数上限，未确认同步完成；保留已有记录，不能当成空会话 |
| chat_wecom_build_unsupported / chat_wecom_build_changed | 当前企微构建未适配或执行中变化，停止操作并由平台排查 |
| chat_rich_expander_unconfirmed / chat_rich_expander_changed | 长图文展开控件未确认或位置变化，停止读取，不能跳过后假报完成 |
| chat_non_conversation_entry | 确认为应用入口，不作为聊天处理 |

执行器可能返回其他扩展码。错误说明不作为唯一成功依据，不把“没有回调积压”当成手机同步完成。

## 9. 幂等与重试

### 9.1 回复下发与查询

- CPS 先持久保存 client_message_id、conversation_id、text，再提交。
- 网络超时、响应丢失或等待两分钟未完成时，查询原业务号；必要时以同号同参数重新签名提交。
- 同一业务每次 HTTP 尝试更新 timestamp、nonce、sign，不生成新业务号。换号可能被视为另一条消息。
- 查询 404 不能直接证明手机从未执行，先核对应用、环境及业务号。
- unknown 不自动重发，不绕过未解决任务继续发送；failed_before_send 核对原因后再安排新的业务。
- 建议 HTTP 请求超时为 10–20 秒，轮询间隔 2–5 秒；它们不是手机执行完成承诺。

### 9.2 消息上报

- CPS 以 event_id 幂等，入库后返回 HTTP 200、accepted=true 及原 event_id。
- 超时、网络失败或 ACK 不符，平台只重投原事件和原正文；CPS 不重复触发回复。
- 当前平台退避约为 2/4/8 秒递增，最大 256 秒，持续重投直到正确 ACK 或服务停止；不承诺固定送达时限。
- 回调可能乱序或重复，CPS 按会话及 occurrence 排序，并从最大连续序号续取缺项。

### 9.3 指定会话回查

- 先返回已有记录，background 在后台使用手机；不为所有会话定时重复全量读取。
- 同会话 pending 的回查合并；原任务完成后显式再请求才会新建回查。
- 手机持续忙时当前最多尝试 5 次，随后可 failed；释放后不会自动复活旧失败任务。
- 手机任务串行且可能排队，不保证两分钟内完成；不得将回查超时当成重新发送消息的依据。

## 10. 联调前交换信息

| 项目 | 提供方 | 内容 |
| --- | --- | --- |
| 聊天服务地址 | 云手机平台 | CPS 实际可访问的完整基础 URL，确认 HTTP/HTTPS 和网络范围 |
| 消息上报地址 | CPS | 完整接收 URL，建议路径 /api/v1/chat/events |
| 应用标识 app_id | 双方 | 平台配置并向 CPS 提供，按约定填写 |
| 请求签名密钥 secret | 云手机平台 | 用于 CPS 调用平台的 Body SHA256，单独交换 |
| 回调验签密钥 | 双方 | 与请求密钥分开，用于 X-Chat-Signature HMAC |
| 开放企微与会话 | 双方 | 明确执行账号、可读取会话及可回复的测试会话 ID |
| 测试客户或联系人 | 双方 | 已获授权，确认可发送测试消息及核对收件 |
| 超时和重试安排 | 双方 | 确认客户端超时、查询间隔、ACK 时限及异常联系人 |
| 技术联系人 | 双方 | 签名、消息、手机账号及未知发送结果的联调联系人 |

当前签名适配器是单应用、单台预绑定手机的联调候选，读取该手机已建档且未排除的会话；一次只开放一个已核验回复会话。多手机、多会话发送不能仅凭本文推定已经开放，应由双方另行确认实际实现与验收范围。内部工作台地址和凭据不能直接当作 CPS 接入地址和凭据。

## 11. 能力确认与联调清单

| 序号 | 确认事项 | 确认结果 / 备注 |
| --- | --- | --- |
| 1 | 交换实际地址和密钥，确认 UTF-8 JSON、字段名与时间单位 | 待联调确认 |
| 2 | 按第 3.3 节核对 SHA256，验证中文、0、false、空值规则 | 待联调确认 |
| 3 | 回调使用原始 Body HMAC 验签，错误签名及 event_id 不符被拒绝 | 待联调确认 |
| 4 | 首次历史与后续新增区分，应用入口不作为普通聊天上报 | 待联调确认 |
| 5 | 两条相同文字保留不同消息 ID 和 occurrence，重复事件只入库一次 | 待联调确认 |
| 6 | CPS 落库后 ACK，ACK 丢失重投不会重复触发业务 | 待联调确认 |
| 7 | 回复先受理再执行，查询可区分本机确认、发送前失败和 unknown | 待联调确认 |
| 8 | 下发响应丢失、等待两分钟重试仍按原业务号防重 | 待联调确认 |
| 9 | 同号修改正文返回冲突，未解决任务不能通过换号绕过 | 待联调确认 |
| 10 | cache 按连续游标分页，background 先返回已有记录再接续新增 | 待联调确认 |
| 11 | 设备占用、读取失败和零新增不会被误报为成功发送 | 待联调确认 |
| 12 | 使用约定的真实测试会话核对本机发送及对端收到，确认开放范围 | 待联调确认 |

双方完成上述确认后，使用约定的联调地址、应用标识及密钥开展接口联调。

附件：[OpenAPI 3.1](./downloads/wecom-chat-openapi.json)、[Python 请求及回调验签辅助](./downloads/cps_chat_client.py)。辅助模块导入不请求服务，不自动发送或重发。本目录不提供公开入口。
