"""只从经审核的独立 JSON 块构建对外快照。"""
import re
from functools import lru_cache

from .common import (CLOSED, CONFIG, FINAL, Problem, now, save, strict_json,
                     timestamp, validate)
from .create_issue import PUBLIC, tracking_key
from .manage_project import GitHub, api

SHA = re.compile("[0-9a-f]{40}")
REPO = CONFIG["adaptation_repo"]
BASE = f"https://github.com/{REPO}"
# 不接受自由链接、联系人、富文本、换行或完整自然语言段落以外的元数据。
SAFE_REASON = re.compile(r"[\u4e00-\u9fffA-Za-z0-9 ，。；、：（）《》“”＋%-]{8,300}")
PRIVATE = re.compile(r"内部|私有|负责人|排期|阻塞|工号|电话|邮箱|讨论|https?|www|token|secret|github|密码|密钥|[0-9]{7}", re.I)


@lru_cache(maxsize=512)
def public(path):
    # 不携带 App 凭证。不可公开访问或被重定向的资源不能作为证据。
    return api(f"repos/{REPO}/{path}")


def conclusion(issue):
    blocks = PUBLIC.findall((issue["body"] or "").replace("\r\n", "\n"))
    if len(blocks) != 1:
        raise Problem("需要唯一的对外闭环 JSON 区块")
    data = strict_json(blocks[0])
    if not isinstance(data, dict):
        raise Problem("闭环区块须为对象")
    return data


def merged_pr(number):
    if type(number) is not int or not 0 < number <= 2147483647:
        raise Problem("适配 PR 编号无效")
    pr = public(f"pulls/{number}")
    sha = pr.get("merge_commit_sha")
    if (pr.get("merged") is not True or not pr.get("merged_at")
            or pr.get("html_url") != f"{BASE}/pull/{number}"
            or not isinstance(sha, str) or not SHA.fullmatch(sha)):
        raise Problem("关联 PR 未合入或缺少合入提交")
    return {"repo": REPO, "number": number, "url": f"{BASE}/pull/{number}",
            "state": "merged", "merge_commit": sha}


def check_commit(sha):
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise Problem("须填写完整的小写提交 SHA")
    if public("commits/" + sha).get("sha") != sha:
        raise Problem("无法核实公开提交")
    return f"{BASE}/commit/{sha}"


def publication(issue, status, data):
    if status not in FINAL or data.get("status") != status or data.get("approved") is not True:
        raise Problem("缺少发布确认或与看板终态不符")
    reason = data.get("reason")
    if (not isinstance(reason, str) or not SAFE_REASON.fullmatch(reason)
            or PRIVATE.search(reason) or len(reason.strip()) < 8):
        raise Problem("须填写经脱敏的明确对外结论，禁止链接、提及及管理信息")
    closed_at = data.get("closed_at")
    if timestamp(closed_at) > timestamp(now()):
        raise Problem("闭环日期不能在未来")
    out = dict(status=status, reason=reason, closed_at=closed_at,
               updated_at=closed_at, evidence=[], adaptation_prs=[])
    allowed = {"status", "approved", "reason", "closed_at"}
    if status == "已合入":
        allowed.update({"pr_numbers", "full_scope_accepted", "evidence"})
        numbers = data.get("pr_numbers")
        if (data.get("full_scope_accepted") is not True or not isinstance(numbers, list)
                or not 1 <= len(numbers) <= 100 or any(type(n) is not int for n in numbers)
                or len(set(numbers)) != len(numbers)):
            raise Problem("须确认全范围验收且列出所有适配 PR")
        out["full_scope_accepted"] = True
        out["adaptation_prs"] = [merged_pr(n) for n in numbers]
        expected = {check_commit(pr["merge_commit"]) for pr in out["adaptation_prs"]}
    elif status == "已覆盖":
        allowed.update({"target_baseline_sha", "evidence"})
        base = data.get("target_baseline_sha")
        expected = {check_commit(base)}
        out["target_baseline_sha"] = base
    else:
        if not reason.startswith(("技术原因：", "产品决策：")) or len(reason[5:].strip()) < 6:
            raise Problem("不适配须填写技术原因或产品决策及具体依据")
        expected = set()
    if set(data) - allowed:
        raise Problem("闭环区块包含未允许字段")
    if expected:
        evidence = data.get("evidence")
        if (not isinstance(evidence, list) or not all(isinstance(x, str) for x in evidence)
                or sorted(evidence) != sorted(expected)):
            raise Problem("须提供目标基线或每个合入提交的公开证据 URL")
        out["evidence"] = sorted(expected)
    return out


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
            item, status, archived = gh.item(issue)
            rows[key] = (issue, status)
            if not item:
                raise Problem("缺少 Project 关联")
            if not status:
                raise Problem("Project 状态为空")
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
    for key, (issue, status) in rows.items():
        try:
            if status not in FINAL:
                if key in old:
                    if conclusion(issue) != {"withdraw": True}:
                        raise Problem("已发布任务离开终态，须显式撤销旧结论")
                    revoked.add(key)
                continue
            result = publication(issue, status, conclusion(issue))
            if key in old:
                result["updated_at"] = old[key]["updated_at"]
                if result != old[key]:
                    result["updated_at"] = instant
            else:
                result["updated_at"] = instant
            items[key] = result
            revoked.discard(key)
        except Problem as exc:
            problems.append((issue["number"], str(exc)))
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
