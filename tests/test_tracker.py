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
from scripts.export_closed import snapshot
from scripts.manage_project import GitHub
from scripts.receive_pr import process


def example(name):
    return json.loads((ROOT / f"examples/{name}.json").read_text("utf-8"))


EMPTY = dict(schema_version=1, generated_at="2025-01-01T00:00:00Z", items={}, revoked_keys=[])
WHEN = "2025-12-01T09:00:00+08:00"


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.gh = Memory()
        self.req = example("tracking-request")
        self.key = self.req["tracking_key"]

    def send(self):
        return process(json.dumps(self.req), lambda: self.gh)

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
                self.assertEqual(len([x for x in doc["body"] if "id" in x]), 13)

    def test_first_then_duplicate_and_closed_issue(self):
        self.assertEqual(self.send()["result"], "created")
        row = self.gh.rows[0]
        self.assertTrue(row["title"].startswith("[vLLM #72925] "))
        self.assertEqual(self.gh.items[1], "评估中")
        self.assertEqual(self.gh.closures[1], "未闭环")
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

    def test_closure_is_independent_of_issue_status_and_evidence(self):
        self.send()
        issue = self.gh.rows[0]
        self.assertNotIn("对外闭环结论", issue["body"])
        issue["body"] += "\n### 对外闭环结论\n```json\nprivate\n```"
        issue["state"] = "closed"
        for status in ("已合入", "已覆盖", "不适配", "评估中"):
            self.gh.items[1] = status
            self.assertEqual(self.send()["result"], "existing")
            self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"], {})
        issue["state"] = "open"
        self.gh.closures[1] = "已闭环"
        for status in ("评估中", "适配中", "已合入", "暂缓追踪", None):
            self.gh.items[1] = status
            self.assertEqual(self.send()["result"], "closed")
            self.assertEqual(self.gh.items[1], status)
            with patch("scripts.export_closed.now", return_value=WHEN):
                state, errors = snapshot(self.gh, EMPTY)
            self.assertFalse(errors)
            self.assertEqual(state["items"], {self.key: dict(
                status="已闭环", closed_at=WHEN, updated_at=WHEN)})
            self.assertEqual(snapshot(self.gh, state)[0]["items"], state["items"])
        state["items"][self.key]["reason"] = "private"
        with self.assertRaises(Problem):
            validate("closed-results", state)

    def test_explicit_reopen_and_reclose(self):
        self.send()
        self.gh.closures[1] = "已闭环"
        with patch("scripts.export_closed.now", return_value=WHEN):
            state, _ = snapshot(self.gh, EMPTY)
        self.gh.closures.clear()
        self.assertEqual(snapshot(self.gh, state)[0]["items"], state["items"])
        with patch("scripts.receive_pr.CLOSED") as published:
            published.read_text.return_value = json.dumps(state)
            self.assertEqual(self.send()["result"], "existing")
            self.assertFalse(self.gh.closures)
        self.gh.closures[1] = "未闭环"
        self.gh.items[1] = "已合入"
        self.assertEqual(self.send()["result"], "existing")
        reopened, errors = snapshot(self.gh, state)
        self.assertFalse(errors)
        self.assertEqual(reopened["items"], {})
        self.assertEqual(snapshot(self.gh, reopened)[0]["revoked_keys"], [self.key])
        self.gh.closures[1] = "已闭环"
        again, errors = snapshot(self.gh, reopened)
        self.assertFalse(errors)
        self.assertEqual(again["revoked_keys"], [])
        self.assertNotEqual(again["items"][self.key]["closed_at"], WHEN)
        self.gh.rows.clear()
        self.assertIsNone(snapshot(self.gh, again)[0])

    def test_preserve_legacy_snapshot(self):
        self.send()
        data = copy.deepcopy(EMPTY)
        data["items"][self.key] = dict(status="不适配", reason="技术原因：目标设备缺少必要指令",
                                       closed_at=WHEN, updated_at=WHEN, adaptation_prs=[], evidence=[])
        self.assertEqual(snapshot(self.gh, data)[0]["revoked_keys"], [self.key])
        self.gh.closures[1] = "已闭环"
        self.assertEqual(snapshot(self.gh, data)[0]["items"], data["items"])

    @patch.dict("os.environ", TRACKER_TOKEN="test", GITHUB_REPOSITORY=CONFIG["tracker"])
    @patch.object(GitHub, "graph")
    def test_separate_project_fields(self, graph):
        project = dict(id="p", closed=False, public=False,
                       field=dict(id="progress", options=[dict(name="评估中", id="initial")]))
        graph.return_value = {"organization": {"projectV2": project}}
        with self.assertRaises(Problem):
            GitHub()
        project["closure"] = dict(id="closure", options=[
            dict(name="未闭环", id="open"), dict(name="已闭环", id="closed")])
        gh = GitHub()
        self.assertEqual(graph.call_args.kwargs["closure"], "闭环状态")
        gh.initialize_closure("i")
        self.assertEqual(graph.call_args.kwargs, dict(p="p", i="i", f="closure", v="open"))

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
               "fieldValueByName": {"name": "已覆盖"}, "closure": {"name": "未闭环"}}
        with patch.object(gh, "graph", side_effect=[page([], True), page([row], False)]):
            self.assertEqual(gh.item({"node_id": "test"}), ("i", "已覆盖", True, "未闭环"))
