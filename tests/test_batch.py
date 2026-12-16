import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import yaml

from scripts import check_requests
from scripts.common import Problem, ROOT, check_request, validate
from scripts.manage_project import RateLimited
from scripts.receive_batch import decode, process_batch
from tests.simulate import Memory
from tests.test_tracker import example


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.doc = example("batch-request")
        self.sha = "a" * 40
        self.gh = Memory()

    def decode(self):
        return decode(json.dumps(self.doc).encode(), self.doc["batch_id"], self.sha,
                      str(len(self.doc["items"])))

    def send(self):
        return process_batch(self.decode(), self.sha, lambda: self.gh)["items"]

    def extend(self, count):
        for n in range(1, count):
            row = deepcopy(self.doc["items"][0])
            row.update(request_id=str(uuid4()), tracking_key=f"vllm-project/vllm#{n}")
            row["source"].update(number=n, url=f"https://github.com/vllm-project/vllm/pull/{n}")
            self.doc["items"].append(row)

    def test_hundred_then_replay(self):
        self.extend(100)
        self.gh.issues = Mock(wraps=self.gh.issues)
        self.assertEqual([r["result"] for r in self.send()], ["created"] * 100)
        self.gh.issues.assert_called_once()
        self.assertEqual([r["result"] for r in self.send()], ["existing"] * 100)
        self.assertEqual(len(self.gh.rows), 100)

    def test_invalid_envelope_before_writes(self):
        raw = json.dumps(self.doc).encode()
        for args in [(str(uuid4()), self.sha, "1"), (self.doc["batch_id"], self.sha, "2"),
                     (self.doc["batch_id"], "main", "1"), ("../main", self.sha, "1")]:
            with self.assertRaises(Problem):
                decode(raw, *args)
        self.extend(2)
        for field in ["tracking_key", "request_id"]:
            old = self.doc["items"][1][field]
            self.doc["items"][1][field] = self.doc["items"][0][field]
            with self.assertRaises(Problem):
                self.send()
            self.doc["items"][1][field] = old
        self.assertFalse(self.gh.rows)

    def test_failed_row_isolated_and_partial_issue_repaired(self):
        self.extend(3)
        self.doc["items"][1]["source"]["url"] = "invalid"
        self.assertEqual([r["result"] for r in self.send()], ["created", "failed", "created"])
        self.gh.items.pop(1)
        self.gh.fail = "add"
        self.assertEqual(self.send()[0]["result"], "failed")
        self.gh.fail = None
        self.assertEqual(self.send()[0]["result"], "existing")
        self.assertEqual(len(self.gh.rows), 2)

    def test_mixed_closures_ignore_board_edits(self):
        self.extend(2)
        self.assertEqual([row["result"] for row in self.send()], ["created", "created"])
        self.gh.closed_keys.add(self.doc["items"][0]["tracking_key"])
        self.gh.closures[2] = "已闭环"
        self.gh.items[2] = "已覆盖"
        self.assertEqual([row["result"] for row in self.send()], ["closed", "existing"])

    def test_limit_stops_writes(self):
        self.extend(3)
        self.gh.create = Mock(side_effect=RateLimited("限流"))
        self.assertEqual([r["result"] for r in self.send()], ["failed"] * 3)
        self.gh.create.assert_called_once()

    def test_negative_scores_only_for_supported_grades(self):
        row = self.doc["items"][0]
        for grade in ("负收益", "无直接收益", "待验证", None):
            row["analysis"] = {"adaptation_priority": {"score": -7}}
            if grade:
                row["analysis"]["performance"] = {"grade": grade}
            if grade in ("负收益", "无直接收益"):
                check_request(row)
                row["analysis"]["adaptation_priority"]["score"] = -7.01
            with self.assertRaises(Problem):
                check_request(row)

    def test_workflow_and_example(self):
        validate("batch-receipt", example("batch-receipt"))
        def workflow(name):
            path = ROOT / ".github/workflows" / (name + ".yml")
            return yaml.load(path.read_text("utf8"), Loader=yaml.BaseLoader)
        flow = workflow("receive-batch")
        self.assertEqual(set(flow["on"]), {"workflow_dispatch"})
        self.assertIn("refs/heads/main", flow["jobs"]["run"]["if"])
        self.assertIn("inbox", workflow("test")["on"]["push"]["branches-ignore"])


class RequestFileTests(unittest.TestCase):
    def setUp(self):
        self.single = example("tracking-request")
        self.doc = example("batch-request")

    def check(self, doc):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            return check_requests.check(path)

    def test_examples_and_larger_batch_pass(self):
        self.assertEqual(check_requests.check(ROOT / "examples/tracking-request.json"), 1)
        self.assertEqual(check_requests.check(ROOT / "examples/batch-request.json"), 1)
        row = deepcopy(self.doc["items"][0])
        row.update(request_id=str(uuid4()), tracking_key="sgl-project/sglang#51065")
        row["source"].update(repo="sgl-project/sglang", number=51065,
                             url="https://github.com/sgl-project/sglang/pull/51065")
        self.assertEqual(self.check(dict(self.doc, items=self.doc["items"] + [row])), 2)

    def test_rejects_what_the_receiver_rejects(self):
        for change in [dict(tracking_key="sgl-project/sglang#1"), dict(owner="private"),
                       dict(source=dict(self.single["source"], url="https://malicious.invalid"))]:
            with self.assertRaises(Problem):
                self.check(self.single | change)
        for change in [dict(batch_id="613CB6A3-fc06-46b8-a73e-2cc4bb7f0d83"), dict(items=[]),
                       dict(items=self.doc["items"] * 2), dict(extra=True)]:
            with self.assertRaises(Problem):
                self.check(self.doc | change)
        self.assertEqual(self.check(self.doc), 1)

    def test_command_line_totals_and_unreadable_file(self):
        files = [str(ROOT / "examples/tracking-request.json"), str(ROOT / "examples/batch-request.json")]
        with redirect_stdout(io.StringIO()) as out:
            check_requests.main(files)
        self.assertEqual(out.getvalue().strip(), "通过 2 条请求")
        with self.assertRaises(SystemExit):
            check_requests.main([str(ROOT / "examples/missing.json")])
