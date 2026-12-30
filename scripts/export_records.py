"""Sync technical notes independently of Project and closure decisions."""
import os
import re
from pathlib import Path

from .common import CONFIG, ROOT, Problem, now, save, strict_json, timestamp, valid_key, validate
from .create_issue import tracking_key
from .manage_project import GitHub, list_issues

RECORDS = ROOT / "data/adaptation-records.json"
HEADING = re.compile(r"^### 实际适配记录[ \t]*$", re.M)
NEXT_SECTION = re.compile(r"^#{1,3}[ \t]+", re.M)
PLACEHOLDER = re.compile(r"待补充(?:[（(][^\n]*[）)])?|_No response_", re.I)
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def publication_problem(text):
    if not isinstance(text, str) or not 0 < len(text) <= 16000 or text.strip() != text:
        return "正文为空、长度超限或格式不规范"
    if CONTROL.search(text):
        return "正文含有不支持的控制字符"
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


def project_status(issue, status_of=None):
    status = issue.get("tracking_status") if status_of is None else status_of(issue)
    if (not isinstance(status, str) or not 0 < len(status) <= 100
            or status.strip() != status or "\n" in status or "\r" in status):
        raise Problem(f"Issue #{int(issue['number'])} 缺少有效的 Project Status")
    return status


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
        problem = publication_problem(item["markdown"]) if item["markdown"] else None
        if timestamp(item["updated_at"]) > generated or problem:
            raise Problem("适配记录时间或格式不符合约定")
    return doc


def authorize(event, env):
    if (env.get("GITHUB_REPOSITORY") != CONFIG["tracker"]
            or (event.get("repository") or {}).get("full_name") != CONFIG["tracker"]
            or env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_RUN_ATTEMPT") != "1"):
        raise Problem("仅允许在 main 首次运行适配记录工作流")
    if env.get("GITHUB_EVENT_NAME") == "schedule":
        return "sync", None
    sender = event.get("sender") or {}
    actor = sender.get("id")
    if (env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or type(actor) is not int or actor not in CONFIG["record_operator_ids"]
            or sender.get("type") != "User" or str(actor) != env.get("GITHUB_ACTOR_ID")):
        raise Problem("仅允许授权成员在 main 首次运行适配记录工作流")
    action, keys = event["inputs"]["action"], event["inputs"]["keys"].strip()
    if action not in ("preview", "sync", "withdraw"):
        raise Problem("无效操作")
    if keys == "all" and action != "withdraw":
        return action, None
    targets = {key.strip() for key in keys.split(",")}
    for key in targets:
        check_key(key)
    return action, targets


def export(previous, issues, action, targets, instant, status_of=None):
    if action not in ("preview", "sync", "withdraw"):
        raise Problem("无效操作")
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
                raise Problem("存在重复追踪标识，停止同步")
            seen.add(key)
            if targets is None and key in revoked:
                continue  # Only a deliberate, targeted publication can restore a withdrawal.
            try:
                text = extract(body)
            except Problem as exc:
                text, reason = "", str(exc)
            else:
                reason = publication_problem(text) if text else None
            if targets is not None and reason:
                raise Problem("指定记录不能同步")
            if key in revoked and (not text or reason):
                print(f"Issue #{int(issue['number'])} 无有效记录，无法恢复撤回")
                continue
            status = project_status(issue, status_of)
            current = items.get(key)
            if text and not reason:
                markdown = text
            elif current is not None:
                markdown = current["markdown"]
            else:
                markdown = ""
            if reason:
                print(f"Issue #{int(issue['number'])} {reason}，仅同步 Status")
            elif not text:
                print(f"Issue #{int(issue['number'])} 无有效记录，仅同步 Status")
            if current is None or current.get("markdown") != markdown or current.get("status") != status:
                items[key] = dict(markdown=markdown, status=status, updated_at=instant)
                revoked.discard(key)
                print(f"Issue #{int(issue['number'])} 有可同步的变更")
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
    if action == "withdraw":
        issues, status_of = (), None
    else:
        gh = GitHub()
        issues = list_issues(CONFIG["tracker"], os.environ["TRACKER_TOKEN"])

        def status_of(issue):
            item, status, _, _ = gh.item(issue)
            if not item:
                raise Problem(f"Issue #{int(issue['number'])} 缺少 Project 关联或 Status")
            return status

    result = export(previous, issues, action, targets, now(), status_of=status_of)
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
