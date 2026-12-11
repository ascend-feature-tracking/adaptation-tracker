"""串行消费 workflow_dispatch，任何重试均从远端事实恢复。"""
import os
from pathlib import Path

from .common import (CONFIG, FINAL, Problem, check_request, now, save, strict_json,
                     valid_id, valid_key, validate)
from .create_issue import issue_payload, tracking_key
from .export_closed import conclusion, publication
from .manage_project import GitHub


def receive(gh, data):
    key = data["tracking_key"]
    matches = []
    for issue in gh.issues():
        body = issue["body"] or ""
        if tracking_key(body) == key:
            matches.append(issue)
        elif (not tracking_key(body) and
              any(x["name"] == "adaptation" for x in issue["labels"])):
            raise Problem("已有适配单缺少标识，请先运行巡检")
    if len(matches) > 1:
        raise Problem("检测到重复任务，请先人工核查")
    created = not matches
    issue = gh.create(issue_payload(data)) if created else matches[0]
    item, status, archived = gh.item(issue)
    if not item:
        gh.add(issue)
        item, status, archived = gh.item(issue)
    if not item:
        raise Problem("未确认 Project 关联，请重试")
    if not status:
        if archived:
            raise Problem("归档条目缺少状态，需人工复核")
        gh.initialize(item)
        item, status, _ = gh.item(issue)
    if not item or not status or (created and status != CONFIG["initial_status"]):
        raise Problem("未确认项目初始状态，请检查内置规则后重试")
    if status in FINAL:
        publication(issue, status, conclusion(issue))
        return "closed"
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
