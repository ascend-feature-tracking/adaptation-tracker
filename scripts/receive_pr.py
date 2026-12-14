"""串行消费 workflow_dispatch，任何重试均从远端事实恢复。"""
import os
from pathlib import Path

from .common import (CLOSED, CLOSED_OPTION, CONFIG, Problem, check_request, now, save, strict_json,
                     valid_id, valid_key, validate)
from .create_issue import issue_payload, tracking_key
from .manage_project import GitHub


def issue_index(gh):
    index = {}
    for issue in gh.issues():
        key = tracking_key(issue["body"] or "")
        if key:
            index.setdefault(key, []).append(issue)
        elif any(x["name"] == "adaptation" for x in issue["labels"]):
            raise Problem("已有适配单缺少标识，请先运行巡检")
    return index


def receive(gh, data, index=None):
    if index is None:
        index = issue_index(gh)
    key = data["tracking_key"]
    matches = index.get(key, [])
    if len(matches) > 1:
        raise Problem("检测到重复任务，请先人工核查")
    created = not matches
    issue = gh.create(issue_payload(data)) if created else matches[0]
    if created:
        index[key] = [issue]
    item, status, archived, closure = gh.item(issue)
    if not item:
        gh.add(issue)
        item, status, archived, closure = gh.item(issue)
    if not item:
        raise Problem("未确认 Project 关联，请重试")
    if closure == CLOSED_OPTION:
        return "closed"
    if not status:
        if archived:
            raise Problem("归档条目缺少状态，需人工复核")
        gh.initialize(item)
        item, status, archived, closure = gh.item(issue)
        if closure == CLOSED_OPTION:
            return "closed"
    if not item or not status or (created and status != CONFIG["initial_status"]):
        raise Problem("未确认项目初始状态，请检查内置规则后重试")
    if closure is None and not archived:
        # 重试可补齐新单的空字段，但不能把已发布记录的空值改成显式撤销。
        if created or key not in strict_json(CLOSED.read_text("utf-8"))["items"]:
            gh.initialize_closure(item)
    return "created" if created else "existing"


def process(raw, factory=GitHub):
    receipt = dict(schema_version=1, request_id=None, tracking_key=None,
                   result="failed", submitted_at=now())
    try:
        data = strict_json(raw)
        if isinstance(data, dict):
            if valid_id(data.get("request_id")):
                receipt["request_id"] = data["request_id"]
            if valid_key(data.get("tracking_key")):
                receipt["tracking_key"] = data["tracking_key"]
        check_request(data)
        receipt["result"] = receive(factory(), data)
    except Problem as exc:
        receipt["error"] = str(exc)
    except Exception:
        receipt["error"] = "处理异常，请检查配置和 GitHub 服务后重试"
    return validate("tracking-receipt", receipt)


if __name__ == "__main__":
    result = process(os.environ.get("PAYLOAD", ""))
    save(Path("tracking-receipt.json"), result)
    print(result["result"])
    raise SystemExit(int(result["result"] == "failed"))
