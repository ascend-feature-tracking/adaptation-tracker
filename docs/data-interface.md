# 个人雷达与组织追踪仓库的接口约定

本页用于开发个人仓库侧的发送和拉取功能。组织仓库提供接收工作流、闭环和实际适配记录两份独立快照。个人侧只为人工选中的 PR 立项，不要把整个日报自动立项。

| 方向 | 文件与约束 | 传输方式 |
| --- | --- | --- |
| 个人 → 组织 | [批量请求](../examples/batch-request.json) · [外层 Schema](../schemas/batch-request.schema.json) | Git 推送 inbox，随后调用 receive-batch.yml |
| 组织 → 个人 | [批量回执](../examples/batch-receipt.json) · [外层 Schema](../schemas/batch-receipt.schema.json) | 单个正式批量 Artifact |
| 个人 → 组织 | [tracking-request.json](../examples/tracking-request.json) · [Schema](../schemas/tracking-request.schema.json) | 兼容旧版，每个 PR 一次 workflow_dispatch，将 JSON 序列化为 payload 字符串 |
| 组织 → 个人 | [tracking-receipt.json](../examples/tracking-receipt.json) · [Schema](../schemas/tracking-receipt.schema.json) | 在对应运行下下载 Artifact 压缩包 |
| 组织 → 个人 | [closed-results.json](../examples/closed-results.json) · [Schema](../schemas/closed-results.schema.json) | 定时从 main 读取 [data/closed-results.json](../data/closed-results.json) |
| 组织 → 个人 | [adaptation-records.json](../examples/adaptation-records.json) · [Schema](../schemas/adaptation-records.schema.json) | 从 main 读取 [data/adaptation-records.json](../data/adaptation-records.json) |

以上文件均为 UTF-8、JSON Schema Draft 2020-12、`schema_version: 1`。示例中的时间、PR 和 SHA 仅用于说明。未知版本、未知字段、重复 JSON 键和不符合规则的输入应拒绝处理。

## 1. 权限和运行位置

在个人侧受信任的后台或工作流里调用 API。为调用方单独申请只作用于组织仓库 `ascend-feature-tracking/adaptation-tracker` 的凭证。触发需要 **Actions 读写**，查询运行和下载回执需要 **Actions 读**，拉取闭环文件需要 **Contents 读**。只拉取结果时可单独分配 Contents 只读凭证。调用方无需 Issues 或组织 Projects 权限。

个人仓库自带的 GITHUB_TOKEN 通常只覆盖本仓库。不要向个人仓库复制组织 App 私钥或本机管理员凭证。GitHub 的仓库级权限无法把 Actions 写权限限定到单一工作流，Contents 读权限也不限单个文件。限制密钥使用者和可调用的工作流，切勿将凭证放在 GitHub Pages、浏览器脚本、公共日志或不受信任的 PR 运行中。个人侧只使用上表的请求、回执和两份快照，不抓取组织的 Issue、Project、工作流日志或其他文件。

接口根地址为 `https://api.github.com/repos/ascend-feature-tracking/adaptation-tracker`。所有请求通过 HTTPS 在运行时注入认证头，设置 `X-GitHub-Api-Version: 2026-03-10` 和有效的 User-Agent。除读取原始文件外，使用 `Accept: application/vnd.github+json`。不记录认证头、签名下载地址或原始响应中的私有链接。

[repositories.json](../config/repositories.json) 的 sender 当前为 `yinxiaoyun-tech/get-feature2`，用于记录对接方。workflow_dispatch 无法凭 payload 证明来源仓库身份，实际调用资格由 GitHub 授权控制。迁移雷达时更新 sender、调用方的密钥授权和触发配置。上游业务键无需改变。

## 2. 从真实日报投影请求

读取对接方自己仓库中同一天的 `reports/YYYY-MM-DD/analysis.json` 和 `capture.json`。只取白名单字段。按 `(repo, number)` 联合查找，禁止按数组位置或单独的 PR 编号匹配。找不到匹配项、重复匹配或来源冲突时请停止并提示复核。

| 请求字段 | 取值规则 |
| --- | --- |
| `request_id` | 为一次业务提交生成规范的 UUID，保存到个人侧待处理记录。网络重试复用，用户重新提交可换新 UUID |
| `tracking_key` | 规范仓库全名、井号、正整数编号，如 `sgl-project/sglang#123`。不含空格、前导零或分支名 |
| `source` | 从 capture 的 `repositories[].prs[]` 取 repo、number、title、url 和可选 merge_sha。标题非空且最多 240 字符，URL 必须精确等于 `https://github.com/{repo}/pull/{number}` |
| `analysis.report_date` | 日报目录名，使用 YYYY-MM-DD |
| `analysis` 其余字段 | 从 analysis 的 `prs[]` 投影 category、reason、feature_types、applicable_models、applicable_platforms、adaptation_record。后四个为字符串数组 |
| `analysis.adaptation` | 只取 grade、reason |
| `analysis.performance` | 只取 grade、summary，不传完整 metrics 或 compact |
| `analysis.adaptation_priority` | 只取 state、score、max_score、reason。保留 pending、excluded 等原始状态。score 可缺失、为 null 或 0 至 10 的数字。仅当 performance.grade 为「无直接收益」或「负收益」时下限为 -7，0 是有效分数。若提供 max_score 则使用 10 |
| `baseline` | 从 analysis 根级 baseline 取 ascend_main_sha、paired_vllm_sha，使用完整 40 位小写 SHA |

必填顶层字段为 schema_version、request_id、tracking_key、source。analysis、baseline 和各可选评估字段缺失时可直接省略。完整接口以 Schema 为准。不要复制 owner、blockers、status_history、原始上游正文、diff 或其他内部字段。可用 [离线校验脚本](../scripts/check_requests.py) 检查请求文件是否符合本仓库的校验逻辑；该脚本不联网，也不读取对接方仓库的文件。

## 3. Git 批量投递

1. 部署 main 上的 receive-batch.yml、脚本和 Schema。向上传者独立授予本仓库 Contents 读写，并用规则集保护 main、工作流和 inbox 历史。Contents 写权限本身不限定目录。仅向可信人员开放，确认组织允许将请求持久保存在 Git 历史中。
2. 在独立 inbox 分支只追加 requests/<小写 UUID>.json，首次可用无父提交创建分支。每个文件包含 schema_version、batch_id、items。外层版本为 1，每条按现有 tracking-request 校验。单批 1 至 500 条、最多 32 MiB，标识不得重复。禁止强推。test.yml 排除 inbox。
3. 推送成功后，向 POST /actions/workflows/receive-batch.yml/dispatches 提交如下结构。演练设置 simulate 为 true，正式请求省略该字段。运行标题使用 tracking、批次 UUID、SHA 以空格连接，便于触发响应丢失后按工作流、main 和完整标题核对。没有查到运行时不自动重发。

```json
{"ref":"main","inputs":{"batch_id":"613cb6a3-fc06-46b8-a73e-2cc4bb7f0d83","commit_sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","expected_count":"1","simulate":true}}
```

4. main 工作流使用只读凭证检查提交属于 inbox 历史，只读取该 SHA 下的普通 JSON 文件。不会检出或执行数据分支中的代码。批次标识、数量或唯一性错误会阻止写入。通过后共用一次 Issue 索引和 Project 配置，按条校验并串行立项。限流或接近时限时将剩余项标为失败，供显式重试。
5. 在原运行下载 batch-receipt-{run_id}-{run_attempt}，ZIP 内只能有 batch-receipt.json。拒绝 simulation- 前缀。外层含 schema_version、batch_id、commit_sha、items，每条按 tracking-receipt 校验。只有运行成功、批次和提交匹配且每条请求均有唯一对应回执时才确认结果。工作流成功可包含个别 failed。只重试未成功项，系统故障时先复查原运行，重新处理会重新扫描远端任务。
6. 演练可使用独立的测试请求和 simulate，或本地运行 python -m unittest discover -s tests。示例 SHA 仅为占位值。正式写入仍使用原组织 App，不向客户端授予 Project 写权限。

### 兼容旧版单条投递

调用 `POST /actions/workflows/receive-pr.yml/dispatches`，路径拼接在上述接口根地址后。请求体为 JSON，Content-Type 使用 application/json。下面的 Python 示例只构造**隔离演练**请求体。

```python
import json
from pathlib import Path
from uuid import uuid4

request = json.loads(Path("examples/tracking-request.json").read_text("utf-8"))
request["request_id"] = str(uuid4())
body = {
    "ref": "main",
    "inputs": {
        "payload": json.dumps(request, ensure_ascii=False, separators=(",", ":")),
        "simulate": True,
        "verify_access": True,
    },
}
encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
```

- 正式投递时替换成真实选中记录，只传 `inputs.payload`。不要将字典直接放入 payload，也不要将整个请求体再包成字符串。
- `simulate=true` 将建单、项目状态、复用和闭环全部放在内存中，不读写正式任务。额外指定 `verify_access=true` 会先请求真实安装令牌并只读检查写权限。单独启用 verify_access 而不启用 simulate 时，作业会跳过。
- 保持请求紧凑，避免超过 Actions 输入限制和 Issue 正文的 65,000 字节检查。不要传任何密钥。dispatch 输入可能对仓库内具有 Actions 权限的人可见。
- 保存响应中的 `workflow_run_id`，与 request_id、tracking_key 一起持久化。HTTP 成功只表示调度已受理。若未取得运行 ID，不要猜测最近一次运行，按下方重试策略处理。

## 4. 回执下载与幂等重试

1. 轮询 `GET /actions/runs/{workflow_run_id}`，开始可间隔 5 秒，随后退避至 30 秒，尊重限流和 Retry-After。等待 status 为 completed，记录 run_attempt。即使 conclusion 为 failure 也检查回执。
2. 调用 `GET /actions/runs/{workflow_run_id}/artifacts`，需要时翻页。精确匹配 `tracking-receipt-{workflow_run_id}-{run_attempt}`，要求 expired 为 false。演练包另有 `simulation-` 前缀，禁止计入正式立项。
3. 调用 `GET /actions/artifacts/{artifact_id}/zip`。GitHub 返回短期重定向地址，用不带原请求认证头的 HTTPS 请求下载。只读取 ZIP 根目录的 `tracking-receipt.json`，限制解压大小，不直接展开到工作目录。留存期为 14 天。
4. 校验 Schema、request_id 和 tracking_key，确保与本次提交匹配。成功结果只接受对应运行结论为 success 的正式回执。失败时 error 仅供排错，若原始请求无法解析，标识可能为 null。缺回执、错配、取消、过期或不确定时保留待确认状态，禁止标记成功。

| result | 个人侧处理 |
| --- | --- |
| created | 已新建 Issue、加入 Project 并确认初始状态。记录已立项 |
| existing | 已复用已有任务或修复部分失败。记录已追踪，不推断开发进度 |
| closed | main 快照已确认闭环。执行同步获取结果，不推断合入、覆盖或其他开发进度 |
| failed | 展示脱敏错误。格式或权限问题先修复，临时故障再重试 |

同一上游 PR 的业务唯一键是 tracking_key。所有业务工作流共享串行队列，GitHub 最多允许 100 个等待项。调用方应限制并发。对于超时、限流、网络问题或队列取消，先查原运行，再使用相同业务键和请求 ID 有限退避重试。每个新运行会重新查找开放和已关闭的 Issue，检查包含归档项的 Project 关联。不会按请求 ID 重复建单。已有状态和人工记录保持原样。若发现重复单，先由组织侧核对。

## 5. 消费闭环快照

调用 `GET /contents/data/closed-results.json?ref=main`，使用 `Accept: application/vnd.github.raw+json` 可直接读取文件。也可以用默认 JSON 响应，检查 encoding 为 base64 后解码 content。可保存 ETag 并发送 If-None-Match，304 时保持本地状态。

1. 校验版本、Schema、时间戳、业务键和来源白名单。按带时区的时间比较 generated_at，拒绝过期快照。下载、解析或校验失败时保留上一份有效数据。
2. 按 tracking_key 与 updated_at 幂等更新。`items` 覆盖组织当前已追踪且未显式撤销的任务，每条记录的 `status` 只有「已闭环」和默认值「适配中」两种取值。`已闭环` 表示授权成员已确认闭环，必须带 `closed_at` 和 `updated_at`，两者取该闭环指令评论的创建时间，重复确认不变；其余任务一律为「适配中」，只带 `updated_at`，不带 `closed_at`。`updated_at` 是该条目的最近更新时间：`已闭环` 取闭环指令评论的创建时间，`适配中` 取该条目首次纳入快照时的基线时间（上一份快照的 `generated_at`），无变化时保持不变。
3. `revoked_keys` 逐项记录显式撤销的组织闭环，保留雷达原始分析和立项历史。撤销标识持续保留到该任务再次成功发布；撤销后的任务不属于 `items`，个人雷达按原规则归为「未闭环」。不得将缺少标识、空列表、权限失败或单次拉取失败解释为撤销。键同时出现在 `items` 与 `revoked_keys` 时拒绝整份快照。
4. 个人侧保留原有的三种闭环状态：按 `status == "已闭环"` 判断闭环，`items` 中 `status` 为「已闭环」的显示「已闭环」，为「适配中」的显示「适配中」；`revoked_keys` 中的任务以及尚未出现在快照里的任务显示「未闭环」。旧版快照中 `items` 仅包含「已闭环」条目，仍按同样规则兼容；已同步的已闭环条目不会因新快照缺失而撤销，只有显式撤销才移除。先在暂存区完成全量校验，再原子替换展示数据。只渲染 `status`、`closed_at`、`updated_at` 和撤销标记这些公开字段，不展示 Issue 链接、人员或其他内部信息。

组织侧只在每周一北京时间 23:17 定时或主动手动运行时，读取上次快照生成之后的新闭环评论并更新快照，随后同步看板；评论不再即时触发。个人侧随后即可同步。项目确认与撤销操作见[协作规范](workflow.md)。

## 6. 消费实际适配记录

同一次同步用 Contents 只读权限调用 `GET /contents/data/adaptation-records.json?ref=main`，请求头与闭环文件相同。组织侧[授权发布](workflow.md#发布实际适配记录)后即可拉取，不依赖立项回执和闭环标记。

- 必填字段为 `schema_version: 1`、`generated_at`、`items`、`revoked_keys`。以规范的 `仓库#编号` 匹配所有归档。每条记录包含非空的 `markdown`（最多 16000 字符）、`status`（1–100 字符单行，取发布时 Project #1 的 `Status`）和 `updated_at`（正文或追踪状态最近一次变化时间）。时间必须带时区，记录时间不得晚于快照时间。
- Project 原「暂缓追踪」拆为「待前置」「不在本项目修改」「待进一步分析」，含义见[看板和职责](workflow.md#看板和职责)。`status` 继续使用开放的单行字符串，无需升级 Schema 版本；消费方须兼容三个新值及旧快照中的「暂缓追踪」，不能将这些状态推断为闭环。个人雷达直接将组织 `status` 作为追踪状态（含三个新值及「评估中」等组织状态），不再归入「评估中」；日报自身的「暂缓追踪」规则保持独立。
- 按第 5 节的版本、时间、显式撤销和原子替换规则独立合并。缺项、空快照、404 和读取失败保留旧记录。拒绝同一时刻内容冲突、闭环文件混用、已撤回记录过期重放。记录撤回只移除展示内容，撤销闭环也不移除记录。
- 组织侧只检查提取结果非空、长度和基本文本格式，不再检查链接或敏感信息，`markdown` 按原文发布。内容可能包含任意 Markdown、HTML、图片、外部链接或人员、排期等文字；个人侧必须按不可信内容安全渲染，禁止直接插入原文 HTML，展示范围由个人侧自行决定。
- 个人侧同步实际适配记录时，以条目中的 `status` 覆盖看板的追踪状态；记录撤回、缺少 `status` 或快照未包含该任务时回退到日报原状态。组织侧只在每周一北京时间 23:27 定时或手动 `refresh`/`publish` 时读取 Project Status，不是实时同步。
- 独立缓存记录并按键合并到看板，不回写到外发的 `analysis.adaptation_record`。记录中的 `status` 只在展示端覆盖追踪状态，不修改日报状态历史、评分、闭环或验收结果。

## 7. 个人侧验收清单

- [ ] 同号不同仓库、缺少评估字段、空分和零分均正确处理。
- [ ] 演练与正式回执隔离，两个并发请求按各自运行 ID 匹配。
- [ ] 缺回执、失败回执、错误标识和超时不会误报成功。
- [ ] 授权闭环、显式撤销、重新闭环与过期快照回放均通过测试。
- [ ] 技术记录在闭环前后可独立新增、更新、撤回和重新发布。原有计划与复核历史保持不变。
- [ ] 在公开 Pages 的网络请求和静态文件中检查无凭证、无组织内部详情。

GitHub API 参考包括[触发工作流](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)、[列出和下载 Artifact](https://docs.github.com/en/rest/actions/artifacts)、[读取仓库文件](https://docs.github.com/en/rest/repos/contents#get-repository-content)和[并发队列](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)。
