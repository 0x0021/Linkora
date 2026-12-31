"""审批流转交 · 纷享销客（FXiaoke）实现。

复用 VPN 账号管理项目的纷享 OpenAPI 客户端（``src/fxiaoke/client.py``）：
- 审批任务：``ApprovalTaskObj``（``_id`` 为任务 ID、``workflow_instance_id`` 为实例 ID、
  ``state``、``candidate_ids`` 为当前处理人 FSUID 列表、``task_name``/``workflow_name``）；
- 审批实例：``ApprovalInstanceObj``（``name``/``state``/``workflow_name``/``owner``）；
- 改派处理人：纷享公开 OpenAPI 没有「更换任务处理人」接口，官方支持路径是 APL
  自定义函数调用 ``Fx.approval.setApprovalIds(taskId, userList)`` / ``Fx.bpm.changeCandidateIds``，
  经 ``/cgi/crm/v2/special/function`` 暴露，函数 api_name 由
  ``FXIAOKE_APPROVAL_REASSIGN_FN`` 配置。
- 改派后回读 ``ApprovalTaskObj`` 确认 ``candidate_ids`` 已变成目标人。
"""
from __future__ import annotations

import logging

from src.approval.base import ApprovalProvider
from src.approval.models import ApprovalDetail, ApprovalNode, TransferTarget
from src.fxiaoke.client import FxiaokeError

logger = logging.getLogger(__name__)


def _candidate_ids(task: dict) -> list[str]:
    raw = task.get("candidate_ids")
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _task_title(task: dict) -> str:
    return str(task.get("task_name") or task.get("name") or "").strip()


class FXiaokeApprovalProvider(ApprovalProvider):
    """纷享销客审批能力提供者。"""

    platform = "fxiaoke"

    def __init__(self, client=None):
        self._client = client
        self.no_task_reason: str = ""
        self._last_instance_id: str = ""

    @property
    def client(self):
        """延迟构造客户端；凭据缺失时抛 FxiaokeError（由工具层转明确错误）。"""
        if self._client is None:
            from src.fxiaoke.client import FxiaokeClient
            self._client = FxiaokeClient()
        return self._client

    def current_user_id(self) -> str:
        try:
            return self.client.current_user_id()
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 获取调用身份失败: %s", e)
            return ""

    # ------------------------------------------------------------------
    # 查询类
    # ------------------------------------------------------------------

    def get_detail(self, instance_id: str) -> ApprovalDetail | None:
        self._last_instance_id = instance_id
        try:
            inst = self.client.get_instance(instance_id)
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 获取实例详情失败: %s", e)
            return None
        if not isinstance(inst, dict) or not inst:
            return None
        try:
            tasks = self.client.query_tasks(instance_id=instance_id)
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 获取任务列表失败: %s", e)
            tasks = []
        nodes: list[ApprovalNode] = []
        for t in tasks or []:
            if not isinstance(t, dict):
                continue
            if str(t.get("state") or "").lower() != "in_progress":
                continue
            cands = _candidate_ids(t)
            nodes.append(ApprovalNode(
                name=_task_title(t),
                status="RUNNING",
                approver_id=cands[0] if cands else "",
                task_id=str(t.get("_id") or ""),
            ))
        owner = inst.get("owner")
        initiator_id = str(owner[0]) if isinstance(owner, list) and owner else ""
        workflow_name = str(inst.get("workflow_name") or "")
        title = str(inst.get("name") or workflow_name or instance_id)
        return ApprovalDetail(
            instance_id=instance_id,
            title=title,
            initiator_id=initiator_id,
            initiator_name="",
            status=str(inst.get("state") or ""),
            form_fields=[{"key": "审批流程", "value": workflow_name}] if workflow_name else [],
            current_nodes=nodes,
            remark="",
        )

    def find_instance_id(self, title_query: str) -> str:
        """在「当前处理人是我」的进行中任务里按流程/节点/实例标题匹配。"""
        query = (title_query or "").strip()
        if not query:
            return ""
        try:
            tasks = self.client.find_my_pending_tasks()
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 标题反查失败: %s", e)
            return ""
        for t in tasks or []:
            if not isinstance(t, dict):
                continue
            text = " ".join([
                str(t.get("name") or ""),
                str(t.get("workflow_name") or ""),
                str(t.get("task_name") or ""),
            ])
            if query in text:
                inst = str(t.get("workflow_instance_id") or "").strip()
                if inst:
                    return inst
        return ""

    def resolve_user(self, name: str) -> list[TransferTarget]:
        try:
            users = self.client.find_users(name)
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 通讯录查询失败: %s", e)
            return []
        targets: list[TransferTarget] = []
        for u in users or []:
            if not isinstance(u, dict):
                continue
            uid = self.client.user_id(u)
            if not uid:
                continue
            title = str(u.get("position") or u.get("employeeNumber") or "").strip()
            targets.append(TransferTarget(
                user_id=uid,
                name=str(u.get("name") or "").strip(),
                title=title,
            ))
        return targets

    def list_transferable_tasks(self, instance_id: str) -> list[ApprovalNode]:
        self._last_instance_id = instance_id
        self.no_task_reason = ""
        uid = self.current_user_id()
        if not uid:
            self.no_task_reason = "无法获取纷享销客调用身份（请配置 FXIAOKE_CALLER_USER_ID）"
            return []
        try:
            tasks = self.client.query_tasks(instance_id=instance_id, state="in_progress")
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 查询可转交任务失败: %s", e)
            self.no_task_reason = f"查询审批任务失败：{e}"
            return []
        nodes: list[ApprovalNode] = []
        for t in tasks or []:
            if not isinstance(t, dict):
                continue
            if str(t.get("state") or "").lower() != "in_progress":
                continue
            if uid not in _candidate_ids(t):
                continue
            task_id = str(t.get("_id") or "").strip()
            if not task_id:
                continue
            nodes.append(ApprovalNode(
                name=_task_title(t), status="RUNNING",
                approver_id=uid, task_id=task_id,
            ))
        if not nodes:
            self.no_task_reason = (
                "该审批当前没有待你处理的任务（可能已办结，或待处理任务在其他处理人名下）")
        return nodes

    # ------------------------------------------------------------------
    # 执行类
    # ------------------------------------------------------------------

    def _verify_reassign(self, task_id: str, target: TransferTarget) -> bool | None:
        inst_id = self._last_instance_id
        if not inst_id:
            return None
        try:
            tasks = self.client.query_tasks(instance_id=inst_id)
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 改派后回读失败: %s", e)
            return None
        uid = self.current_user_id()
        for t in tasks or []:
            if not isinstance(t, dict):
                continue
            if str(t.get("_id") or "") != task_id:
                continue
            cands = _candidate_ids(t)
            if target.user_id and target.user_id in cands:
                return True
            if uid and uid in cands:
                return False
            return None
        return None

    def transfer_task(self, task_id: str, target: TransferTarget,
                      remark: str = "") -> tuple[bool, str]:
        try:
            data = self.client.reassign_task(task_id, target.user_id, remark)
        except (FxiaokeError, OSError, ValueError, KeyError, TypeError) as e:
            logger.warning("[纷享审批] 改派调用失败: %s", e)
            return False, f"纷享销客改派失败：{e}"
        if isinstance(data, dict):
            payload: dict = data
            inner = data.get("data")
            if isinstance(inner, dict):
                payload = inner
            if payload.get("success") is False or payload.get("result") is False:
                reason = payload.get("message") or payload.get("error") or "平台未返回成功"
                return False, f"纷享销客改派失败：{reason}"

        verified = self._verify_reassign(task_id, target)
        if verified is False:
            return False, (f"纷享接口返回成功，但回读复核发现任务 {task_id} 仍在当前处理人名下，"
                           "改派未生效")
        if verified is True:
            return True, f"纷享已确认改派成功（已回读复核：任务 {task_id} 处理人已变更为 {target.name}）"
        return True, f"纷享已确认改派成功（任务 {task_id}，回读未能复核处理人）"
