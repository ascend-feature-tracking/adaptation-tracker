"""接口、配置和错误边界。错误信息不得包含请求正文或 HTTP 响应。"""
import json
import re
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "config/repositories.json").read_text("utf-8"))
CLOSED = ROOT / "data/closed-results.json"
CLOSED_OPTION = "已闭环"
OPEN_OPTION = "未闭环"
ADAPTING_OPTION = "适配中"


class Problem(Exception):
    """允许写入回执的固定错误消息。"""


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def strict_json(text):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise Problem("JSON 存在重名字段")
        return result

    def invalid(_):
        raise Problem("JSON 数字无效")

    try:
        return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError):
        raise Problem("JSON 无法解析") from None


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
                    + "\n", encoding="utf-8", newline="\n")


@cache
def validator(name):
    schema = strict_json((ROOT / f"schemas/{name}.schema.json").read_text("utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo and "T" in value:
            return dt
    except (ValueError, AttributeError, TypeError):
        pass
    raise Problem("时间须为包含时区的 ISO 8601 日期时间")


def validate(name, obj):
    err = next(validator(name).iter_errors(obj), None)
    if err:
        # Schema 路径来自仓库内定义，不回显外部数据。
        raise Problem("格式校验失败 " + "/".join(map(str, err.schema_path))[:130])
    if name == "closed-results":
        timestamp(obj["generated_at"])
        if set(obj["items"]).intersection(obj["revoked_keys"]):
            raise Problem("闭环与撤销标识冲突")
        generated = timestamp(obj["generated_at"])
        for item in obj["items"].values():
            updated = timestamp(item["updated_at"])
            if updated > generated:
                raise Problem("闭环记录更新时间晚于快照")
            if item["status"] == CLOSED_OPTION:
                if timestamp(item["closed_at"]) > updated:
                    raise Problem("闭环时间晚于更新时间")
    return obj


def valid_key(value):
    if isinstance(value, str):
        repo, _, num = value.partition("#")
        return repo in CONFIG["sources"] and bool(re.fullmatch(r"[1-9][0-9]{0,9}", num))
    return False


def valid_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        return False


def check_request(data):
    validate("tracking-request", data)
    src = data["source"]
    repo, number = src["repo"], src["number"]
    if not valid_id(data["request_id"]):
        raise Problem("request_id 须为 UUID")
    if not valid_key(data["tracking_key"]) or data["tracking_key"] != f"{repo}#{number}":
        raise Problem("来源未获允许或 tracking_key 与 PR 不一致")
    if src["url"] != f"https://github.com/{repo}/pull/{number}":
        raise Problem("上游 URL 与 PR 不一致")
    if not src["title"].strip():
        raise Problem("标题不能为空")
