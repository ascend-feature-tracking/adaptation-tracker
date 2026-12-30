"""No network or live issue data. Exercise both automatic and manual templates."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from scripts import export_records as records
from scripts.common import CONFIG, ROOT, Problem
from scripts.create_issue import issue_payload

A = "vllm-project/vllm#42"
B = "sgl-project/sglang#42"
T0 = "2025-01-01T00:00:00Z"
T1 = "2025-01-02T00:00:00Z"
T2 = "2025-01-03T00:00:00Z"
T3 = "2025-01-04T00:00:00Z"
T4 = "2025-01-05T00:00:00Z"
EMPTY = dict(schema_version=1, generated_at=T0, items={}, revoked_keys=[])
NOTE = ("**实际适配方案**\n复用接口。\n\n**验收清单**\n- [x] 核对范围\n- [ ] 实测\n\n"
        "**关联的 Ascend 适配 PR**\n[PR](https://github.com/vllm-project/vllm-ascend/pull/42)\n\n"
        "**阻塞及依赖**\n目标设备尚待验证。")


def issue(key=A, text=NOTE, number=1, tracking_status="适配中"):
    body = f"<!-- adaptation-tracker:v1 {key} -->\n## 雷达快照\n原始建议\n## 适配处理记录\n### 实际适配记录\n{text}\n"
    return dict(number=number, body=body, id=number, tracking_status=tracking_status)


class RecordTests(unittest.TestCase):
    def setUp(self):
        output = io.StringIO()
        ctx = redirect_stdout(output)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.output = output
        self.actor = CONFIG["record_operator_ids"][0]
        self.event = dict(sender=dict(id=self.actor, type="User"), repository={"full_name": CONFIG["tracker"]},
                          inputs={"action": "preview", "keys": "all"})
        self.env = dict(GITHUB_REPOSITORY=CONFIG["tracker"], GITHUB_ACTOR_ID=str(self.actor),
                        GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1")

    def test_extract_scope_and_placeholders(self):
        req = json.loads((ROOT / "examples/tracking-request.json").read_text("utf8"))
        self.assertFalse(records.extract(issue_payload(req)["body"]))
        for text in ("", "_No response_", "待补充（方案、关联 Ascend PR、验收证据、阻塞与计划）"):
            self.assertFalse(records.extract(issue(text=text)["body"]))
        manual = f"### 唯一追踪标识\n\n{B}\n### 实际适配记录\n\n{NOTE}\n### 其余字段\n内部信息"
        result = records.export(EMPTY, [issue(), dict(body=manual.replace("\n", "\r\n"), number=3,
                                                     tracking_status="适配中")],
                                "sync", None, T1)
        self.assertEqual(set(result["items"]), {A, B})
        for item in result["items"].values():
            self.assertEqual(item, dict(markdown=NOTE, status="适配中", updated_at=T1))
        with self.assertRaises(Problem):
            records.extract(manual + "\n### 实际适配记录\n重复")
        with self.assertRaises(Problem):
            records.export(EMPTY, [issue(), issue(number=2)], "sync", None, T1)

    def test_record_format_allows_links_and_internal_words(self):
        for text in ("负责人 某人", "排期未定", "内部记录", "@user", "secret=demo", "<script>alert(1)</script>",
                     "![图](https://example.org/x.png)", "http://example.org", "[x](javascript:alert)",
                     "https://github.com/ascend-feature-tracking/adaptation-tracker/issues/1",
                     "https://github.com/vllm-project/vllm/blob/main/../../file",
                     "https://github.com/vllm-project/vllm/pull/1?query=private"):
            with self.subTest(text=text[:20]):
                row = issue(text=text)
                self.assertIsNone(records.publication_problem(text))
                result = records.export(EMPTY, [row], "sync", {A}, T1)
                self.assertEqual(result["items"][A]["markdown"], text)
        marker = "不得出现在日志中的正文"
        records.export(EMPTY, [issue(text=marker)], "sync", {A}, T1)
        self.assertNotIn(marker, self.output.getvalue())

    def test_record_format_rejects_invalid_text(self):
        for text in ("", " ", NOTE + " "):
            self.assertIsNotNone(records.publication_problem(text))
        for text in ("文" * 16001, "正文\x00附加"):
            with self.subTest(text=repr(text[:20])):
                row = issue(text=text)
                self.assertIsNotNone(records.publication_problem(text))
                result = records.export(EMPTY, [row], "sync", None, T1)
                self.assertEqual(result["items"][A],
                                 dict(markdown="", status="适配中", updated_at=T1))
                with self.assertRaises(Problem):
                    records.export(EMPTY, [row], "sync", {A}, T1)

    def test_idempotence_withdrawal_and_targeted_republication(self):
        published = records.export(EMPTY, [issue()], "sync", None, T1)
        for rows in ([], [issue()], [issue(text="待补充")], [issue(text="_No response_")]):
            self.assertEqual(records.export(published, rows, "sync", None, T2), published)
        with self.assertRaises(Problem):
            records.export(published, [issue(text="新内容")], "sync", None, T0)
        withdrawn = records.export(published, [], "withdraw", {A}, T2)
        self.assertEqual(withdrawn["items"], {})
        self.assertEqual(withdrawn["revoked_keys"], [A])
        self.assertEqual(records.export(withdrawn, [issue()], "sync", None, T3), withdrawn)
        restored = records.export(withdrawn, [issue()], "sync", {A}, T3)
        self.assertEqual(restored["items"][A]["updated_at"], T3)
        self.assertFalse(restored["revoked_keys"])
        with self.assertRaises(Problem):
            records.checked(restored | {"revoked_keys": [A]})

    def test_project_status_is_saved_and_refreshes_without_content_change(self):
        published = records.export(EMPTY, [issue(tracking_status="待适配")], "sync", None, T1)
        self.assertEqual(published["items"][A],
                         dict(markdown=NOTE, status="待适配", updated_at=T1))
        self.assertEqual(records.export(published, [issue(tracking_status="待适配")],
                                        "sync", None, T2), published)
        for targets in (None, {A}):
            with self.subTest(targets=targets):
                refreshed = records.export(published, [issue(tracking_status="适配中")],
                                           "sync", targets, T2)
                self.assertEqual(refreshed["items"][A],
                                 dict(markdown=NOTE, status="适配中", updated_at=T2))
        with self.assertRaises(Problem):
            records.export(published, [issue(tracking_status="适配中")], "sync", {A}, T0)
        for status in (None, "", " 适配中", "适配中\n其它", "状" * 101):
            with self.subTest(status=status):
                with self.assertRaises(Problem):
                    records.export(EMPTY, [issue(tracking_status=status)],
                                   "sync", {A}, T1)
        broken = json.loads(json.dumps(published))
        del broken["items"][A]["status"]
        with self.assertRaises(Problem):
            records.checked(broken)

    def test_split_statuses_sync_legacy_records_without_changing_markdown(self):
        old = records.export(EMPTY, [issue(tracking_status="暂缓追踪")], "sync", None, T1)
        for status in ("待前置", "不在本项目修改", "待进一步分析"):
            with self.subTest(status=status):
                row = issue(tracking_status=status)
                refreshed = records.export(old, [row], "sync", None, T2)
                self.assertEqual(refreshed["schema_version"], 1)
                self.assertEqual(refreshed["items"][A],
                                 dict(markdown=NOTE, status=status, updated_at=T2))
                self.assertEqual(refreshed["revoked_keys"], [])
                self.assertEqual(records.export(refreshed, [row], "sync", None, T3), refreshed)

    def test_authorization_and_workflow(self):
        self.assertEqual(records.authorize(self.event, self.env), ("preview", None))
        self.event["inputs"] = {"action": "sync", "keys": f"{A}, {B}"}
        self.assertEqual(records.authorize(self.event, self.env), ("sync", {A, B}))
        self.event["inputs"] = {"action": "sync", "keys": A}
        self.assertEqual(records.authorize(self.event, self.env), ("sync", {A}))
        for old_action in ("publish", "refresh"):
            with self.subTest(old_action=old_action), self.assertRaises(Problem):
                records.authorize(self.event | dict(inputs=dict(action=old_action, keys=A)), self.env)
            with self.assertRaises(Problem):
                records.export(EMPTY, [issue()], old_action, None, T1)
        schedule_env = self.env | dict(GITHUB_EVENT_NAME="schedule")
        self.assertEqual(records.authorize({"repository": self.event["repository"]}, schedule_env),
                         ("sync", None))
        for env in (dict(GITHUB_ACTOR_ID="1"), dict(GITHUB_RUN_ATTEMPT="2"),
                    dict(GITHUB_REF="refs/heads/other"), dict(GITHUB_EVENT_NAME="issue_comment")):
            with self.assertRaises(Problem):
                records.authorize(self.event, self.env | env)
        for keys in ("all", "foo/bar#1", "sgl-project/sglang#01", "sgl-project/sglang#9999999999"):
            with self.assertRaises(Problem):
                records.authorize(self.event | dict(inputs=dict(action="withdraw", keys=keys)), self.env)
        workflow = yaml.load((ROOT / ".github/workflows/export-records.yml").read_text("utf8"), Loader=yaml.BaseLoader)
        self.assertEqual(set(workflow["on"]), {"schedule", "workflow_dispatch"})
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "27 15 * * 1"}])
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["action"]["options"],
                         ["preview", "sync", "withdraw"])
        for actor in CONFIG["record_operator_ids"]:
            self.assertIn(f"sender.id == {actor}", workflow["jobs"]["sync"]["if"])
        self.assertIn("github.event_name == 'schedule'", workflow["jobs"]["sync"]["if"])
        self.assertEqual(workflow["permissions"], dict(contents="write"))
        steps = workflow["jobs"]["sync"]["steps"]
        app = next(step for step in steps if step.get("id") == "app")
        self.assertEqual(app["with"]["permission-issues"], "read")
        self.assertEqual(app["with"]["permission-organization-projects"], "read")
        extract = next(step for step in steps if step.get("name") == "核验授权并提取技术记录")
        self.assertEqual(extract["env"]["TRACKER_TOKEN"], "${{ steps.app.outputs.token }}")
        self.assertEqual(workflow["on"]["workflow_dispatch"]["inputs"]["action"]["default"], "preview")

    def test_sync_adds_unpublished_and_updates_existing_records(self):
        old = records.export(EMPTY, [issue(tracking_status="待适配")], "sync", None, T1)
        updated = issue(text="新增技术记录", tracking_status="适配中")
        unpublished = issue(key=B, text="尚未发布的记录", number=2, tracking_status="适配中")
        new = records.export(old, [updated, unpublished], "sync", None, T2)
        self.assertEqual(set(new["items"]), {A, B})
        self.assertEqual(new["items"][A],
                         dict(markdown="新增技术记录", status="适配中", updated_at=T2))
        self.assertEqual(new["items"][B],
                         dict(markdown="尚未发布的记录", status="适配中", updated_at=T2))
        targeted = records.export(old, [unpublished], "sync", {B}, T2)
        self.assertEqual(set(targeted["items"]), {A, B})
        self.assertEqual(targeted["items"][A], old["items"][A])
        revoked = records.export(old, [], "withdraw", {A}, T2)
        self.assertEqual(records.export(revoked, [issue()], "sync", None, T3), revoked)
        mixed = records.export(revoked, [issue(), unpublished], "sync", None, T3)
        self.assertEqual(set(mixed["items"]), {B})
        self.assertEqual(mixed["revoked_keys"], [A])
        status_only = records.export(old, [issue(text="待补充", tracking_status="适配中")],
                                     "sync", None, T2)
        self.assertEqual(status_only["items"][A],
                         dict(markdown=NOTE, status="适配中", updated_at=T2))

    def test_sync_includes_issues_without_valid_records(self):
        old = records.export(EMPTY, [issue(tracking_status="待适配")], "sync", None, T1)
        emptied = issue(text="待补充", tracking_status="适配中")
        retained = records.export(old, [emptied], "sync", None, T2)
        self.assertEqual(retained["items"][A],
                         dict(markdown=NOTE, status="适配中", updated_at=T2))

        unrecorded = issue(key=B, text="_No response_", number=2, tracking_status="评估中")
        result = records.export(retained, [emptied, unrecorded], "sync", None, T3)
        self.assertEqual(result["items"][A], retained["items"][A])
        self.assertEqual(result["items"][B],
                         dict(markdown="", status="评估中", updated_at=T3))
        self.assertEqual(records.export(result, [emptied, unrecorded], "sync", None, T3), result)

        broken = issue(key=B, text=NOTE + "\n### 实际适配记录\n重复", number=2, tracking_status="不适配")
        result = records.export(result, [emptied, broken], "sync", None, T4)
        self.assertEqual(result["items"][B],
                         dict(markdown="", status="不适配", updated_at=T4))

    def test_preview_never_writes_and_withdrawal_needs_no_issue_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, event_file = Path(tmp) / "snapshot", Path(tmp) / "event"
            path.write_text(json.dumps(EMPTY), "utf8")
            self.env.update(GITHUB_EVENT_PATH=str(event_file), TRACKER_TOKEN="fake")
            gh = Mock()
            gh.item.return_value = ("item", "适配中", False, "未闭环")
            with patch.dict(os.environ, self.env), patch.object(records, "RECORDS", path), \
                    patch.object(records, "list_issues", return_value=[issue()]) as query, \
                    patch.object(records, "GitHub", return_value=gh), \
                    patch.object(records, "now", side_effect=[T1, T2, T3]):
                for mode, expected in (("preview", False), ("sync", True), ("withdraw", False)):
                    self.event["inputs"].update(action=mode, keys=A)
                    event_file.write_text(json.dumps(self.event), "utf8")
                    records.run()
                    self.assertEqual(A in json.loads(path.read_text("utf8"))["items"], expected)
                self.assertEqual(query.call_count, 2)
                self.assertEqual(gh.item.call_count, 2)
