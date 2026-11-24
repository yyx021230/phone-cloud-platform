# rc.2 生产部分发布回执

2026-11-24，北京时间。用户在本轮允许短维护窗口。运行候选 `platform-integration-20261124-rc.2`，源码 `d1d4ab1f469391bed8232d16ca4757586ff53078`。**云端主平台、CPS 与三个 Windows 叶文件已生效，常驻 Windows Agent 未切换。**

| 组件 | 结果 |
|---|---|
| 主平台 | 17:31:43 启动新容器 `b422535cb5be`，镜像 `sha256:b90b51ffa3e9fbf41830df5add9411d4cf355574ecb61eb511b1f423d4773201`。8 个哈希通过，启动期出现 502，后续公网 `/readyz` 为 200，Docker healthy，重启计数 0。 |
| CPS 桥接 | 先确认原账本无在途派单，再于 17:34:01 启动新容器 `2f4ce2d0967d`，镜像 `sha256:4ce51262e6f4a189b63195f6a111186034d6f405519152a1fe52b717e30e7e5e`。3 个运行哈希通过，健康及主平台库存接口均为 200。退役名单数量 0，新「用户不存在」回传启用客户端数 0，未更改配置。 |
| Windows 叶文件 | 企微邀请、备注恢复、小红书采集器 3 个目标均通过原件、新件、同 ACL 原子置换和最后回读。执行的是系统文件操作，未改变 PowerShell 策略或执行被禁止的部署脚本。未启动任何真实测试任务。 |
| 常驻 Windows Agent | 4 个目标仍为原件。现有任务 Running，PID 10848，08:02:11 UTC 出生早于本次维护，单实例。Windows 仍为 `Restricted`，未更改入口或任务定义。 |

现场连续性：

- 媒体发布前后实际宿主 D-075 检查通过：PID 2503525，自定义二进制 `d3a9eab65555680f1a7efe6d1746f315e25c69059d49aff40a0a45d292feec35`，8 Mbps / 最多 2 包。共享 ADB PID 10716，SYSTEM、固定路径及唯一 5037 监听保持。未重启媒体、ADB、Windows、USB 或 Hub。
- PostgreSQL、Redis 和小红书批次服务在切换前后容器身份及启动时间不变；没有数据库迁移、删除、回放或修改正式任务。新流程对后续自然任务生效；真机邀请、CPS 正式回传及采集结果需自然生产样本观察，探针不是该验收。
- Windows 前两次替换握手没有返回成功，之后读回全部原件且回退锚点为 0，再使用普通系统文件操作逐一成功替换。失败握手未造成部分变更。

回退材料：云端暂存 `/opt/phone-cloud-staging/platform-integration-20261124-rc2.56krioap` 保留 `main-applied.json`、`cps-applied.json`、启动定义、原镜像及原 ACTIVE 快照，旧 CPS 容器保留为 `phone-cloud-cps-wecom-before-rc2-56krioap`。Windows 受限暂存 `D:\\PhoneCloud\\staging\\platform-integration-20261124-rc2-56krioap-leaves` 保存归档和 3 份实际原件。未回退、未改整个平台 ACTIVE 记录。不能回读旧账本或重发原线索来验收。

剩余：沿用原 SYSTEM 调度入口和已批准的部署方式切换常驻 Agent 4 个文件。旧设置账本不再拦新任务的 Agent 部分仍未上线；需要新 Agent 能力的企微运行时绑定不宣布验收。切换时重验在途、SYSTEM ADB 和 D-075，保留当前已上线的云端及叶文件。
