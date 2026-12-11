"""Issue 正文只在首次建单时写入。"""
import html
import re

from .common import CONFIG, Problem, valid_key

MARKER = re.compile(r"^<!-- adaptation-tracker:v1 ([^\s]+) -->[ \t]*$", re.M)
MANUAL = re.compile(r"^### 唯一追踪标识\n\s*([^\s]+)[ \t]*$", re.M)
PUBLIC = re.compile(r"^#{2,3} 对外闭环结论[ \t]*\n\s*\x60{3}json\n(.*?)\n\x60{3}[ \t]*$", re.M | re.S)


def tracking_key(body):
    body = (body or "").replace("\r\n", "\n")
    matches = MARKER.findall(body) + MANUAL.findall(body)
    if not matches:
        return None
    if len(matches) != 1 or not valid_key(matches[0]):
        raise Problem("追踪标识重复或不合法")
    return matches[0]


def safe(value):
    if value is None or value == "" or value == []:
        return "待评估"
    if isinstance(value, list):
        return "、".join(map(safe, value))
    # 单行引用外部文本，防止插入控制区块、图片、HTML 和提及。
    text = html.escape(" ".join(str(value).split())).replace("@", "＠")
    return re.sub(r"([\\\x60*_\[\]#!|~])", r"\\\1", text)


def issue_payload(data):
    src = data["source"]
    source = CONFIG["sources"][src["repo"]]
    a = data.get("analysis") or {}
    diff = a.get("adaptation") or {}
    perf = a.get("performance") or {}
    priority = a.get("adaptation_priority") or {}
    base = data.get("baseline") or {}
    key = data["tracking_key"]
    title = f"[{source['display']} #{src['number']}] " + src["title"].replace("@", "＠")
    steps = "\n".join("- " + safe(s) for s in a.get("adaptation_record") or []) or "待评估"
    score = priority.get("score")
    points = "待评估" if score is None else f"{score}/{priority.get('max_score') or 10}"
    body = f"""<!-- adaptation-tracker:v1 {key} -->
## 雷达快照（首次生成，重试不会覆盖）

### 上游 PR 信息
{src['url']} · 合入提交 {safe(src.get('merge_sha'))} · 日报 {safe(a.get('report_date'))}

### 唯一追踪标识（请保留首行标记）
{key}

### PR 简述
{safe(a.get('reason'))}

### 特性分类和适用范围
- 分类 {safe(a.get('category'))} · {safe(a.get('feature_types'))}
- 模型 {safe(a.get('applicable_models'))}
- 平台 {safe(a.get('applicable_platforms'))}

### 适配难度及评估依据
{safe(diff.get('grade'))} · {safe(diff.get('reason'))}

### 性能收益分析
{safe(perf.get('grade'))} · {safe(perf.get('summary'))}

### 雷达适配优先级评分
{safe(priority.get('state'))} · {points} · {safe(priority.get('reason'))}（仅供评估）

### 建议适配步骤
{steps}

### 评估基线
- Ascend main {safe(base.get('ascend_main_sha'))}
- 配套 vLLM {safe(base.get('paired_vllm_sha'))}

## 人工维护区

### 实际适配方案
待补充

### 验收清单
- [ ] 核对全部上游能力、目标基线和支持范围
- [ ] 完成功能、性能和回归验证，记录可复核证据
- [ ] 复核所有关联 PR 和对外结论

### 关联的 Ascend 适配 PR
可列多条，闭环时在下方 JSON 中逐一登记。

### 阻塞及依赖
待补充

### 对外闭环结论
\x60\x60\x60json
{{}}
\x60\x60\x60
请按 docs/workflow.md 填写，仅在审核通过后批准发布。
"""
    if len(body.encode("utf-8")) > 65000:
        raise Problem("Issue 正文过长，请精简雷达摘要")
    return {"title": title, "body": body, "labels": ["adaptation", source["label"]]}
