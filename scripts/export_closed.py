"""只按 Project 的闭环状态导出，Issue 正文仅用于识别任务。"""
from .common import (CLOSED, CLOSED_OPTION, OPEN_OPTION, Problem, now, save,
                     strict_json, validate)
from .create_issue import tracking_key
from .manage_project import GitHub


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
            item, _, _, closure = gh.item(issue)
            rows[key] = closure
            if not item:
                raise Problem("缺少 Project 关联")
        except Problem as exc:
            problems.append((issue["number"], str(exc)))
    return rows, problems


def snapshot(gh, previous):
    validate("closed-results", previous)
    rows, problems = inventory(gh)
    old = previous["items"]
    revoked = set(previous.get("revoked_keys", []))
    items = {}
    instant = now()
    for key, closure in rows.items():
        if closure == CLOSED_OPTION:
            # 重复导出沿用首次确认的时间，保留已经发布的历史结论。
            items[key] = old.get(key) or dict(status=CLOSED_OPTION, closed_at=instant,
                                              updated_at=instant)
            revoked.discard(key)
        elif key in old:
            if closure == OPEN_OPTION:
                revoked.add(key)
            else:
                # 清空字段或未知选项不代表明确撤销。
                items[key] = old[key]
    if old.keys() - rows.keys():
        problems.append((0, "已发布任务不可见或标识丢失，禁止推断撤销"))
    if problems:
        return None, problems
    output = dict(schema_version=1, generated_at=instant, items=items, revoked_keys=sorted(revoked))
    return validate("closed-results", output), []


def run(write=False):
    try:
        previous = strict_json(CLOSED.read_text("utf-8"))
        output, problems = snapshot(GitHub(), previous)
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
    run(write=True)
