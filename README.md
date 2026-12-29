# vLLM-Ascend 适配任务追踪

本仓库承接上游特性雷达中人工选定的 PR。团队在 [Project #1 · vLLM-Ascend 适配追踪](https://github.com/orgs/ascend-feature-tracking/projects/1) 排期、分工、验证和闭环。每个上游 PR 对应一个 Issue，可以关联多个 Ascend 适配 PR。

| 我要做什么 | 入口 |
| --- | --- |
| 批量提交雷达候选 | [Git 批量接口](docs/data-interface.md#3-git-批量投递) · [批量工作流](.github/workflows/receive-batch.yml) |
| 提交一条雷达候选 | [请求格式和调用步骤](docs/data-interface.md) · [接收工作流](https://github.com/ascend-feature-tracking/adaptation-tracker/actions/workflows/receive-pr.yml) |
| 手工补录、管理进度或处理阻塞 | [新建适配 Issue](https://github.com/ascend-feature-tracking/adaptation-tracker/issues/new?template=adaptation.yml) · [协作规范](docs/workflow.md) |
| 核实正式权限，不创建任务 | 在接收工作流选择 main，粘贴[请求示例](examples/tracking-request.json)，同时勾选 `simulate` 和 `verify_access` |
| 排查标识重复或项目失联 | [执行巡检](https://github.com/ascend-feature-tracking/adaptation-tracker/actions/workflows/check-consistency.yml) |
| 确认或撤销闭环 | [闭环操作](docs/workflow.md#闭环操作) · [闭环工作流](https://github.com/ascend-feature-tracking/adaptation-tracker/actions/workflows/export-closed.yml) · [当前快照](data/closed-results.json) |
| 预检、发布或撤回技术记录 | [发布规则](docs/workflow.md#发布实际适配记录) · [记录工作流](.github/workflows/export-records.yml) · [记录快照](data/adaptation-records.json) |

**示例仅用于演练。** 省略两个开关即为正式请求。演练回执有 `simulation-` 前缀，个人仓库必须忽略。

## 协作边界

- [个人雷达](https://github.com/yinxiaoyun-tech/get-feature2) 采集上游、评分并选择候选。组织侧只接收一次性快照，重试保留人工编辑。
- 开发优先级、人员、排期、内部阻塞和讨论默认仅留在组织内；Project #1 可临时设为公开，但公开期间这些项目字段和条目也可能对组织外可见，应确认内容可公开并尽快恢复私有。经授权发布的技术记录可在个人雷达公开展示。
- 对接只使用请求、回执、闭环快照与技术记录快照。个人仓库主动读取结果，组织侧无需个人仓库写权限。白名单成员在对应 Issue 单独评论 `/闭环` 或 `/撤销闭环`，以 main 快照为准。快照 `items` 中的 `status` 为「已闭环」或默认值「适配中」；个人雷达按「已闭环」「适配中」「未闭环」三种闭环状态展示，`revoked_keys` 及未列出的 PR 为「未闭环」。看板的「闭环状态」仅显示结果。原 Status 独立记录开发进度。

## 自动化与权限

| 工作流 | 触发条件（北京时间） | 权限与副作用 |
| --- | --- | --- |
| `receive-batch.yml` | 手动或 API | 从指定 inbox 提交读取请求，每批一次初始化，逐条立项并上传统一回执 |
| `receive-pr.yml` | 手动或 API | 正式模式申请 Issues、组织 Projects 读写。创建或复用任务，上传回执 |
| `check-consistency.yml` | 每天 22:37 或手动 | 只读，发现异常时失败并指出组织内 Issue 编号 |
| `export-closed.yml` | 每周一 23:17 或手动 | 定时或手动运行时扫描新闭环评论并更新快照，再读取 Issue 同步项目闭环字段 |
| `export-records.yml` | 每周一 23:27 或授权成员手动 | 默认预检。定时或 `refresh` 刷新已发布记录和 Status；首次发布、撤回由授权成员手动执行 |
| `test.yml` | push（排除 inbox）、PR 或手动 | 离线测试，不需要 App 私钥 |

业务工作流只在 main 执行，共用同一个并发队列。定时任务可能延迟，以 Actions 实际运行结果为准。

组织私有 App 安装范围选择本仓库。授权仓库 Issues 读写、Metadata 只读、组织 Projects 读写。Projects 授权覆盖组织，代码通过 [配置](config/repositories.json) 选择目标项目。仓库 Actions Secrets 保存 `TRACKER_APP_CLIENT_ID` 和 `TRACKER_APP_PRIVATE_KEY`（完整 PEM）。批量上传端另需 Contents 读写，触发端使用 Actions 读写。无需 Webhook。限制能修改工作流和 main 的人员，密钥轮换后先做授权演练，再撤销旧密钥。

## 本地开发与验收

使用 Python 3.12 或更新版本，在仓库根目录运行下列 PowerShell 命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt PyYAML==6.0.3
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
$env:PAYLOAD = Get-Content -Raw -Encoding utf8 examples/tracking-request.json
.\.venv\Scripts\python.exe -m tests.simulate
.\.venv\Scripts\python.exe -m scripts.check_requests examples/tracking-request.json examples/batch-request.json
```

最后一步是离线接口自检，只读取仓库内的示例请求，不联网。兼容性检查时，把对接方导出的请求文件路径传给同一命令，本仓库不读取对接方仓库的文件。演练生成的根目录回执由 Git 忽略。提交前同步 main，避免与自动导出提交冲突。修改接口时同步更新 Schema、示例、测试和对接文档。
