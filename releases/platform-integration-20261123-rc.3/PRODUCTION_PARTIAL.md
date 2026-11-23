# rc.3 生产部分发布回执

2026-11-23，北京时间。运行候选 `platform-integration-20261123-rc.3`，提交 `48baa4c82a0754d94ebd48307931effcf1a94c09`。发布准备提交 `e24adb6009f53e1b9ddeef0f18e6505b35904e35`。用户批准立即切换，不自动回退。状态：**三项云端服务已切换，Windows Agent 未切换**。

| 组件 | 实际开始时间（北京时间） | 运行证据 |
|---|---|---|
| 主平台 | 18:27:40 | `sha256:17b5cd27cb37c0ac5d708baa42d78ce8b52554bf440b43db51335ec755a763a6`；11 个运行文件哈希通过。启动期 Docker 探针曾失败，后续转为 `healthy`，重启计数 0；`/readyz`、`/healthz`、首页和 CPS 文档均为 200。 |
| 小红书批次 | 18:29:23 | 保留原镜像 `sha256:be21335b016bf17e24cd0e0580f9e536944401c89f64506536d980edd7c75608`，新引擎经只读 bind 加载，哈希通过；`/healthz` 200，Docker `healthy`，重启计数 0。 |
| CPS 企微桥接 | 18:33:03 | `sha256:0a4c51d92f51fcae18405d308e5abb983d850d6a791f819ba3774211c8ef815a`，3 个模块以原非特权运行用户核对；`/healthz` 200，重启计数 0。旧名单 11 个目标的备注协议可用，动态绑定 0。 |
| Windows Agent | 未切换 | 原 SYSTEM 任务、Agent PID 2800 仍运行；调用候选脚本时被 `Restricted`  策略拒绝，切换未开始、无应用回执。共享 ADB PID 11752 按原路径和 SYSTEM 身份监听 5037。 |

媒体发布前后 `verify.mjs --live` 均通过：PID 2503525，定制二进制 SHA-256 `d3a9eab65555680f1a7efe6d1746f315e25c69059d49aff40a0a45d292feec35`，8 Mbps、最多 2 包一组。未重启媒体、共享 ADB、Windows 主机、USB、Hub 或 PnP，未改 ADB 授权、动态白名单或数据库结构。页面和业务探针不是真机验收，没有手动提交、重放真实任务或发送测试邀请、回调。发布前隔离测试的通过与原基线失败仍按[准备回执](PRODUCTION_PREPARATION.md)归属。

受限云端暂存目录 `platform-integration-20261123-rc3.I4PITo` 保留文件白名单、原件、启动回滚材料、`ACTIVE.before.json`、`cloud-applied.json`、`cps-applied.json`。旧 CPS 容器保留为 `phone-cloud-cps-wecom-before-rc3-i4pito`，未运行。Windows 暂存目录 `platform-integration-20261123-rc3-ecb2097239` 保留四项候选、原件、ACL 核验和脚本（SHA-256 `213b1f517201e05970c0a38ae9b7ae07c038537029ca72f998988455796a863a`）。没有执行回退，也没有把整版 ACTIVE 更新为完全部署。若以后考虑回退 CPS，须先保护已经接收的新备注线索，不能由旧版本重新计算备注或重发。
