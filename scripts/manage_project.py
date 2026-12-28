"""GitHub REST / GraphQL 适配层。只向 api.github.com 发送凭证。"""
import json
import os
import time
from functools import cached_property
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .common import CLOSED, CLOSED_OPTION, CONFIG, OPEN_OPTION, Problem, strict_json, validate


class RateLimited(Problem):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(path, token=None, body=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "adaptation-tracker"}
    if token:
        headers["Authorization"] = "Bearer " + token
    raw = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw = json.dumps(body).encode()
    request = Request("https://api.github.com/" + path, data=raw, headers=headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code == 429 or (exc.code == 403 and (
                exc.headers.get("Retry-After") or exc.headers.get("X-RateLimit-Remaining") == "0")):
            raise RateLimited("GitHub 限流，请稍后重试") from None
        raise Problem(f"GitHub HTTP {exc.code}，检查权限、资源或限流") from None
    except (URLError, OSError, ValueError):
        raise Problem("GitHub 响应异常，请稍后重试") from None


def list_issues(repo, token):
    """The records publisher needs only Issues read access, no Project token."""
    page = 1
    while True:
        path = f"repos/{repo}/issues?state=all&sort=created&direction=asc&per_page=100&page={page}"
        batch = api(path, token)
        yield from (x for x in batch if "pull_request" not in x)
        if len(batch) < 100:
            return
        page += 1


class GitHub:
    def __init__(self):
        self.repo = CONFIG["tracker"]
        self.token = os.getenv("TRACKER_TOKEN")
        if not self.token:
            raise Problem("GitHub App 授权不可用，请检查 Actions Secrets")
        if os.getenv("GITHUB_REPOSITORY", self.repo) != self.repo:
            raise Problem("运行仓库与配置不匹配")
        query = """query($org:String!,$n:Int!,$field:String!,$closure:String!){
          organization(login:$org){ projectV2(number:$n){
            id closed public field(name:$field){ ... on ProjectV2SingleSelectField {
              id options { id name }
            }}
            closure:field(name:$closure){ ... on ProjectV2SingleSelectField {
              id options { id name }
            }}
          }}
        }"""
        p = self.graph(query, org=self.repo.split("/")[0], n=CONFIG["project_number"],
                       field=CONFIG["status_field"],
                       closure=CONFIG["closure_field"])["organization"]["projectV2"]
        if not p or p["closed"] or p["public"] or not p["field"]:
            raise Problem("Project 不存在、已关闭、非私有或状态字段不可用")
        self.project = p["id"]
        self.field = p["field"]["id"]
        self.options = {x["name"]: x["id"] for x in p["field"]["options"]}
        if CONFIG["initial_status"] not in self.options:
            raise Problem("项目缺少初始状态")
        closure = p.get("closure") or {}
        self.closure_options = {x["name"]: x["id"] for x in closure.get("options", [])}
        if (closure.get("id") != CONFIG["closure_field_id"] or closure["id"] == self.field
                or not {CLOSED_OPTION, OPEN_OPTION} <= self.closure_options.keys()):
            raise Problem("项目缺少独立的闭环状态单选字段或必要选项")
        self.closure_field = closure["id"]

    def before_write(self):
        # 大批量写入按请求起始时间限速，不自动重放结果未知的 mutation。
        delay = getattr(self, "_next_write", 0) - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next_write = time.monotonic() + 1

    def graph(self, query, **variables):
        res = api("graphql", self.token, {"query": query, "variables": variables})
        if any(e.get("type") == "RATE_LIMITED" for e in res.get("errors") or []):
            raise RateLimited("GitHub 限流，请稍后重试")
        if res.get("errors") or not res.get("data"):
            raise Problem("GraphQL 操作失败，请核对 Project 和 App 权限")
        return res["data"]

    def issues(self):
        return list_issues(self.repo, self.token)

    def comments(self, since):
        page = 1
        while True:
            path = (f"repos/{self.repo}/issues/comments?sort=created&direction=asc"
                    f"&per_page=100&since={quote(since, safe='')}&page={page}")
            batch = api(path, self.token)
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    def create(self, payload):
        self.before_write()
        return api(f"repos/{self.repo}/issues", self.token, payload)

    def item(self, issue):
        query = """query($id:ID!,$field:String!,$closure:String!,$after:String){
          node(id:$id){ ... on Issue {
            projectItems(first:50,after:$after,includeArchived:true){
              pageInfo{hasNextPage endCursor}
              nodes{id project{id} isArchived fieldValueByName(name:$field){
                ... on ProjectV2ItemFieldSingleSelectValue {name}
              } closure:fieldValueByName(name:$closure){
                ... on ProjectV2ItemFieldSingleSelectValue {name}
              }}
            }
          }}
        }"""
        after = None
        while True:
            rows = self.graph(query, id=issue["node_id"], after=after,
                              field=CONFIG["status_field"],
                              closure=CONFIG["closure_field"])["node"]["projectItems"]
            for row in rows["nodes"]:
                if row["project"]["id"] == self.project:
                    return (row["id"], (row["fieldValueByName"] or {}).get("name"),
                            row["isArchived"], (row["closure"] or {}).get("name"))
            if not rows["pageInfo"]["hasNextPage"]:
                return None, None, False, None
            after = rows["pageInfo"]["endCursor"]

    def add(self, issue):
        self.before_write()
        query = """mutation($p:ID!,$i:ID!){
          addProjectV2ItemById(input:{projectId:$p,contentId:$i}){item{id}}
        }"""
        self.graph(query, p=self.project, i=issue["node_id"])

    def initialize(self, item):
        self._set_option(item, self.field, self.options[CONFIG["initial_status"]])

    @cached_property
    def closed_keys(self):
        # 串行接收批次只读取一次 main 上的正式结论，不能信任可编辑的项目列。
        state = validate("closed-results", strict_json(CLOSED.read_text("utf-8")))
        return frozenset(key for key, item in state["items"].items()
                         if item["status"] == CLOSED_OPTION)

    def set_closure(self, item, value):
        self._set_option(item, self.closure_field, self.closure_options[value])

    def _set_option(self, item, field, option):
        self.before_write()
        query = """mutation($p:ID!,$i:ID!,$f:ID!,$v:String!){
          updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,
            value:{singleSelectOptionId:$v}}){projectV2Item{id}}
        }"""
        self.graph(query, p=self.project, i=item, f=field, v=option)
