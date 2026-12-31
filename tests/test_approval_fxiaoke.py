"""纷享销客审批改派（Provider + 工具路由）单元测试（零外部依赖，Fake Client）。"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

from src.approval.fxiaoke import FXiaokeApprovalProvider
from src.approval.models import TransferTarget
from src.approval.service import ApprovalTransferService
from src.tools.business import TransferApprovalTool

SELF = "FSUID_SELF"


class _FakeClient:
    def __init__(self, *, instances=None, tasks=None, users=None,
                 reassign_ok=True, reassign_mutates=True):
        self.instances = instances or {}
        self.tasks = tasks or []
        self.users = users or []
        self.reassign_ok = reassign_ok
        self.reassign_mutates = reassign_mutates
        self.calls = []

    def current_user_id(self):
        return SELF

    def find_users(self, name):
        return [u for u in self.users if u.get("name") == name]

    def user_id(self, user):
        return str(user.get("openUserId") or "")

    def get_instance(self, instance_id):
        return self.instances.get(instance_id, {})

    def query_tasks(self, *, instance_id="", state="", candidate_id="", limit=200):
        rows = []
        for t in self.tasks:
            if instance_id and t.get("workflow_instance_id") != instance_id:
                continue
            if state and t.get("state") != state:
                continue
            if candidate_id and candidate_id not in (t.get("candidate_ids") or []):
                continue
            rows.append(t)
        return rows

    def find_my_pending_tasks(self):
        return self.query_tasks(state="in_progress", candidate_id=SELF)

    def reassign_task(self, task_id, target_user_id, remark=""):
        self.calls.append((task_id, target_user_id, remark))
        if self.reassign_mutates:
            for t in self.tasks:
                if t.get("_id") == task_id:
                    t["candidate_ids"] = [target_user_id]
        return {"errorCode": 0}


def _provider(client):
    return FXiaokeApprovalProvider(client)


def _make_client(**kw):
    instances = {
        "INST-1": {
            "_id": "INST-1", "name": "领料单审批-新(2026-12-31 19:18)",
            "state": "in_progress", "workflow_name": "领料单审批-新",
            "owner": ["FSUID_OWNER"],
        },
    }
    tasks = [
        {"_id": "TASK-1", "workflow_instance_id": "INST-1",
         "state": "in_progress", "task_name": "售后负责人",
         "candidate_ids": [SELF], "workflow_name": "领料单审批-新"},
        {"_id": "TASK-2", "workflow_instance_id": "INST-1",
         "state": "in_progress", "task_name": "区域负责人审批",
         "candidate_ids": ["FSUID_OTHER"], "workflow_name": "领料单审批-新"},
        {"_id": "TASK-3", "workflow_instance_id": "INST-1",
         "state": "pass", "task_name": "部门审批",
         "candidate_ids": [SELF], "workflow_name": "领料单审批-新"},
        {"_id": "TASK-4", "workflow_instance_id": "INST-9",
         "state": "in_progress", "task_name": "商务审批",
         "candidate_ids": [SELF], "workflow_name": "销售订单审批",
         "name": "销售订单审批(2026-12-31 18:32)"},
    ]
    users = [
        {"openUserId": "FSUID_TARGET", "name": "李明",
         "position": "客户专员", "employeeNumber": "80000576"},
    ]
    return _FakeClient(instances=instances, tasks=tasks, users=users, **kw)


def test_fxiaoke_transfer_only_own_in_progress_task():
    client = _make_client()
    prov = _provider(client)
    svc = ApprovalTransferService(prov)
    r = svc.transfer(target_name="李明", instance_id="INST-1",
                     remark="原处理人离职")
    assert r.success is True
    assert r.platform == "fxiaoke"
    assert r.task_ids == ["TASK-1"]
    assert r.target is not None and r.target.user_id == "FSUID_TARGET"
    assert r.target.title == "客户专员"
    assert "领料单审批-新" in r.message
    assert client.calls == [("TASK-1", "FSUID_TARGET", "原处理人离职")]


def test_fxiaoke_find_instance_by_title():
    client = _make_client()
    prov = _provider(client)
    assert prov.find_instance_id("领料单") == "INST-1"
    assert prov.find_instance_id("销售订单") == "INST-9"
    assert prov.find_instance_id("不存在的流程") == ""


def test_fxiaoke_get_detail_builds_nodes():
    prov = _provider(_make_client())
    detail = prov.get_detail("INST-1")
    assert detail is not None
    assert detail.title.startswith("领料单审批-新")
    assert detail.status == "in_progress"
    assert detail.initiator_id == "FSUID_OWNER"
    assert sorted(n.task_id for n in detail.current_nodes) == ["TASK-1", "TASK-2"]


def test_fxiaoke_no_task_for_me():
    client = _make_client()
    prov = _provider(client)
    assert [n.task_id for n in prov.list_transferable_tasks("INST-1")] == ["TASK-1"]
    # 实例里只有别人的任务 → 明确失败原因
    client.tasks = [t for t in client.tasks if t["_id"] != "TASK-1"]
    r = ApprovalTransferService(prov).transfer(
        target_name="李明", instance_id="INST-1")
    assert r.success is False
    assert "没有可由我转交的任务" in r.message


def test_fxiaoke_verify_fails_when_still_self():
    client = _make_client(reassign_mutates=False)
    prov = _provider(client)
    assert prov.list_transferable_tasks("INST-1")   # 先定位实例/任务（设置 _last_instance_id）
    ok, receipt = prov.transfer_task(
        "TASK-1", TransferTarget(user_id="FSUID_TARGET", name="李明"))
    assert ok is False
    assert "回读复核" in receipt


def test_fxiaoke_tool_dispatches_by_system():
    client = _make_client()
    prov = _provider(client)
    tool = TransferApprovalTool(MagicMock())
    with patch("src.approval.fxiaoke.FXiaokeApprovalProvider", return_value=prov):
        out = tool.execute({
            "target_name": "李明", "instance_id": "INST-1",
            "system": "fxiaoke", "remark": "离职交接",
        })
    assert out.get("success") is True
    assert out["platform"] == "fxiaoke"
    assert out["task_ids"] == ["TASK-1"]


def test_fxiaoke_preview_mentions_fxiaoke():
    client = _make_client()
    prov = _provider(client)
    tool = TransferApprovalTool(MagicMock())
    with patch("src.approval.fxiaoke.FXiaokeApprovalProvider", return_value=prov):
        preview = tool.build_confirmation_preview({
            "target_name": "李明", "instance_id": "INST-1", "system": "fxiaoke",
        })
    assert "纷享销客审批" in preview
    assert "李明" in preview
    assert preview.endswith("请确认后回复「确认」以执行。")
