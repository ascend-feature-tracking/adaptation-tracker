"""Only whitelisted closure comments can change the main snapshot. Project mirrors it."""
import sys
from datetime import timezone
from typing import NamedTuple

from .common import (ADAPTING_OPTION, CLOSED, CLOSED_OPTION, CONFIG, OPEN_OPTION, Problem, now,
                     save, strict_json, timestamp, validate)
from .create_issue import tracking_key
from .manage_project import GitHub

COMMANDS = {"/闭环": CLOSED_OPTION, "/撤销闭环": OPEN_OPTION}


class Decision(NamedTuple):
    key: str
    issue_id: str
    value: str
    at: str | None = None


def inventory(gh):
    rows, problems, issue_ids = {}, [], {}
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
            issue_ids[issue["number"]] = (key, issue["node_id"])
        except Problem as exc:
            problems.append((issue["number"], str(exc)))
    return rows, problems, issue_ids


def apply_decision(items, revoked, decision, instant):
    key = decision.key
    if decision.value == CLOSED_OPTION:
        at = decision.at or instant
        current = items.get(key)
        if current is None or current["status"] != CLOSED_OPTION:
            items[key] = dict(status=CLOSED_OPTION, closed_at=at, updated_at=at)
        revoked.discard(key)
    elif decision.value == OPEN_OPTION:
        current = items.get(key)
        if current is not None and current["status"] == CLOSED_OPTION:
            del items[key]
            revoked.add(key)
    else:
        raise Problem("未知闭环指令")


def closed_keys(items):
    return {key for key, item in items.items() if item["status"] == CLOSED_OPTION}


def snapshot(gh, previous, decision=None, *, sync=False):
    validate("closed-results", previous)
    rows, problems, _ = inventory(gh)
    items = previous["items"].copy()
    revoked = set(previous["revoked_keys"])
    if closed_keys(items) - rows.keys():
        problems.append((0, "已发布任务不可见或标识丢失，禁止推断撤销"))
    if problems:
        return None, problems
    if sync:
        if decision is not None:
            raise Problem("必须先成功发布快照才能同步看板")
        closed = closed_keys(items)
        for key, (_, item, archived, closure) in rows.items():
            expected = CLOSED_OPTION if key in closed else OPEN_OPTION
            if not archived and closure != expected:
                gh.set_closure(item, expected)
        return previous, []

    if decision is None:
        return previous, []
    instant = now()
    key = decision.key
    if key not in rows or rows[key][0] != decision.issue_id:
        raise Problem("指令与当前 Issue 的追踪标识不一致")
    apply_decision(items, revoked, decision, instant)
    output = dict(schema_version=1, generated_at=instant, items=items, revoked_keys=sorted(revoked))
    return validate("closed-results", output), []


def new_decisions(gh, previous, issue_ids):
    cursor = timestamp(previous["generated_at"])
    since = cursor.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    rows = []
    for comment in gh.comments(since):
        created_at = comment.get("created_at")
        created = timestamp(created_at)
        if created < cursor:
            continue
        user = comment.get("user") or {}
        actor = user.get("id")
        value = COMMANDS.get(comment.get("body"))
        if (type(actor) is not int or actor not in CONFIG["closure_operator_ids"]
                or user.get("type") != "User" or not value):
            continue
        issue_url = comment.get("issue_url")
        if not isinstance(issue_url, str):
            continue
        number = issue_url.rstrip("/").rsplit("/", 1)[-1]
        if not number.isdigit() or int(number) not in issue_ids:
            continue
        comment_id = comment.get("id")
        if type(comment_id) is not int:
            raise Problem("评论编号无效")
        key, issue_id = issue_ids[int(number)]
        decision = Decision(key, issue_id, value, created.isoformat(timespec="seconds"))
        rows.append((created, comment_id, decision))
    rows.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in rows]


def refresh(gh, previous):
    validate("closed-results", previous)
    rows, problems, issue_ids = inventory(gh)
    items = previous["items"].copy()
    revoked = set(previous["revoked_keys"])
    if closed_keys(items) - rows.keys():
        problems.append((0, "已发布任务不可见或标识丢失，禁止推断撤销"))
    if problems:
        return None, problems
    decisions = new_decisions(gh, previous, issue_ids)
    for decision in decisions:
        if decision.key not in rows or rows[decision.key][0] != decision.issue_id:
            raise Problem("评论与当前 Issue 的追踪标识不一致")
    instant = now()
    for decision in decisions:
        apply_decision(items, revoked, decision, instant)
    for key in list(items):
        if items[key]["status"] == ADAPTING_OPTION and (key not in rows or key in revoked):
            del items[key]
    for key in rows:
        if key not in revoked and key not in items:
            # Use the previous snapshot time as the baseline so a closure comment
            # created at the same second as the new entry still advances updated_at.
            items[key] = dict(status=ADAPTING_OPTION, updated_at=previous["generated_at"])
    if items == previous["items"] and revoked == set(previous["revoked_keys"]):
        return previous, []
    if timestamp(instant) <= timestamp(previous["generated_at"]):
        raise Problem("快照时间未推进")
    output = dict(schema_version=1, generated_at=instant, items=items, revoked_keys=sorted(revoked))
    return validate("closed-results", output), []


def run(write=False, *, sync=False):
    try:
        previous = strict_json(CLOSED.read_text("utf-8"))
        gh = GitHub()
        if write:
            output, problems = refresh(gh, previous)
        else:
            output, problems = snapshot(gh, previous, sync=sync)
        for number, reason in problems:
            print(f"Issue #{number}  {reason}")
        if problems:
            raise SystemExit(1)
        if write and output != previous:
            save(CLOSED, output)
        closed = len(closed_keys(output["items"]))
        print(f"闭环 {closed} 项，适配中 {len(output['items']) - closed} 项，"
              f"撤销 {len(output['revoked_keys'])} 项")
    except Problem as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    if sys.argv[1:] == ["--sync"]:
        run(sync=True)
    elif sys.argv[1:] == ["--refresh"]:
        run(write=True)
    else:
        raise SystemExit("请指定 --refresh 或 --sync")
