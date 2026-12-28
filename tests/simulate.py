"""隔离演练，不创建 GitHub 客户端，且不接收安装令牌。"""
import os
from pathlib import Path

from scripts.common import Problem, save, strict_json
from scripts.export_closed import Decision, snapshot
from scripts.receive_pr import process


class Memory:
    def __init__(self):
        self.rows = []
        self.comment_rows = []
        self.items = {}
        self.closures = {}
        self.closed_keys = set()
        self.fail = None

    def issues(self):
        return iter(self.rows)

    def comments(self, since):
        return iter(self.comment_rows)

    def create(self, payload):
        n = len(self.rows) + 1
        issue = dict(payload, number=n, node_id=str(n), state="open", assignees=[],
                     labels=[{"name": name} for name in payload["labels"]])
        self.rows.append(issue)
        if self.fail == "create":
            raise Problem("创建响应丢失")
        return issue

    def item(self, issue):
        n = issue["number"]
        return (str(n) if n in self.items else None, self.items.get(n), False, self.closures.get(n))

    def add(self, issue):
        self.items.setdefault(issue["number"], None)
        if self.fail == "add":
            raise Problem("关联响应丢失")

    def set_closure(self, item, value):
        self.closures[int(item)] = value

    def initialize(self, item):
        if self.fail == "before":
            raise Problem("初始化异常")
        self.items[int(item)] = "评估中"
        if self.fail == "after":
            raise Problem("状态响应丢失")


if __name__ == "__main__":
    raw = os.environ["PAYLOAD"]
    gh = Memory()
    receipt = process(raw, lambda: gh)
    save(Path("tracking-receipt.json"), receipt)
    if receipt["result"] == "failed":
        raise SystemExit(1)
    assert receipt["result"] == "created" and gh.items[1] == "评估中"
    assert process(raw, lambda: gh)["result"] == "existing"
    assert len(gh.rows) == 1
    assert gh.closures[1] == "未闭环"
    gh.closures[1] = "已闭环"
    assert process(raw, lambda: gh)["result"] == "existing"
    empty = dict(schema_version=1, generated_at="2025-01-01T00:00:00Z", items={}, revoked_keys=[])
    state, errors = snapshot(gh, empty, Decision(strict_json(raw)["tracking_key"], "1", "已闭环"))
    gh.closed_keys = {key for key, item in state["items"].items() if item["status"] == "已闭环"}
    assert not errors and strict_json(raw)["tracking_key"] in state["items"]
    assert process(raw, lambda: gh)["result"] == "closed"
    print("隔离演练通过，创建、初始化、复用、闭环及回执均符合预期")
