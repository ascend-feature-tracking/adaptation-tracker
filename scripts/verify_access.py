"""仅检查接收工作流的真实授权。令牌由 Action 显式申请两项 write 权限。"""
from .common import Problem
from .manage_project import GitHub, api


def verify(gh):
    info = api(f"repos/{gh.repo}", gh.token)
    if info.get("full_name") != gh.repo or not info.get("private") or not info.get("has_issues"):
        raise Problem("仓库身份、可见性或 Issues 配置不符")
    data = gh.graph("""query($p:ID!){
      node(id:$p){... on ProjectV2 {viewerCanUpdate}}
    }""", p=gh.project)
    if not data["node"]["viewerCanUpdate"]:
        raise Problem("安装令牌没有目标 Project 的更新权限")
    # 即使仓库为空也会真实请求 Issues 列表。
    next(gh.issues(), None)


if __name__ == "__main__":
    try:
        verify(GitHub())
        print("已签发读写安装令牌，目标私有仓库和 Issues 可读，Project 允许更新。未写入任务。")
    except Problem as exc:
        raise SystemExit(str(exc)) from None
