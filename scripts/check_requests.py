"""离线校验请求文件。只检查接口约定，不联网，不读取对接方仓库的文件。"""
import argparse
from pathlib import Path

from .common import Problem, check_request, strict_json, valid_id, validate
from .create_issue import issue_payload
from .receive_batch import check_items


def rows(doc):
    """一条 tracking-request，或一个 batch-request 中的全部请求。"""
    if isinstance(doc, dict) and "items" in doc:
        validate("batch-request", doc)
        if not (valid_id(doc["batch_id"]) and doc["batch_id"] == doc["batch_id"].lower()):
            raise Problem("批次标识无效")
        return check_items(doc)
    validate("tracking-request", doc)
    return [doc]


def check(path):
    found = rows(strict_json(Path(path).read_text("utf-8-sig")))
    for row in found:
        check_request(row)
        issue_payload(row)
    return len(found)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args(argv)
    try:
        total = sum(check(path) for path in args.files)
    except Problem as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, UnicodeError):
        raise SystemExit("请求文件无法读取") from None
    print("通过", total, "条请求")


if __name__ == "__main__":
    main()
