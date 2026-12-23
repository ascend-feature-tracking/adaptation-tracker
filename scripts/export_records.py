"""Publish reviewed technical notes independently of Project and closure decisions."""
import os
import re
from pathlib import Path

from .common import CONFIG, ROOT, Problem, now, save, strict_json, timestamp, valid_key, validate
from .create_issue import tracking_key
from .manage_project import list_issues

RECORDS = ROOT / "data/adaptation-records.json"
HEADING = re.compile(r"^### 实际适配记录[ \t]*$", re.M)
NEXT_SECTION = re.compile(r"^#{1,3}[ \t]+", re.M)
PLACEHOLDER = re.compile(r"待补充(?:[（(][^\n]*[）)])?|_No response_", re.I)
# Match complete URLs, including any query or fragment, before allowing a link.
LINK = re.compile(r"https?://[^\s\x60()\[\]<>，。；、（）《》]+", re.I)
PUBLIC_LINK = re.compile(
    r"https://github\.com/(?:vllm-project/(?:vllm-ascend|vllm)|sgl-project/sglang)/"
    r"(?:pull/[1-9][0-9]*(?:/commits/[a-f0-9]{40})?|issues/[1-9][0-9]*|"
    r"commit/[a-f0-9]{7,40}|(?:blob|tree)/[A-Za-z0-9_./+-]+)"
    r"(?:#L[1-9][0-9]*(?:-L[1-9][0-9]*)?)?"
)
PRIVATE_TEXT = re.compile(
    r"内部|内网|私有|负责人|参与人|分工|排期|优先级|工号|电话|邮箱|密钥|密码|令牌|闭环状态|预计完成|"
    r"开发进度|项目进度|阻塞人|责任人|复查时间|待补充|_No response_|"
    r"@|＠|!\[|<[/!a-z]|[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]|"
    r"github_pat_|gh[pousr]_|bearer\s|-----BEGIN|(?:token|secret|password|api[_-]?key)\s*[:=]|"
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|(?<!\d)1[3-9]\d{9}(?!\d)|"
    r"github\.com|www\.|://|(?:javascript|mailto|data|file):|\\\\|[A-Z]:\\|\]\s*\(", re.I
)


def publication_problem(text):
    if not isinstance(text, str) or not 0 < len(text) <= 16000 or text.strip() != text:
        return "正文为空、长度超限或格式不规范"
    for match in LINK.finditer(text):
        url = match.group()
        if not PUBLIC_LINK.fullmatch(url) or "/../" in url or "/./" in url or "//" in url[8:]:
            return "含有允许范围以外的链接"
    # Strip only approved destinations before checking labels and the remaining text.
    plain = LINK.sub("URL", text).replace("](URL)", "]")
    if PRIVATE_TEXT.search(plain):
        return "命中敏感信息或不支持的标记规则"
    return None


def extract(body):
    """Works with both the automatic template and the manual form's textarea."""
    parts = HEADING.split((body or "").replace("\r\n", "\n"))
    if len(parts) == 1:
        return ""
    if len(parts) != 2:
        raise Problem("实际适配记录标题重复")
    text = NEXT_SECTION.split(parts[1], 1)[0].strip()
    if PLACEHOLDER.fullmatch(text):
        return ""
    return text


def check_key(key):
    if not valid_key(key) or int(key.partition("#")[2]) > 2147483647:
        raise Problem("适配记录标识无效")


def checked(doc):
    validate("adaptation-records", doc)
    generated = timestamp(doc["generated_at"])
    for key in doc["revoked_keys"]:
        check_key(key)
        if key in doc["items"]:
            raise Problem("适配记录与撤回冲突")
    for key, item in doc["items"].items():
        check_key(key)
        if timestamp(item["updated_at"]) > generated or publication_problem(item["markdown"]):
            raise Problem("适配记录时间或公开内容不符合约定")
    return doc


def authorize(event, env):
    sender = event.get("sender") or {}
    actor = sender.get("id")
    if (env.get("GITHUB_REPOSITORY") != CONFIG["tracker"]
            or (event.get("repository") or {}).get("full_name") != CONFIG["tracker"]
            or env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or type(actor) is not int or actor not in CONFIG["record_operator_ids"]
            or sender.get("type") != "User" or str(actor) != env.get("GITHUB_ACTOR_ID")):
        raise Problem("仅允许授权成员在 main 首次运行适配记录工作流")
    if env.get("GITHUB_EVENT_NAME") == "issues":
        issue = event["issue"]
        before = event.get("changes", {}).get("body", {}).get("from")
        if event.get("action") != "edited" or "pull_request" in issue or not isinstance(before, str):
            raise Problem("仅处理 Issue 正文编辑")
        key = tracking_key(issue["body"])
        if not key or key != tracking_key(before) or extract(before) == extract(issue["body"]):
            return "edit", set()
        return "edit", {key}
    if env.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise Problem("未知的适配记录事件")
    action, keys = event["inputs"]["action"], event["inputs"]["keys"].strip()
    if action not in ("preview", "publish", "withdraw"):
        raise Problem("无效操作")
    if keys == "all" and action != "withdraw":
        return action, None
    targets = {key.strip() for key in keys.split(",")}
    for key in targets:
        check_key(key)
    return action, targets


def export(previous, issues, action, targets, instant, event=None):
    checked(previous)
    items = previous["items"].copy()
    revoked = set(previous["revoked_keys"])
    if action == "withdraw":
        if not targets or targets - (items.keys() | revoked):
            raise Problem("撤回必须指定已发布的 PR")
        for key in targets:
            items.pop(key, None)
            revoked.add(key)
    else:
        seen = set()
        for issue in issues:
            body = issue.get("body") or ""
            key = tracking_key(body)
            if not key or (targets is not None and key not in targets):
                continue
            if key in seen:
                raise Problem("存在重复追踪标识，停止发布")
            seen.add(key)
            if targets is None and key in revoked:
                continue  # Only a deliberate, targeted publication can restore a withdrawal.
            if action == "edit":
                if key not in items:
                    continue
                original = event["issue"]
                if original["id"] != issue["id"] or original["body"] != body:
                    raise Problem("编辑事件已过期，请复核最新正文")
                if extract(event["changes"]["body"]["from"]) != items[key]["markdown"]:
                    raise Problem("存在未经发布的编辑，请复核后手动发布")
            text = extract(body)
            if not text:
                print(f"Issue #{int(issue['number'])} 无有效记录，保留原结果")
                continue
            reason = publication_problem(text)
            if reason:
                print(f"Issue #{int(issue['number'])} {reason}，保留原结果")
                if action == "edit" or (targets is not None and action == "publish"):
                    raise Problem("指定记录不能发布")
                continue
            if items.get(key, {}).get("markdown") != text:
                items[key] = dict(markdown=text, updated_at=instant)
                revoked.discard(key)
                print(f"Issue #{int(issue['number'])} 有可发布的变更")
        if targets and targets - seen:
            raise Problem("找不到指定的追踪标识")
    if items == previous["items"] and revoked == set(previous["revoked_keys"]):
        return previous
    if timestamp(instant) <= timestamp(previous["generated_at"]):
        raise Problem("快照时间未推进")
    return checked(dict(schema_version=1, generated_at=instant, items=items, revoked_keys=sorted(revoked)))


def run():
    event = strict_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text("utf-8"))
    action, targets = authorize(event, os.environ)
    previous = checked(strict_json(RECORDS.read_text("utf-8")))
    if action == "edit" and not targets.intersection(previous["items"]):
        return
    issues = () if action == "withdraw" else list_issues(CONFIG["tracker"], os.environ["TRACKER_TOKEN"])
    result = export(previous, issues, action, targets, now(), event)
    if action != "preview" and result != previous:
        save(RECORDS, result)
    print(f"适配记录 {len(result['items'])} 条，撤回 {len(result['revoked_keys'])} 条")


if __name__ == "__main__":
    try:
        run()
    except Problem as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("请检查事件来源、配置和快照格式") from None
