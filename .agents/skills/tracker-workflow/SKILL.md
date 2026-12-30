---
name: tracker-workflow
description: 维护 adaptation-tracker 组织端接收、Issue 与 Project 状态规则、巡检、闭环和实际适配记录导出及雷达接口兼容性。用于分析组织端流程、排查回执问题和离线验收。
---

# 组织侧适配工作流

在包含 `config/repositories.json` 和 `scripts/receive_batch.py` 的 adaptation-tracker 仓库根目录运行命令。个人侧的选择、发送和结果接收由对接方仓库自行负责，本仓库不读取其文件，也不依赖其技能。

- 核对接收与回执时先读 [数据接口](../../../docs/data-interface.md)，追踪 `scripts/receive_batch.py`、`scripts/receive_pr.py` 与相应工作流。以 `仓库#编号` 区分上游 PR，核对批次、提交及请求标识，复用已有 Issue 时保留人工编辑。
- 组织看板的新任务初始状态为「评估中」，未立项候选留在个人雷达，不再要求或恢复组织 Project 的「待评估」选项。个人雷达同名状态、首次快照中的未评定文字和历史快照继续兼容。
- 原「暂缓追踪」按[协作规范](../../../docs/workflow.md#看板和职责)分为「待前置」「不在本项目修改」「待进一步分析」。本项目包含 vllm-ascend 和 vllm，在这两个仓库中的修改都算「在本项目修改」，只有其他仓库的修改才用「不在本项目修改」。分别记录明确依赖及恢复动作、其他仓库的修改归属及跟踪项、未决问题及最小验证计划。归属或前置依赖尚不明确时用「待进一步分析」，不据此自动闭环。
- 核对项目状态、巡检或闭环时先读 [协作规范](../../../docs/workflow.md) 和 `config/repositories.json`，检查对应脚本与工作流。只允许白名单成员新发 Issue 评论 `/闭环` 或 `/撤销闭环` 确认和撤销；工作流只在每周定时或手动运行时批量处理上次快照之后的评论，不再因评论即时触发。main 快照决定回执和看板显示，直接改项目字段无效。仅导出闭环标记、时间及显式撤销，不把私钥、人员、排期、阻塞等内部信息带到个人雷达。
- 实际适配记录按[同步规则](../../../docs/workflow.md#同步实际适配记录)处理。用 `export-records.yml` 在每周定时或授权成员手动触发时预检、同步或撤回，只提取授权维护的「实际适配记录」小节，禁止复制原始 Issue。`sync` 对匹配 Issue 执行新增或更新，并读取 Project #1 的当前 Status 写入记录；定时运行等同 `sync` + `keys=all`，跳过空正文、格式不合规项和已撤回项，不自动撤回。`withdraw` 需授权成员手动指定标识。系统只检查非空、长度和基本文本格式，不检查链接或敏感信息。闭环状态和验收勾选独立。
- 变更接口时同步核对 `schemas/`、`examples/`、`docs/data-interface.md`、本仓库的解析逻辑和测试。对接方只依据这些已发布文件调整。默认用离线测试验证。演练回执不能作为真实立项证据。仅在用户授权对应操作时触发正式流程。

## 本地验收

使用 Python 3.12 或以上版本及仓库依赖，安装说明见 [README](../../../README.md)。在 PowerShell 中运行离线测试。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

接口自检只读取传入的请求文件，不联网、不发送请求。兼容性检查时，把对接方导出的请求文件路径传给同一命令。

```powershell
.\.venv\Scripts\python.exe -m scripts.check_requests examples/tracking-request.json examples/batch-request.json
```
