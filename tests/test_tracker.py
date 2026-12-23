import copy
import json
import re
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
from scripts.export_closed import authorize, run, snapshot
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
        for name in "待评估 评估中 待适配 适配中 验证中 待合入 暂缓追踪 暂不追踪".split():
            self.gh.items[1] = name
            self.assertEqual(snapshot(self.gh, EMPTY)[0]["items"], {})
        self.gh.items.clear()
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        self.assertEqual(self.send()["result"], "existing")
        self.gh.rows.append(copy.deepcopy(self.gh.rows[0]))
        self.assertTrue(snapshot(self.gh, EMPTY)[1])
        self.assertEqual(self.send()["result"], "failed")

    def command(self, body="/闭环", actor=83869254):
        user = dict(id=actor, type="User")
        env = dict(GITHUB_EVENT_NAME="issue_comment", GITHUB_REF="refs/heads/main",
                   GITHUB_REPOSITORY=CONFIG["tracker"], GITHUB_RUN_ATTEMPT="1",
                   GITHUB_ACTOR_ID=str(actor))
        event = dict(sender=user, comment=dict(user=user.copy(), body=body),
                     action="created", repository=dict(full_name=CONFIG["tracker"]),
                     issue=copy.deepcopy(self.gh.rows[0]))
        return event, env

    def test_operator_allowlist_and_workflow(self):
        self.send()
        workflow = yaml.safe_load((ROOT / ".github/workflows/export-closed.yml").read_text("utf8"))
        job = workflow["jobs"]["run"]
        ids = [int(x) for x in re.findall(r"github.event.sender.id == ([0-9]+)", job["if"])]
        self.assertEqual(set(ids), {83869254, 68759498})
        self.assertEqual(set(CONFIG["closure_operator_ids"]), set(ids))
        steps = [st.get("run", "") for st in job["steps"]]
        self.assertIn("git push origin HEAD:main", steps[-2])
        self.assertTrue(steps[-1].endswith("--sync"))
        for uid in ids:
            for text, value in [("/闭环", "已闭环"), ("/撤销闭环", "未闭环")]:
                self.assertEqual(authorize(*self.command(text, uid)).value, value)
        for text in ("/闭环", "/撤销闭环"):
            with self.assertRaises(Problem):
                authorize(*self.command(text, 123))
        for text in (" /闭环", "/闭环 附言", "/闭环\n/撤销闭环", "已闭环"):
            with self.assertRaises(Problem):
                authorize(*self.command(text))
        for change in [dict(GITHUB_REF="refs/heads/other"), dict(GITHUB_RUN_ATTEMPT="2"),
                       dict(GITHUB_EVENT_NAME="workflow_dispatch"), dict(GITHUB_ACTOR_ID="123"),
                       dict(GITHUB_REPOSITORY="other/repo")]:
            event, env = self.command()
            with self.assertRaises(Problem):
                authorize(event, env | change)
        event, env = self.command()
        for change in [dict(action="edited"), dict(action="deleted"),
                       dict(repository=dict(full_name="other/repo")),
                       dict(issue=event["issue"] | dict(pull_request={})),
                       dict(comment=dict(body="/闭环", user=dict(id=123, type="User"))),
                       dict(issue=dict(body="no marker", node_id="1"))]:
            with self.assertRaises(Problem):
                authorize(event | change, env)

    def test_workflow_event_file_and_sync(self):
        self.send()
        event, env = self.command()
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "closed-results.json"
            state.write_text(json.dumps(EMPTY), encoding="utf8")
            payload = Path(d) / "event.json"
            payload.write_text(json.dumps(event), encoding="utf8")
            env["GITHUB_EVENT_PATH"] = str(payload)
            with patch("scripts.export_closed.CLOSED", state), \
                    patch("scripts.export_closed.GitHub", return_value=self.gh), \
                    patch.dict("os.environ", env):
                run(write=True)
                self.assertEqual(self.gh.closures[1], "未闭环")
                published = state.read_bytes()
                self.assertIn(self.key, json.loads(published)["items"])
                run(sync=True)
                self.assertEqual(self.gh.closures[1], "已闭环")
                self.assertEqual(state.read_bytes(), published)
                denied, denied_env = self.command("/撤销闭环", 123)
                payload.write_text(json.dumps(denied), encoding="utf8")
                with patch.dict("os.environ", denied_env), self.assertRaises(SystemExit):
                    run(write=True)
                self.assertEqual(state.read_bytes(), published)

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
        decision = authorize(*self.command())
        with patch("scripts.export_closed.now", return_value=WHEN):
            state, errors = snapshot(self.gh, EMPTY, decision)
        self.assertFalse(errors)
        self.assertEqual(state["items"], {self.key: dict(
            status="已闭环", closed_at=WHEN, updated_at=WHEN)})
        self.assertEqual(self.gh.closures[1], "未闭环")
        self.gh.closed_keys = set(state["items"])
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
        close = authorize(*self.command())
        reopen = authorize(*self.command("/撤销闭环", 68759498))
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

    def test_preserve_legacy_snapshot(self):
        self.send()
        data = copy.deepcopy(EMPTY)
        data["items"][self.key] = dict(status="不适配", reason="技术原因：目标设备缺少必要指令",
                                       closed_at=WHEN, updated_at=WHEN, adaptation_prs=[], evidence=[])
        self.assertEqual(snapshot(self.gh, data)[0]["items"], data["items"])
        revoke = authorize(*self.command("/撤销闭环"))
        self.assertEqual(snapshot(self.gh, data, revoke)[0]["revoked_keys"], [self.key])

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
