"""从 inbox 读取静态 JSON。仅 main 上的代码可执行，App 凭证仅传给消费步骤。"""
import base64
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .common import (CONFIG, Problem, check_request, now, save, strict_json,
                     valid_id, valid_key, validate)
from .manage_project import GitHub, RateLimited
from .receive_pr import issue_index, receive

MAX_BYTES = 32 * 1024 * 1024
REMOTE = "https://github.com/" + CONFIG["tracker"] + ".git"


def check_inputs(batch, sha, count):
    if not (valid_id(batch) and batch == batch.lower()
            and re.fullmatch("[0-9a-f]{40}", sha)
            and re.fullmatch("[1-9][0-9]{0,2}", count) and int(count) <= 500):
        raise Problem("批次参数无效")


def read_blob(batch, sha, count, token):
    check_inputs(batch, sha, count)
    auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
    # 在临时裸库中只读对象。无 checkout、无子模块、无数据分支代码执行。
    with tempfile.TemporaryDirectory() as directory:
        def git(*args):
            env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_TERMINAL_PROMPT="0",
                       GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                       GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
            try:
                return subprocess.run(["git", *args], cwd=directory, env=env,
                                      capture_output=True, timeout=90, check=True).stdout
            except (OSError, subprocess.SubprocessError):
                raise Problem("读取 inbox 失败或提交不属于该分支") from None

        git("clone", "--bare", "--filter=blob:none", "--single-branch", "--no-tags",
            "--branch", "inbox", REMOTE, ".")
        git("merge-base", "--is-ancestor", sha, "refs/heads/inbox")
        path = f"requests/{batch}.json"
        entry = git("ls-tree", sha, "--", path)
        if not entry.startswith(b"100644 blob "):
            raise Problem("找不到指定批次普通文件")
        obj = sha + ":" + path
        if int(git("cat-file", "-s", obj)) > MAX_BYTES:
            raise Problem("批次文件过大")
        return git("cat-file", "blob", obj)


def check_items(doc):
    """批次内的请求标识必须有效且不重复。"""
    keys, ids = set(), set()
    for row in doc["items"]:
        key, uid = row.get("tracking_key"), row.get("request_id")
        if not valid_key(key) or not valid_id(uid) or key in keys or uid.lower() in ids:
            raise Problem("请求标识无效或重复")
        keys.add(key)
        ids.add(uid.lower())
    return doc["items"]


def decode(raw, batch, sha, count):
    check_inputs(batch, sha, count)
    if len(raw) > MAX_BYTES:
        raise Problem("批次文件过大")
    doc = validate("batch-request", strict_json(raw.decode("utf-8")))
    if doc["batch_id"] != batch or len(doc["items"]) != int(count):
        raise Problem("批次标识或数量不匹配")
    check_items(doc)
    return doc


def process_batch(doc, sha, factory=GitHub):
    deadline = time.monotonic() + 25 * 60
    gh = factory()
    index = issue_index(gh)
    results = []
    stop = None
    for row in doc["items"]:
        receipt = dict(schema_version=1, request_id=row["request_id"],
                       tracking_key=row["tracking_key"], submitted_at=now(), result="failed")
        try:
            if stop or time.monotonic() >= deadline:
                raise Problem(stop or "接近运行时限，未处理，请重试")
            check_request(row)
            receipt["result"] = receive(gh, row, index)
        except RateLimited as exc:
            stop = receipt["error"] = str(exc)
        except Problem as exc:
            receipt["error"] = str(exc)
        except Exception:
            receipt["error"] = "处理异常，请检查配置和 GitHub 服务后重试"
        results.append(validate("tracking-receipt", receipt))
        if len(results) % 10 == 0:
            print(f"已处理 {len(results)}/{len(doc['items'])}", flush=True)
    return validate("batch-receipt", dict(schema_version=1, batch_id=doc["batch_id"],
                                          commit_sha=sha, items=results))


def main():
    args = (os.environ["BATCH_ID"], os.environ["COMMIT_SHA"], os.environ["EXPECTED_COUNT"])
    path = Path(os.environ["RUNNER_TEMP"]) / "inbox-request.json"
    if sys.argv[1] == "fetch":
        raw = read_blob(*args, os.environ["INBOX_TOKEN"])
        decode(raw, *args)
        path.write_bytes(raw)
        return
    doc = decode(path.read_bytes(), *args)
    if sys.argv[1] == "simulate":
        from tests.simulate import Memory
        result = process_batch(doc, args[1], Memory)
    elif sys.argv[1] == "consume":
        result = process_batch(doc, args[1])
    else:
        raise Problem("无效模式")
    save(Path("batch-receipt.json"), result)
    print("失败条数", sum(r["result"] == "failed" for r in result["items"]))


if __name__ == "__main__":
    try:
        main()
    except Problem as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("批次处理异常，未确认结果") from None
