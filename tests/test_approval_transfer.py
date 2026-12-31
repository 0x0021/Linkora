"""审批流转交（通用服务层 + 钉钉 Provider + LLM 工具）单元测试。

覆盖需求：
- 解析审批流关键字段（标题/发起人/当前节点/备注）
- 目标人 yy 有效性校验（不存在 / 同名多人无法唯一确定）
- 转交执行与真实结果回执（成功 / 失败 / 部分成功）
- 异常捕获与错误提示（绝不向调用方崩栈）
- 结果含转交状态、目标人确认信息、时间戳
"""
from __future__ import annotations

from unittest.mock import MagicMock


from src.approval.base import ApprovalProvider
from src.approval.models import (
    ApprovalDetail,
    ApprovalNode,
    TransferResult,
    TransferTarget,
)
from src.approval.service import ApprovalTransferService
from src.approval.dingtalk import DingTalkApprovalProvider
from src.tools.business import TransferApprovalTool


# =====================================================================
# 内存版 Provider 桩（驱动服务层编排测试，零外部依赖）
# =====================================================================

class _StubProvider(ApprovalProvider):
    """可配置的 ApprovalProvider 桩，按用例注入行为。"""

    platform = "stub"

    def __init__(self, *, detail=None, find_id="", users=None, tasks=None,
                 transfer_cb=None):
        self._detail = detail
        self._find_id = find_id
        self._users = users if users is not None else []
        self._tasks = tasks if tasks is not None else []
        self._transfer_cb = transfer_cb or (lambda task_id, target, remark: (True, "ok"))
        self.calls = []

    def get_detail(self, instance_id: str):
        return self._detail

    def find_instance_id(self, title_query: str) -> str:
        return self._find_id

    def resolve_user(self, name: str):
        return list(self._users)

    def list_transferable_tasks(self, instance_id: str):
        return list(self._tasks)

    def transfer_task(self, task_id: str, target: TransferTarget, remark: str = ""):
        self.calls.append((task_id, target, remark))
        return self._transfer_cb(task_id, target, remark)


def _detail(title="报销审批", initiator="张三", inst="INST1"):
    return ApprovalDetail(
        instance_id=inst, title=title, initiator_id="uid-z",
        initiator_name=initiator, status="RUNNING",
        form_fields=[{"key": "金额", "value": "1000"}],
        current_nodes=[ApprovalNode(name="主管审批", status="RUNNING",
                                    approver_id="uid-x", task_id="T1")],
        remark="原审批人已离职",
    )


def _target(name="李四", uid="uid-li", title="财务"):
    return TransferTarget(user_id=uid, name=name, title=title)


# =====================================================================
# 服务层编排
# =====================================================================

def test_transfer_success():
    prov = _StubProvider(detail=_detail(), users=[_target()],
                         tasks=[ApprovalNode(task_id="T1", status="RUNNING")])
    svc = ApprovalTransferService(prov)
    r = svc.transfer(target_name="李四", instance_id="INST1")
    assert isinstance(r, TransferResult)
    assert r.success is True
    assert r.status == "success"
    assert r.task_ids == ["T1"]
    assert r.target is not None and r.target.user_id == "uid-li"
    assert "李四" in r.message and "报销审批" in r.message
    # 时间戳：ISO-8601 含日期与偏移
    assert "T" in r.timestamp and ("+" in r.timestamp or "Z" in r.timestamp)
    # 真实调用了转交执行
    assert prov.calls == [("T1", r.target, "")]


def test_transfer_target_not_found():
    prov = _StubProvider(detail=_detail(), users=[],
                         tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="不存在的人",
                                               instance_id="INST1")
    assert r.success is False
    assert "未找到" in r.message
    assert r.target is None


def test_transfer_multiple_candidates():
    # 同名两人无法唯一确定 → 失败并给出候选
    prov = _StubProvider(
        detail=_detail(),
        users=[_target(name="王五", uid="u1"), _target(name="王五", uid="u2")],
        tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="王五",
                                               instance_id="INST1")
    assert r.success is False
    assert "匹配到 2 人" in r.message
    assert isinstance(r.target, TransferTarget) or r.target is None


def test_transfer_no_transferable_task():
    prov = _StubProvider(detail=_detail(), users=[_target()], tasks=[])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is False
    assert "没有可由我转交" in r.message


def test_transfer_partial_failure_reports_done():
    # 第一个成功、第二个失败：返回失败，但已成功的任务如实上报
    def cb(task_id, target, remark):
        return (True, "ok") if task_id == "T1" else (False, "钉钉拒绝：无权限")
    prov = _StubProvider(
        detail=_detail(), users=[_target()],
        tasks=[ApprovalNode(task_id="T1"), ApprovalNode(task_id="T2")],
        transfer_cb=cb)
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is False
    assert r.task_ids == ["T1"]            # 已成功的任务在回执里
    assert "T1" in r.message and "T2" in r.message and "无权限" in r.message


def test_transfer_missing_instance_and_title():
    prov = _StubProvider(detail=None, users=[_target()],
                         tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四")
    assert r.success is False
    assert isinstance(r, object) and "无法定位" in r.message


def test_transfer_find_by_title_when_no_instance():
    # 无 instance_id，靠标题反查
    prov = _StubProvider(detail=_detail(inst="INST-FOUND"), find_id="INST-FOUND",
                         users=[_target()],
                         tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               title_query="报销审批")
    assert r.success is True
    assert r.instance_id == "INST-FOUND"


def test_transfer_exact_name_preferred_over_fuzzy():
    # 候选含精确同名 + 模糊命中，应取精确同名
    prov = _StubProvider(
        detail=_detail(),
        users=[_target(name="李四", uid="u-exact"),
               TransferTarget(user_id="u-fuzzy", name="李四海", title="")],
        tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is True
    assert r.target.user_id == "u-exact"


def test_transfer_unexpected_exception_is_caught():
    # get_detail 抛非 ApprovalTransferError 异常 → 兜底捕获为 failed，不崩栈
    class _BoomProvider(_StubProvider):
        def get_detail(self, instance_id: str):
            raise RuntimeError("db connection lost")
    prov = _BoomProvider(detail=_detail(), users=[_target()],
                         tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is False
    assert r.message.startswith("内部错误")


def test_resolve_target_empty_name_raises():
    prov = _StubProvider(detail=_detail(), users=[_target()],
                         tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="   ")
    assert r.success is False
    assert "未提供转交目标人姓名" in r.message


def test_transfer_provider_returns_non_list_tasks_is_explicit():
    # 平台违反协议返回 None（约定返回 list）→ 转为明确失败回执，
    # 而非让下方迭代抛出 TypeError 被兜底静默吞成「内部错误」。
    class _BadTasksProvider(_StubProvider):
        def list_transferable_tasks(self, instance_id: str):
            return None
    prov = _BadTasksProvider(detail=_detail(), users=[_target()],
                             tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is False
    assert not r.message.startswith("内部错误")
    assert "任务列表格式异常" in r.message


def test_transfer_provider_transfer_task_bad_shape_is_explicit():
    # transfer_task 返回非 (bool, str) → 明确失败回执，
    # 而非元组解包 ValueError 被兜底静默吞成「内部错误」。
    class _BadReceiptProvider(_StubProvider):
        def transfer_task(self, task_id, target, remark=""):
            return {"ok": True}  # 非元组
    prov = _BadReceiptProvider(detail=_detail(), users=[_target()],
                               tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is False
    assert not r.message.startswith("内部错误")
    assert "转交回执格式异常" in r.message


def test_transfer_provider_resolve_user_non_list_is_explicit():
    # resolve_user 返回 None（约定返回 list）→ 明确失败回执，
    # 而非下方迭代抛出 TypeError 被兜底静默吞成「内部错误」。
    class _BadUserProvider(_StubProvider):
        def resolve_user(self, name: str):
            return None
    prov = _BadUserProvider(detail=_detail(), users=[],
                            tasks=[ApprovalNode(task_id="T1")])
    r = ApprovalTransferService(prov).transfer(target_name="李四",
                                               instance_id="INST1")
    assert r.success is False
    assert not r.message.startswith("内部错误")
    assert "候选人员格式异常" in r.message


# =====================================================================
# 钉钉 Provider 字段解析（需求：解析关键字段）
# =====================================================================

def _make_dws_for_detail():
    """真实 dws v1.0.74 detail 结构（formValueVOS / originatorUserid / tasks 状态）。"""
    dws = MagicMock()
    dws.contact_user_get_self.return_value = {"userId": "uid-self"}
    dws.oa_approval_detail.return_value = {
        # detail 的 processInstanceTitle 常常就是实例 ID 本身
        "processInstanceTitle": "INST9",
        "originatorUserid": "uid-zhang",
        "originatorDeptName": "研发部",
        "status": "RUNNING",
        "formValueVOS": [
            {"name": "变更标题", "value": "离职交接-权限回收"},
            {"name": "离职原因", "value": "个人发展"},
            {"name": "工号", "value": "E123"},
        ],
        "tasks": [
            {"taskId": 101, "taskResult": "NONE", "taskStatus": "RUNNING",
             "userId": "uid-self"},
            {"taskId": 102, "taskResult": "AGREE", "taskStatus": "COMPLETED",
             "userId": "uid-hr"},  # 已完成节点应被过滤
            {"taskId": 103, "taskResult": "NONE", "taskStatus": "RUNNING",
             "userId": "uid-other"},  # 其他审批人的待办
        ],
        "operationRecords": [
            {"remark": ""},
            {"remark": "原审批人已离职，请转交"},
        ],
    }
    dws.oa_approval_records.return_value = {
        "processInstanceTitle": "离职交接-权限回收",
        "operationRecords": [],
    }
    return dws


def test_dingtalk_parse_detail_extracts_fields():
    dws = _make_dws_for_detail()
    prov = DingTalkApprovalProvider(dws)
    detail = prov.get_detail("INST9")
    assert isinstance(detail, ApprovalDetail)
    # detail.processInstanceTitle 是实例 ID 本身 → 从 records 取可读标题
    assert detail.title == "离职交接-权限回收"
    assert detail.initiator_id == "uid-zhang"
    assert detail.status == "RUNNING"
    assert {"key": "离职原因", "value": "个人发展"} in detail.form_fields
    # 仅进行中节点被保留，COMPLETED 被过滤
    assert sorted(n.task_id for n in detail.current_nodes) == ["101", "103"]
    assert detail.remark == "原审批人已离职，请转交"


def test_dingtalk_parse_detail_title_fallback_to_form():
    dws = _make_dws_for_detail()
    dws.oa_approval_records.return_value = {}
    detail = DingTalkApprovalProvider(dws).get_detail("INST9")
    assert detail.title == "离职交接-权限回收"   # 表单「变更标题」兜底


def test_dingtalk_parse_detail_readable_process_title():
    dws = _make_dws_for_detail()
    dws.oa_approval_detail.return_value["processInstanceTitle"] = "某某的报销申请"
    detail = DingTalkApprovalProvider(dws).get_detail("INST9")
    assert detail.title == "某某的报销申请"
    dws.oa_approval_records.assert_not_called()


def test_dingtalk_list_transferable_tasks_filters_own_running_only():
    dws = _make_dws_for_detail()
    prov = DingTalkApprovalProvider(dws)
    tasks = prov.list_transferable_tasks("INST9")
    # 只保留 userId=当前用户 + RUNNING + NONE 的任务
    assert [t.task_id for t in tasks] == ["101"]
    assert tasks[0].approver_id == "uid-self"


def test_dingtalk_self_identity_nested_org_employee_model():
    """v1.0.74 get-self 把 userId 嵌在 orgEmployeeModel 里。"""
    dws = _make_dws_for_detail()
    dws.contact_user_get_self.return_value = {
        "isAdmin": True,
        "orgEmployeeModel": {"userId": "uid-self", "orgUserName": "某某"},
    }
    prov = DingTalkApprovalProvider(dws)
    assert prov._current_user_id() == "uid-self"
    assert [t.task_id for t in prov.list_transferable_tasks("INST9")] == ["101"]


def test_dingtalk_list_transferable_tasks_without_self_identity():
    dws = _make_dws_for_detail()
    dws.contact_user_get_self.return_value = {}
    prov = DingTalkApprovalProvider(dws)
    assert prov.list_transferable_tasks("INST9") == []
    assert "身份" in prov.no_task_reason


def test_dingtalk_resolve_user_maps_to_target():
    dws = MagicMock()
    dws.contact_user_search.return_value = [
        {"userId": "uid-li", "name": "李四", "title": "财务主管"},
    ]
    prov = DingTalkApprovalProvider(dws)
    targets = prov.resolve_user("李四")
    assert len(targets) == 1
    assert targets[0].user_id == "uid-li"
    assert targets[0].title == "财务主管"


# =====================================================================
# LLM 工具层（TransferApprovalTool）
# =====================================================================

def _make_dws_for_tool_success():
    """真实接口形态：转交前后 detail.tasks 的 userId 发生变化（写后回读复核通过）。"""
    dws = MagicMock()
    dws.contact_user_get_self.return_value = {"userId": "uid-self"}
    state = {"redirected": False}

    def _detail(instance_id):
        owner = "uid-li" if state["redirected"] else "uid-self"
        return {
            "processInstanceTitle": instance_id,
            "originatorUserid": "uid-z",
            "status": "RUNNING",
            "formValueVOS": [{"name": "标题", "value": "报销审批"}],
            "tasks": [{"taskId": "T1", "taskResult": "NONE",
                       "taskStatus": "RUNNING", "userId": owner}],
            "operationRecords": [],
        }

    def _redirect(**kwargs):
        state["redirected"] = True
        return {"success": True}

    dws.oa_approval_detail.side_effect = _detail
    dws.oa_approval_records.return_value = {"processInstanceTitle": "报销审批"}
    dws.contact_user_search.return_value = [
        {"userId": "uid-li", "name": "李四", "title": "财务"},
    ]
    dws.oa_approval_redirect_task.side_effect = _redirect
    return dws


def test_tool_missing_target_name():
    tool = TransferApprovalTool(MagicMock())
    out = tool.execute({})
    assert "error" in out
    assert "target_name" in out["error"]


def test_tool_missing_id_and_title():
    tool = TransferApprovalTool(MagicMock())
    out = tool.execute({"target_name": "李四"})
    assert "error" in out
    assert "instance_id" in out["error"] or "approval_title" in out["error"]


def test_tool_execute_success():
    dws = _make_dws_for_tool_success()
    tool = TransferApprovalTool(dws)
    out = tool.execute({
        "target_name": "李四",
        "instance_id": "INST1",
        "remark": "原审批人已离职",
    })
    assert out.get("success") is True
    assert "error" not in out
    assert out["task_ids"] == ["T1"]
    assert out["target"]["user_id"] == "uid-li"
    assert "T" in out["timestamp"]
    # 转交命令确实带上了 target 与 remark
    args, kwargs = dws.oa_approval_redirect_task.call_args
    assert kwargs["to_actioner_id"] == "uid-li"
    assert kwargs["remark"] == "原审批人已离职"


def test_tool_execute_failure_propagates_error():
    dws = _make_dws_for_tool_success()
    dws.oa_approval_redirect_task.side_effect = None
    dws.oa_approval_redirect_task.return_value = {
        "success": False, "error": "目标人无接手权限"}
    tool = TransferApprovalTool(dws)
    out = tool.execute({"target_name": "李四", "instance_id": "INST1"})
    assert out.get("success") is False
    assert out.get("error")  # 失败原因回传给 LLM/发起人
    assert "无接手权限" in out["error"]


def test_tool_execute_verify_fails_when_task_still_mine():
    """接口返回 success 但回读任务仍归当前用户 → 不能报成功。"""
    dws = _make_dws_for_tool_success()
    dws.oa_approval_redirect_task.side_effect = None
    dws.oa_approval_redirect_task.return_value = {"success": True}
    tool = TransferApprovalTool(dws)
    out = tool.execute({"target_name": "李四", "instance_id": "INST1"})
    assert out.get("success") is False
    assert "回读复核" in out.get("error", "")


def test_tool_execute_dry_run_is_not_success():
    dws = _make_dws_for_tool_success()
    dws.oa_approval_redirect_task.side_effect = None
    dws.oa_approval_redirect_task.return_value = {"dry_run": True, "executed": False}
    out = TransferApprovalTool(dws).execute(
        {"target_name": "李四", "instance_id": "INST1"})
    assert out.get("success") is False
    assert "未真实执行" in out.get("error", "")


def test_tool_preview_faithful():
    """build_confirmation_preview 应只读预检，生成精确预览（含标题/任务数/目标人/说明）。"""
    from unittest.mock import patch
    detail = _detail(title="差旅报销-张三")
    target = _target(name="李四", title="财务部")
    tasks = [ApprovalNode(task_id="T1", status="RUNNING"),
             ApprovalNode(task_id="T2", status="RUNNING")]
    stub = _StubProvider(detail=detail, users=[target], tasks=tasks)
    tool = TransferApprovalTool(MagicMock())
    with patch("src.approval.dingtalk.DingTalkApprovalProvider", return_value=stub):
        preview = tool.build_confirmation_preview({
            "target_name": "李四", "instance_id": "INST1",
            "remark": "原审批人已离职"})
    assert "差旅报销-张三" in preview
    assert "2 个" in preview
    assert "李四" in preview and "财务部" in preview
    assert "原审批人已离职" in preview
    assert preview.endswith("请确认后回复「确认」以执行。")


def test_tool_preview_fallback_on_error():
    """预览预检异常时必须兜底为通用文案，绝不向外抛。"""
    from unittest.mock import patch

    def _boom(inst):
        raise RuntimeError("network down")

    boom = _StubProvider(detail=None, users=[], tasks=[])
    boom.get_detail = _boom
    tool = TransferApprovalTool(MagicMock())
    with patch("src.approval.dingtalk.DingTalkApprovalProvider", return_value=boom):
        preview = tool.build_confirmation_preview(
            {"target_name": "王五", "instance_id": "X"})
    assert preview.startswith("即将把 OA 审批转交给")
