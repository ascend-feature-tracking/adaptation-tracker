import copy
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from scripts.verify_access import verify
from scripts.common import Problem

import yaml

from scripts.common import CONFIG, ROOT, validate
from tests.simulate import Memory
from scripts.create_issue import issue_payload, tracking_key
from scripts.export_closed import (Decision, apply_decision, closed_keys, new_decisions,
                                   refresh, run, snapshot)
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
        for name in ["tracking-request", "tracking-receipt", "closed-results", "adaptation-records"]:
            validate(name, example(name))
        paths = list((ROOT / ".github").rglob("*.yml"))
        self.assertEqual(len(paths), 7)
        for path in paths:
            doc = yaml.load(path.read_text("utf-8"), Loader=yaml.BaseLoader)
            if path.parent.name == "workflows":
                self.assertIn("on", doc)
                if path.stem != "test":
                    self.assertEqual(doc["concurrency"], {"group": "tracker-operations", "queue": "max"})
            else:
                self.assertEqual(len([x for x in doc["body"] if "id" in x]), 10)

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
        # 历史状态仍不代表闭环；无需在线上 Project 保留这些旧选项。
        for name in "待评估 评估中 待适配 适配中 验证中 待合入 待前置 不在本项目修改 待进一步分析 待分析 暂缓追踪 暂不追踪".split():
            self.gh.items[1] = name
            self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"], {})
        self.gh.items.clear()
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        self.assertEqual(self.send()["result"], "existing")
        self.gh.rows.append(copy.deepcopy(self.gh.rows[0]))
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        self.assertEqual(self.send()["result"], "failed")

    def comment(self, body="/闭环", actor=83869254, at=WHEN, number=1, ident=1):
        return dict(id=ident, body=body, user=dict(id=actor, type="User"), created_at=at,
                    issue_url=f"https://api.github.com/repos/{CONFIG['tracker']}/issues/{number}")

    def test_weekly_manual_triggers_and_comment_allowlist(self):
        self.send()
        workflow = yaml.load((ROOT / ".github/workflows/export-closed.yml").read_text("utf8"),
                             Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"schedule", "workflow_dispatch"})
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "17 15 * * 1"}])
        job = workflow["jobs"]["run"]
        steps = [st.get("run", "") for st in job["steps"]]
        self.assertIn("python -m scripts.export_closed --refresh", steps)
        self.assertIn("git push origin HEAD:main", steps[-2])
        self.assertTrue(steps[-1].endswith("--sync"))
        issue_ids = {1: (self.key, "1")}
        self.gh.comment_rows = [
            self.comment(body="/撤销闭环", at="2024-01-01T00:00:00Z", ident=0),
            self.comment(ident=1),
            self.comment(body="/撤销闭环", actor=123, at="2025-12-01T09:05:00+08:00", ident=2),
            self.comment(body=" /闭环", at="2025-12-01T09:10:00+08:00", ident=3),
            self.comment(body="/撤销闭环", at="2025-12-01T09:15:00+08:00", ident=4),
            self.comment(at="2025-12-01T09:20:00+08:00", ident=5),
        ]
        decisions = new_decisions(self.gh, EMPTY, issue_ids)
        self.assertEqual([item.value for item in decisions], ["已闭环", "未闭环", "已闭环"])
        self.assertEqual([item.at for item in decisions],
                         ["2025-12-01T09:00:00+08:00", "2025-12-01T09:15:00+08:00",
                          "2025-12-01T09:20:00+08:00"])

    def test_refresh_run_and_project_sync(self):
        self.send()
        first = "2025-12-02T09:00:00+08:00"
        closed_at = "2025-12-02T10:00:00+08:00"
        later = "2025-12-02T11:00:00+08:00"
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "closed-results.json"
            state.write_text(json.dumps(EMPTY), encoding="utf8")
            with patch("scripts.export_closed.CLOSED", state), \
                    patch("scripts.export_closed.GitHub", return_value=self.gh):
                self.gh.comment_rows = [self.comment(actor=123)]
                with patch("scripts.export_closed.now", return_value=first):
                    run(write=True)
                self.assertEqual(json.loads(state.read_text("utf8")), dict(
                    schema_version=1, generated_at=first, revoked_keys=[],
                    items={self.key: dict(status="适配中", updated_at=EMPTY["generated_at"])}))
                self.gh.comment_rows = [self.comment(at=closed_at)]
                self.gh.comment_rows.append(self.comment(body="/撤销闭环", actor=123,
                                                         at=closed_at, ident=2))
                with patch("scripts.export_closed.now", return_value=later):
                    run(write=True)
                self.assertEqual(self.gh.closures[1], "未闭环")
                published = state.read_bytes()
                document = json.loads(published)
                self.assertEqual(document["generated_at"], later)
                self.assertEqual(document["items"][self.key], dict(
                    status="已闭环", closed_at=closed_at, updated_at=closed_at))
                with patch("scripts.export_closed.now", return_value=later):
                    run(write=True)
                self.assertEqual(state.read_bytes(), published)
                run(sync=True)
                self.assertEqual(self.gh.closures[1], "已闭环")
                self.assertEqual(state.read_bytes(), published)

    def test_closed_status_defaults_and_validation(self):
        validate("closed-results", example("closed-results"))
        self.assertEqual(example("closed-results")["items"]["sgl-project/sglang#51065"],
                         dict(status="适配中", updated_at="2026-12-11T09:00:00+08:00"))
        base = dict(EMPTY, generated_at=WHEN)
        for item in (dict(status="适配中", closed_at=WHEN, updated_at=WHEN),
                     dict(status="已闭环", closed_at=WHEN, updated_at=WHEN, reason="private"),
                     dict(status="未闭环", updated_at=WHEN),
                     dict(status="适配中")):
            with self.subTest(item=item):
                data = copy.deepcopy(base)
                data["items"][self.key] = item
                with self.assertRaises(Problem):
                    validate("closed-results", data)
        data = copy.deepcopy(base)
        data["items"][self.key] = dict(status="适配中", updated_at=WHEN)
        validate("closed-results", data)
        data["items"][self.key]["updated_at"] = "2025-12-02T09:00:00+08:00"
        with self.assertRaises(Problem):
            validate("closed-results", data)

    def test_refresh_revoke_and_reclose_use_adapting_default(self):
        self.send()
        close_at = "2025-12-02T09:00:00+08:00"
        revoke_at = "2025-12-02T10:00:00+08:00"
        reclose_at = "2025-12-02T11:00:00+08:00"
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "closed-results.json"
            state.write_text(json.dumps(EMPTY), encoding="utf8")
            with patch("scripts.export_closed.CLOSED", state), \
                    patch("scripts.export_closed.GitHub", return_value=self.gh):
                self.gh.comment_rows = [self.comment(at=close_at)]
                with patch("scripts.export_closed.now", return_value=close_at):
                    run(write=True)
                document = json.loads(state.read_text("utf8"))
                self.assertEqual(document["items"][self.key], dict(
                    status="已闭环", closed_at=close_at, updated_at=close_at))
                self.gh.comment_rows = [
                    self.comment(body="/撤销闭环", at=revoke_at, ident=2)]
                with patch("scripts.export_closed.now", return_value=revoke_at):
                    run(write=True)
                document = json.loads(state.read_text("utf8"))
                self.assertNotIn(self.key, document["items"])
                self.assertEqual(document["revoked_keys"], [self.key])
                self.gh.comment_rows = [self.comment(at=reclose_at, ident=3)]
                with patch("scripts.export_closed.now", return_value=reclose_at):
                    run(write=True)
                document = json.loads(state.read_text("utf8"))
                self.assertEqual(document["revoked_keys"], [])
                self.assertEqual(document["items"][self.key], dict(
                    status="已闭环", closed_at=reclose_at, updated_at=reclose_at))

    def test_apply_decision_uses_adapting_default(self):
        key = self.key
        items = {key: dict(status="适配中", updated_at=WHEN)}
        revoked = set()
        apply_decision(items, revoked, Decision(key, "1", "已闭环"), WHEN)
        self.assertEqual(items[key], dict(status="已闭环", closed_at=WHEN, updated_at=WHEN))
        self.assertEqual(revoked, set())
        apply_decision(items, revoked,
                       Decision(key, "1", "已闭环", "2025-12-02T09:00:00+08:00"), WHEN)
        self.assertEqual(items[key], dict(status="已闭环", closed_at=WHEN, updated_at=WHEN))
        apply_decision(items, revoked, Decision(key, "1", "未闭环"), WHEN)
        self.assertNotIn(key, items)
        self.assertEqual(revoked, {key})
        apply_decision(items, revoked,
                       Decision(key, "1", "已闭环", "2025-12-03T09:00:00+08:00"), WHEN)
        self.assertEqual(items[key], dict(
            status="已闭环", closed_at="2025-12-03T09:00:00+08:00",
            updated_at="2025-12-03T09:00:00+08:00"))
        self.assertEqual(revoked, set())
        adapting = {key: dict(status="适配中", updated_at=WHEN)}
        apply_decision(adapting, revoked, Decision(key, "1", "未闭环"), WHEN)
        self.assertEqual(adapting, {key: dict(status="适配中", updated_at=WHEN)})
        self.assertEqual(revoked, set())
        self.assertEqual(closed_keys(adapting), set())

    def test_closed_keys_exclude_adapting_items(self):
        data = dict(schema_version=1, generated_at=WHEN, revoked_keys=[], items={
            self.key: dict(status="适配中", updated_at=WHEN),
            "vllm-project/vllm#1": dict(status="已闭环", closed_at=WHEN, updated_at=WHEN),
        })
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "closed-results.json"
            state.write_text(json.dumps(data), encoding="utf8")
            with patch("scripts.manage_project.CLOSED", state):
                gh = object.__new__(GitHub)
                self.assertEqual(gh.closed_keys, {"vllm-project/vllm#1"})

    def test_project_edits_cannot_close_or_reopen(self):
        self.send()
        issue = self.gh.rows[0]
        self.assertNotIn("对外闭环结论", issue["body"])
        issue["body"] += "\n内部记录 /闭环"
        issue["state"] = "closed"
        for status in ("已合入", "已覆盖", "不适配", "评估中"):
            self.gh.items[1] = status
            self.gh.closures[1] = "已闭环"
            self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"], {})
            self.assertEqual(self.send()["result"], "existing")
            self.assertEqual(self.gh.closures[1], "未闭环")
        self.gh.items[1] = None
        issue["state"] = "open"
        decision = Decision(self.key, self.gh.rows[0]["node_id"], "已闭环")
        with patch("scripts.export_closed.now", return_value=WHEN):
            state, errors = snapshot(self.gh, EMPTY, decision)
        self.assertFalse(errors)
        self.assertEqual(state["items"], {self.key: dict(
            status="已闭环", closed_at=WHEN, updated_at=WHEN)})
        self.assertEqual(self.gh.closures[1], "未闭环")
        self.gh.closed_keys = {key for key, item in state["items"].items()
                               if item["status"] == "已闭环"}
        for forged in ("未闭环", None):
            self.gh.closures[1] = forged
            self.assertEqual(snapshot(self.gh, state)[0]["items"], state["items"])
            self.assertEqual(self.send()["result"], "closed")
            self.assertEqual(self.gh.closures[1], "已闭环")
            self.assertIsNone(self.gh.items[1])
        self.assertEqual(snapshot(self.gh, state, decision)[0]["items"], state["items"])
        state["items"][self.key]["reason"] = "private"
        with self.assertRaises(Problem):
            validate("closed-results", state)

    def test_sync_revoke_and_reclose(self):
        self.send()
        node_id = self.gh.rows[0]["node_id"]
        close = Decision(self.key, node_id, "已闭环")
        reopen = Decision(self.key, node_id, "未闭环")
        with patch("scripts.export_closed.now", return_value=WHEN):
            state, _ = snapshot(self.gh, EMPTY, close)
        self.gh.set_closure = Mock(wraps=self.gh.set_closure)
        self.assertEqual(snapshot(self.gh, state, sync=True), (state, []))
        snapshot(self.gh, state, sync=True)
        self.gh.set_closure.assert_called_once_with("1", "已闭环")
        self.gh.items[1] = "已合入"
        reopened, errors = snapshot(self.gh, state, reopen)
        self.assertFalse(errors)
        self.assertFalse(reopened["items"])
        self.assertEqual(snapshot(self.gh, reopened)[0]["revoked_keys"], [self.key])
        snapshot(self.gh, reopened, sync=True)
        self.assertEqual(self.gh.closures[1], "未闭环")
        self.assertEqual(self.gh.items[1], "已合入")
        again, errors = snapshot(self.gh, reopened, close)
        self.assertFalse(errors)
        self.assertEqual(again["revoked_keys"], [])
        self.assertNotEqual(again["items"][self.key]["closed_at"], WHEN)
        self.gh.rows[0]["node_id"] = "changed"
        with self.assertRaises(Problem):
            snapshot(self.gh, again, reopen)
        self.gh.rows.clear()
        self.assertIsNone(snapshot(self.gh, again, sync=True)[0])

    def test_rejects_legacy_snapshot_shape(self):
        self.send()
        for status in ("已合入", "已覆盖", "不适配"):
            with self.subTest(status=status):
                data = copy.deepcopy(EMPTY)
                data["items"][self.key] = dict(
                    status=status, reason="技术原因：目标设备缺少必要指令",
                    closed_at=WHEN, updated_at=WHEN, adaptation_prs=[], evidence=[])
                with self.assertRaises(Problem):
                    snapshot(self.gh, data)
        data = copy.deepcopy(EMPTY)
        data["items"][self.key] = dict(status="已闭环", reason="private",
                                       closed_at=WHEN, updated_at=WHEN)
        with self.assertRaises(Problem):
            snapshot(self.gh, data)
        data = copy.deepcopy(EMPTY)
        del data["revoked_keys"]
        with self.assertRaises(Problem):
            snapshot(self.gh, data)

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
        with self.assertRaises(Problem):
            GitHub()
        project["closure"]["id"] = CONFIG["closure_field_id"]
        gh = GitHub()
        self.assertEqual(graph.call_args.kwargs["closure"], "闭环状态")
        gh.set_closure("i", "未闭环")
        self.assertEqual(graph.call_args.kwargs, dict(p="p", i="i", f=CONFIG["closure_field_id"], v="open"))

    @patch.dict("os.environ", TRACKER_TOKEN="test", GITHUB_REPOSITORY=CONFIG["tracker"])
    @patch.object(GitHub, "graph")
    def test_public_project_is_allowed(self, graph):
        graph.return_value = {"organization": {"projectV2": dict(
            id="p", closed=False, public=True,
            field=dict(id="progress", options=[dict(name="评估中", id="initial")]),
            closure=dict(id=CONFIG["closure_field_id"], options=[
                dict(name="未闭环", id="open"), dict(name="已闭环", id="closed")]))}}
        self.assertEqual(GitHub().project, "p")

    def test_rest_and_graph_pagination(self):
        gh = object.__new__(GitHub)
        gh.repo, gh.project, gh.token = CONFIG["tracker"], "p", None
        with patch("scripts.manage_project.api", side_effect=[
                [{"number": i} for i in range(100)], [{"pull_request": {}}, {"number": 101}]]) as call:
            self.assertEqual(len(list(gh.issues())), 101)
            self.assertIn("state=all", call.call_args.args[0])
        with patch("scripts.manage_project.api", side_effect=[
                [{"id": i} for i in range(100)], [{"id": 101}]]) as call:
            self.assertEqual(len(list(gh.comments("2025-01-01T00:00:00+08:00"))), 101)
            self.assertIn("since=2025-01-01T00%3A00%3A00%2B08%3A00", call.call_args.args[0])
        def page(nodes, more):
            return {"node": {"projectItems": {"nodes": nodes, "pageInfo": {
                "hasNextPage": more, "endCursor": "c"}}}}
        row = {"id": "i", "project": {"id": "p"}, "isArchived": True,
               "fieldValueByName": {"name": "已覆盖"}, "closure": {"name": "未闭环"}}
        with patch.object(gh, "graph", side_effect=[page([], True), page([row], False)]):
            self.assertEqual(gh.item({"node_id": "test"}), ("i", "已覆盖", True, "未闭环"))
