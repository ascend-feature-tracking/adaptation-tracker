"""本地只读对接参考。仅投影约定字段，不发送请求。"""
import argparse
import json
from pathlib import Path
from uuid import uuid4

from .common import check_request
from .create_issue import issue_payload


def project(row, keys):
    return {key: row[key] for key in keys.split() if row.get(key) is not None}


def requests(folder):
    report = json.loads((folder / "analysis.json").read_text("utf-8-sig"))
    capture = json.loads((folder / "capture.json").read_text("utf-8-sig"))
    lookup = {(r["repo"], p["number"]): p for r in capture["repositories"] for p in r["prs"]}
    for row in report["prs"]:
        repo, number = row["repo"], row["number"]
        source = project(lookup[repo, number], "repo number title url merge_sha")
        fields = project(row, "category reason feature_types applicable_models applicable_platforms adaptation_record")
        for key, names in [("adaptation", "grade reason"), ("performance", "grade summary"),
                           ("adaptation_priority", "state score max_score reason")]:
            if isinstance(row.get(key), dict):
                fields[key] = project(row[key], names)
        fields["report_date"] = folder.name
        data = dict(schema_version=1, request_id=str(uuid4()), tracking_key=f"{repo}#{number}",
                    source=source, analysis=fields, baseline=project(report.get("baseline") or {},
                                                                   "ascend_main_sha paired_vllm_sha"))
        check_request(data)
        issue_payload(data)
        yield data


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    print("兼容记录数", sum(1 for _ in requests(args.folder)))
