"""只有白名单成员新发的 Issue 指令可以更改 main 快照。Project 只显示结果。"""
import os
import sys
from pathlib import Path
from typing import NamedTuple

from .common import (CLOSED, CLOSED_OPTION, CONFIG, OPEN_OPTION, Problem, now,
                     save, strict_json, validate)
from .create_issue import tracking_key
from .manage_project import GitHub


class Decision(NamedTuple):
    key: str
    issue_id: str
    value: str


def authorize(event, env):
    """只信任 Actions 事件和账号数字 ID。禁止重跑旧指令或套用其他 Issue。"""
    sender = event.get("sender") or {}
    comment = event.get("comment") or {}
    user = comment.get("user") or {}
    issue = event.get("issue") or {}
    actor = sender.get("id")
    if (env.get("GITHUB_EVENT_NAME") != "issue_comment"
            or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_REPOSITORY") != CONFIG["tracker"]
            or (event.get("repository") or {}).get("full_name") != CONFIG["tracker"]
            or event.get("action") != "created" or "pull_request" in issue
            or type(actor) is not int or actor not in CONFIG["closure_operator_ids"]
            or str(actor) != env.get("GITHUB_ACTOR_ID") or user.get("id") != actor
            or sender.get("type") != "User" or user.get("type") != "User"):
        raise Problem("闭环指令来源未获授权或属于重跑")
    value = {"/闭环": CLOSED_OPTION, "/撤销闭环": OPEN_OPTION}.get(comment.get("body"))
    key = tracking_key(issue.get("body"))
    if not key or not value or not issue.get("node_id"):
        raise Problem("需要适配 Issue 和完整的闭环指令")
    return Decision(key, issue["node_id"], value)


def inventory(gh):
    rows, problems = {}, []
    for issue in gh.issues():
        try:
            key = tracking_key(issue["body"])
            if not key:
                if any(x["name"] == "adaptation" for x in issue["labels"]):
                    raise Problem("缺少唯一标识")
                continue
            if key in rows:
                raise Problem("同一上游 PR 有重复 Issue")
            item, _, archived, closure = gh.item(issue)
            if not item:
                raise Problem("缺少 Project 关联")
            rows[key] = (issue["node_id"], item, archived, closure)
        except Problem as exc:
            problems.append((issue["number"], str(exc)))
    return rows, problems


def snapshot(gh, previous, decision=None, *, sync=False):
    validate("closed-results", previous)
    rows, problems = inventory(gh)
    items = previous["items"].copy()
    revoked = set(previous.get("revoked_keys", []))
    if items.keys() - rows.keys():
        problems.append((0, "已发布任务不可见或标识丢失，禁止推断撤销"))
    if problems:
        return None, problems
    if sync:
        if decision is not None:
            raise Problem("必须先成功发布快照才能同步看板")
        for key, (_, item, archived, closure) in rows.items():
            expected = CLOSED_OPTION if key in items else OPEN_OPTION
            if not archived and closure != expected:
                gh.set_closure(item, expected)
        return previous, []

    if decision is None:
        return previous, []
    instant = now()
    key = decision.key
    if key not in rows or rows[key][0] != decision.issue_id:
        raise Problem("指令与当前 Issue 的追踪标识不一致")
    if decision.value == CLOSED_OPTION:
        items.setdefault(key, dict(status=CLOSED_OPTION, closed_at=instant, updated_at=instant))
        revoked.discard(key)
    elif decision.value == OPEN_OPTION:
        if items.pop(key, None) is not None:
            revoked.add(key)
    else:
        raise Problem("未知闭环指令")
    output = dict(schema_version=1, generated_at=instant, items=items, revoked_keys=sorted(revoked))
    return validate("closed-results", output), []


def run(write=False, *, sync=False):
    try:
        decision = None
        if write:
            event = strict_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text("utf-8"))
            decision = authorize(event, os.environ)
        previous = strict_json(CLOSED.read_text("utf-8"))
        output, problems = snapshot(GitHub(), previous, decision, sync=sync)
        for number, reason in problems:
            print(f"Issue #{number}  {reason}")
        if problems:
            raise SystemExit(1)
        if write:
            save(CLOSED, output)
        print(f"闭环 {len(output['items'])} 项，撤销 {len(output['revoked_keys'])} 项")
    except Problem as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    if sys.argv[1:] == ["--sync"]:
        run(sync=True)
    elif sys.argv[1:] == ["--decide"]:
        run(write=True)
    else:
        raise SystemExit("请指定 --decide 或 --sync")
