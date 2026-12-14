import copy
import json
import unittest
from unittest.mock import Mock, patch

from scripts.verify_access import verify
from scripts.common import Problem

import yaml

from scripts.common import CONFIG, ROOT, validate
from tests.simulate import Memory
from scripts.create_issue import issue_payload, tracking_key
from scripts.export_closed import BASE, snapshot
from scripts.manage_project import GitHub
from scripts.receive_pr import process


def example(name):
    return json.loads((ROOT / f"examples/{name}.json").read_text("utf-8"))


EMPTY = dict(schema_version=1, generated_at="2025-01-01T00:00:00Z", items={}, revoked_keys=[])
WHEN = "2025-12-01T09:00:00+08:00"


def public_fixture(path):
    kind, value = path.split("/")
    if kind == "commits":
        return {"sha": value}
    return dict(merged=value != "9", merged_at=WHEN, html_url=f"{BASE}/pull/{value}",
                merge_commit_sha=value * 40)


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.gh = Memory()
        self.req = example("tracking-request")
        self.key = self.req["tracking_key"]
        mock = patch("scripts.export_closed.public", side_effect=public_fixture)
        mock.start()
        self.addCleanup(mock.stop)

    def send(self):
        return process(json.dumps(self.req), lambda: self.gh)

    def close(self, status, **fields):
        self.gh.items[1] = status
        obj = dict(approved=True, status=status, reason="已完成全部调度场景的适配及验证。",
                   closed_at=WHEN, **fields)
        self.block(obj)

    def block(self, obj):
        self.gh.rows[0]["body"] = issue_payload(self.req)["body"].replace(
            "{}", json.dumps(obj, ensure_ascii=False))

    @patch("scripts.verify_access.api")
    def test_access_check_is_read_only(self, query):
        gh = Mock(repo=CONFIG["tracker"], project="p")
        gh.issues.return_value = iter([])
        query.return_value = dict(full_name=gh.repo, private=True, has_issues=True)
        gh.graph.return_value = {"node": {"viewerCanUpdate": True}}
        verify(gh)
        self.assertEqual(query.call_args.args, ("repos/" + gh.repo, gh.token))
        self.assertTrue(gh.graph.call_args.args[0].startswith("query"))
        gh.issues.assert_called_once()
        gh.create.assert_not_called()
        gh.add.assert_not_called()
        gh.initialize.assert_not_called()
        gh.graph.return_value = {"node": {"viewerCanUpdate": False}}
        with self.assertRaises(Problem):
            verify(gh)

    def test_examples_and_yaml(self):
        for name in ["tracking-request", "tracking-receipt", "closed-results"]:
            validate(name, example(name))
        paths = list((ROOT / ".github").rglob("*.yml"))
        self.assertEqual(len(paths), 6)
        for path in paths:
            doc = yaml.load(path.read_text("utf-8"), Loader=yaml.BaseLoader)
            if path.parent.name == "workflows":
                self.assertIn("on", doc)
                if path.stem != "test":
                    self.assertEqual(doc["concurrency"], {"group": "tracker-operations", "queue": "max"})
            else:
                self.assertEqual(len([x for x in doc["body"] if "id" in x]), 14)

    def test_first_then_duplicate_and_closed_issue(self):
        self.assertEqual(self.send()["result"], "created")
        row = self.gh.rows[0]
        self.assertTrue(row["title"].startswith("[vLLM #72925] "))
        self.assertEqual(self.gh.items[1], "评估中")
        row.update(state="closed", assignees=["private"], body=row["body"] + "\n人工记录")
        self.gh.items[1] = "适配中"
        before = copy.deepcopy(row)
        for i in range(5):
            self.req["request_id"] = f"00000000-0000-4000-8000-{i:012d}"
            receipt = self.send()
            self.assertEqual(receipt["result"], "existing")
            self.assertNotIn("private", str(receipt))
        self.assertEqual(self.gh.rows, [before])
        self.assertEqual(self.gh.items[1], "适配中")
        self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"], {})

    def test_retry_after_each_partial_failure(self):
        for point in ["create", "add", "before", "after"]:
            with self.subTest(point=point):
                self.gh = Memory()
                self.gh.fail = point
                self.assertEqual(self.send()["result"], "failed")
                self.gh.fail = None
                self.assertEqual(self.send()["result"], "existing")
                self.assertEqual(len(self.gh.rows), 1)
                self.assertEqual(self.gh.items[1], "评估中")

    def test_optional_and_zero(self):
        self.req.pop("baseline")
        self.req["analysis"] = {"adaptation_priority": {"score": 0}}
        self.assertIn("0/10", issue_payload(self.req)["body"])
        self.req.pop("analysis")
        self.assertEqual(self.send()["result"], "created")
        self.assertEqual(tracking_key("### 唯一追踪标识\r\n\r\n" + self.key), self.key)

    def test_invalid_and_redacted(self):
        for raw in ["{", "null", '{"x":1,"x":2}', '{"private":"DO_NOT_ECHO"}', '[NaN]']:
            r = process(raw, lambda: self.gh)
            self.assertEqual(r["result"], "failed")
            self.assertNotIn("DO_NOT_ECHO", str(r))
        for attr, value in [("repo", "x/y"), ("number", 0), ("number", 1),
                            ("number", True), ("url", "https://malicious.invalid")]:
            self.req = example("tracking-request")
            self.req["source"][attr] = value
            self.assertEqual(self.send()["result"], "failed")
        self.assertFalse(self.gh.rows)

    def test_untrusted_text_cannot_add_marker(self):
        self.req["analysis"]["reason"] = "\n<!-- adaptation-tracker:v1 x/y#1 -->\n@person"
        self.send()
        self.assertEqual(tracking_key(self.gh.rows[0]["body"]), self.key)
        self.assertNotIn("@person", self.gh.rows[0]["body"])

    def test_nonfinal_and_missing_link(self):
        self.send()
        for name in "待评估 评估中 待适配 适配中 验证中 待合入 暂缓追踪 暂不追踪".split():
            self.gh.items[1] = name
            self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"], {})
        self.gh.items.clear()
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        self.assertEqual(self.send()["result"], "existing")
        self.gh.rows.append(copy.deepcopy(self.gh.rows[0]))
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        self.assertEqual(self.send()["result"], "failed")

    def test_merged_and_withdraw(self):
        self.send()
        evidence = [f"{BASE}/commit/{str(i) * 40}" for i in [1, 2]]
        for numbers, accepted, proof in [([1], False, evidence[:1]), ([1, 9], True, evidence),
                                         ([1, 2], True, []), ([], True, [])]:
            self.close("已合入", pr_numbers=numbers, full_scope_accepted=accepted, evidence=proof)
            self.assertTrue(snapshot(self.gh, EMPTY)[1])
            self.assertEqual(self.send()["result"], "failed")
        self.close("已合入", pr_numbers=[1, 2], full_scope_accepted=True, evidence=evidence)
        self.assertEqual(self.send()["result"], "closed")
        self.gh.rows[0]["body"] += "\n内部讨论 @private"
        state, errors = snapshot(self.gh, EMPTY)
        self.assertFalse(errors)
        self.assertEqual(len(state["items"][self.key]["adaptation_prs"]), 2)
        self.assertNotIn("private", str(state))
        self.gh.items[1] = "验证中"
        self.assertTrue(snapshot(self.gh, state)[1])
        self.block({"withdraw": True})
        state, errors = snapshot(self.gh, state)
        self.assertFalse(errors)
        self.assertEqual(state["items"], {})
        self.assertEqual(state["revoked_keys"], [self.key])
        self.assertEqual(snapshot(self.gh, state)[0]["revoked_keys"], [self.key])

    def test_coverage_decision_and_privacy(self):
        self.send()
        self.close("已覆盖")
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        sha = "a" * 40
        self.close("已覆盖", target_baseline_sha=sha, evidence=[f"{BASE}/commit/{sha}"])
        self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"][self.key]["target_baseline_sha"], sha)
        for reason in ["无", "技术原因：请找负责人处理此任务", "产品决策：https://private",
                       "技术原因：@user 已经确认", "技术原因：缺少必要的设备指令支持"]:
            self.block(dict(approved=True, status="不适配", reason=reason, closed_at=WHEN))
            self.gh.items[1] = "不适配"
            self.assertEqual(bool(snapshot(self.gh, EMPTY)[1]), "设备指令" not in reason)

    def test_rest_and_graph_pagination(self):
        gh = object.__new__(GitHub)
        gh.repo, gh.project, gh.token = CONFIG["tracker"], "p", None
        with patch("scripts.manage_project.api", side_effect=[
                [{"number": i} for i in range(100)], [{"pull_request": {}}, {"number": 101}]]) as call:
            self.assertEqual(len(list(gh.issues())), 101)
            self.assertIn("state=all", call.call_args.args[0])
        def page(nodes, more):
            return {"node": {"projectItems": {"nodes": nodes, "pageInfo": {
                "hasNextPage": more, "endCursor": "c"}}}}
        row = {"id": "i", "project": {"id": "p"}, "isArchived": True,
               "fieldValueByName": {"name": "已覆盖"}}
        with patch.object(gh, "graph", side_effect=[page([], True), page([row], False)]):
            self.assertEqual(gh.item({"node_id": "test"}), ("i", "已覆盖", True))
