"""审批流转交 · 钉钉专有实现（基于 dws CLI，v1.0.74 实测契约）。

底层命令链：
- 详情       dws oa approval detail --instance-id <id>
- 标题反查   dws oa approval records --instance-id <id>（可读标题来源）
- 待办反查   dws oa approval list-pending --query <title>（result.values）
- 通信录校验 dws contact user search --query <name>
- 当前用户   dws contact user get-self
- 可转交任务 dws oa approval detail 的 result.tasks
             （按 taskStatus=RUNNING + taskResult=NONE + userId=当前用户 过滤）
- 执行转交   dws oa approval redirect-task --task-id <tid> --to-actioner-id <uid> [--remark]
- 写后复核   dws oa approval detail 的 result.tasks（确认任务归属已变更）

⚠️ 真实数据坑位（改代码前必读）：
1. ``detail.result`` 没有 ``title`` / ``formComponentValues`` / ``originatorUserId``：
   标题在 ``processInstanceTitle``（但常常就是实例 ID 本身）、表单项是
   ``formValueVOS``（name/value）、发起人是小写 d 的 ``originatorUserid``。
2. ``tasks`` 接口只返回 ``taskIdList``（纯任务 ID，无状态无审批人），不能用来
   判断任务归属；必须用 ``detail.tasks`` 的 ``taskId/taskResult/taskStatus/userId``。
3. ``list-pending`` 返回 ``{"hasMore", "values"}``，且单页 limit 上限 20。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from src.approval.base import ApprovalProvider
from src.approval.models import ApprovalDetail, ApprovalNode, TransferTarget
from src.im_adapter.errors import IMAdapterError

logger = logging.getLogger(__name__)

# 标题反查实例的回溯窗口（天）：钉钉 list-pending 需要显式时间窗
_PENDING_LOOKBACK_DAYS = 60

# 视为「进行中（可转交）」的任务状态（空串不再视为可转交，避免未给状态的脏数据混入）
_ACTIVE_TASK_STATUSES = {"RUNNING", "NEW", "PAUSED"}

# 表单里可作为标题兜底的字段名（按优先级）
_TITLE_FIELD_NAMES = (
    "标题", "审批标题", "变更标题", "申请标题", "主题", "事由", "名称",
)

# 查询类调用的可预期失败：适配器异常 / 网络 / 返回结构异常（实现内部已返回空值，
# 这里是兜底，避免异常逃逸到编排层）
_QUERY_ERRORS = (IMAdapterError, OSError, ValueError, TypeError, KeyError, AttributeError)


def _pick(d: dict, *keys, default: str | list = ""):
    """多 key 兼容取值（钉钉 API 驼峰/下划线混用）。"""
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return default


def _user_id_of(d: dict) -> str:
    return str(_pick(d, "userId", "userid", "user_id", default="") or "").strip()


def _self_user_id_of(me: dict) -> str:
    """从 contact user get-self 返回里取当前用户 userId。

    v1.0.74 实测返回是 ``{"isAdmin":..., "orgEmployeeModel": {"userId": ...}}``，
    userId 嵌在 orgEmployeeModel 里；兼容旧版/测试的顶层 userId 形态。
    """
    uid = _user_id_of(me)
    if uid:
        return uid
    for key in ("orgEmployeeModel", "user", "userInfo"):
        nested = me.get(key)
        if isinstance(nested, dict):
            uid = _user_id_of(nested)
            if uid:
                return uid
    return ""


class DingTalkApprovalProvider(ApprovalProvider):
    """钉钉审批能力提供者（包装 DwsAdapter）。"""

    platform = "dingtalk"

    def __init__(self, dws):
        self.dws = dws
        self._self_user_id: str | None = None
        self._last_instance_id: str = ""
        # 最近一次 list_transferable_tasks 为空的补充原因（供 service 拼进失败文案）
        self.no_task_reason: str = ""

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _current_user_id(self) -> str:
        """当前 dws 登录用户 userId（缓存；失败返回空串，不抛异常）。"""
        if self._self_user_id is not None:
            return self._self_user_id
        uid = ""
        get_self = getattr(self.dws, "contact_user_get_self", None)
        if callable(get_self):
            try:
                me = get_self()
            except _QUERY_ERRORS as e:
                logger.warning("[钉钉审批] 获取当前用户身份失败: %s", e)
                me = {}
            if isinstance(me, dict):
                uid = _self_user_id_of(me)
            elif isinstance(me, list) and me and isinstance(me[0], dict):
                uid = _self_user_id_of(me[0])
        self._self_user_id = uid
        if not uid:
            logger.warning("[钉钉审批] 无法获取当前登录用户 userId（contact user get-self 返回空）")
        return uid

    def _title_from_records(self, instance_id: str) -> str:
        """从 records 接口取可读标题（detail 的 processInstanceTitle 常是实例 ID）。"""
        fn = getattr(self.dws, "oa_approval_records", None)
        if not callable(fn):
            return ""
        try:
            rec = fn(instance_id)
        except _QUERY_ERRORS as e:
            logger.warning("[钉钉审批] 查询操作记录失败: %s", e)
            return ""
        if isinstance(rec, dict):
            title = str(_pick(rec, "processInstanceTitle", "title", default="") or "").strip()
            if title and title != instance_id:
                return title
        return ""

    @staticmethod
    def _title_from_form_fields(form_fields: list[dict]) -> str:
        by_key = {str(f.get("key") or ""): str(f.get("value") or "")
                  for f in form_fields if isinstance(f, dict)}
        for name in _TITLE_FIELD_NAMES:
            val = by_key.get(name, "").strip()
            if val:
                return val
        return ""

    # ------------------------------------------------------------------
    # 查询类
    # ------------------------------------------------------------------

    def get_detail(self, instance_id: str) -> ApprovalDetail | None:
        self._last_instance_id = instance_id
        raw = self.dws.oa_approval_detail(instance_id)
        if not isinstance(raw, dict):
            return None
        # 兼容测试/旧版直接包一层 result 的形态
        if isinstance(raw.get("result"), dict) and "tasks" not in raw and "formValueVOS" not in raw:
            raw = raw["result"]
        return self._parse_detail(instance_id, raw)

    def _parse_detail(self, instance_id: str, raw: dict) -> ApprovalDetail:
        """解析钉钉审批实例详情为通用模型（真实字段优先，兼容旧字段名）。"""
        forms = _pick(raw, "formValueVOS", "formComponentValues",
                      "form_component_values", default=[]) or []
        form_fields: list[dict] = []
        for f in forms:
            if not isinstance(f, dict):
                continue
            key = str(_pick(f, "name", "key", "componentName", default="") or "")
            val = _pick(f, "value", "componentValue", default="")
            if isinstance(val, (list, dict)):
                val = str(val)
            elif val is None:
                val = ""
            form_fields.append({"key": key, "value": str(val)})

        nodes: list[ApprovalNode] = []
        for t in (_pick(raw, "tasks", default=[]) or []):
            if not isinstance(t, dict):
                continue
            status = str(_pick(t, "taskStatus", "status", default="") or "").upper()
            if status not in _ACTIVE_TASK_STATUSES:
                continue
            nodes.append(ApprovalNode(
                name=str(_pick(t, "activityName", "activity_name", "name", default="") or ""),
                status=status,
                approver_id=_user_id_of(t),
                task_id=str(_pick(t, "taskId", "taskid", "task_id", default="") or ""),
            ))

        # 审批备注：取操作记录里最新的非空 remark
        remark = ""
        for rec in reversed(_pick(raw, "operationRecords", "operation_records",
                                  default=[]) or []):
            if isinstance(rec, dict) and _pick(rec, "remark"):
                remark = str(_pick(rec, "remark"))
                break

        # 标题：可读字段优先；processInstanceTitle 若等于实例 ID 则不可用
        title = str(_pick(raw, "title", default="") or "").strip()
        if not title:
            pit = str(_pick(raw, "processInstanceTitle", default="") or "").strip()
            if pit and pit != instance_id:
                title = pit
        if not title and form_fields:
            title = self._title_from_form_fields(form_fields)
        if not title:
            title = self._title_from_records(instance_id)

        return ApprovalDetail(
            instance_id=instance_id,
            title=title,
            initiator_id=str(_pick(raw, "originatorUserid", "originatorUserId",
                                   "originator_user_id", default="") or ""),
            initiator_name=str(_pick(raw, "originatorDisplayName",
                                     "originatorUserName", "originatorName",
                                     "originator_display_name", default="") or ""),
            status=str(_pick(raw, "status", default="") or ""),
            form_fields=form_fields,
            current_nodes=nodes,
            remark=remark,
        )

    def find_instance_id(self, title_query: str) -> str:
        """按标题在「待我处理」列表中反查实例 ID（找不到返回空串）。"""
        query = (title_query or "").strip()
        if not query:
            return ""
        end = datetime.now().astimezone()
        start = end - timedelta(days=_PENDING_LOOKBACK_DAYS)
        start_s = start.isoformat(timespec="seconds")
        end_s = end.isoformat(timespec="seconds")
        items: list[dict] = []
        for page in (1, 2, 3):
            try:
                batch = self.dws.oa_approval_list_pending(
                    start_s, end_s, query=query, page=page, limit=20)
            except _QUERY_ERRORS as e:
                logger.warning("[钉钉审批] 标题反查失败: %s", e)
                break
            if not isinstance(batch, list) or not batch:
                break
            items.extend(x for x in batch if isinstance(x, dict))
            if len(batch) < 20:
                break
        # 优先标题包含查询词的条目，其次退回服务端过滤后的第一条
        matched = None
        for it in items:
            title = str(_pick(it, "title", default="") or "")
            massage = str(_pick(it, "formMassage", "formMessage", default="") or "")
            if query in title or query in massage:
                matched = it
                break
        chosen = matched or (items[0] if items else None)
        if not isinstance(chosen, dict):
            return ""
        return str(_pick(chosen, "processInstanceId", "process_instance_id",
                         "instanceId", "procInstId", default="") or "")

    def resolve_user(self, name: str) -> list[TransferTarget]:
        try:
            users = self.dws.contact_user_search(name)
        except _QUERY_ERRORS as e:
            logger.warning("[钉钉审批] 通讯录搜索失败: %s", e)
            return []
        targets = []
        for u in users or []:
            if not isinstance(u, dict):
                continue
            uid = _user_id_of(u)
            if not uid:
                continue
            targets.append(TransferTarget(
                user_id=uid,
                name=str(_pick(u, "name", default="") or ""),
                title=str(_pick(u, "title", default="") or ""),
            ))
        return targets

    def list_transferable_tasks(self, instance_id: str) -> list[ApprovalNode]:
        """列出该实例下**属于当前登录用户**且待处理的任务。

        真实 detail.tasks 混合了所有节点/所有审批人的任务（含已完成的），
        必须同时满足：taskStatus 属于进行中、taskResult 为空/NONE、userId == 当前用户。
        """
        self._last_instance_id = instance_id
        self.no_task_reason = ""
        uid = self._current_user_id()
        if not uid:
            self.no_task_reason = "无法获取当前钉钉登录用户身份，无法确认哪些任务属于你"
            return []
        try:
            raw = self.dws.oa_approval_detail(instance_id)
        except _QUERY_ERRORS as e:
            logger.warning("[钉钉审批] 查询审批详情失败: %s", e)
            self.no_task_reason = f"查询审批详情失败：{e}"
            return []
        if not isinstance(raw, dict):
            self.no_task_reason = "审批详情获取失败或实例不存在"
            return []
        tasks_raw = raw.get("tasks")
        if not isinstance(tasks_raw, list):
            self.no_task_reason = "审批详情未返回 tasks，无法判断任务归属（dws tasks 接口仅返回任务 ID）"
            return []

        nodes: list[ApprovalNode] = []
        for t in tasks_raw:
            if not isinstance(t, dict):
                continue
            task_id = str(_pick(t, "taskId", "taskid", "task_id", default="") or "").strip()
            if not task_id:
                continue
            status = str(_pick(t, "taskStatus", "status", default="") or "").upper()
            task_result = str(_pick(t, "taskResult", default="") or "").upper()
            task_user = _user_id_of(t)
            if status and status not in _ACTIVE_TASK_STATUSES:
                continue
            if task_result and task_result not in ("NONE", ""):
                continue
            if task_user != uid:
                continue
            nodes.append(ApprovalNode(
                name=str(_pick(t, "activityName", "activity_name", "name", default="") or ""),
                status=status or "RUNNING",
                approver_id=task_user,
                task_id=task_id,
            ))
        if not nodes:
            self.no_task_reason = (
                "该审批当前没有待你处理的任务（可能已办结，或待处理任务在其他审批人名下）")
        return nodes

    # ------------------------------------------------------------------
    # 执行类
    # ------------------------------------------------------------------

    def _verify_redirect(self, task_id: str, target: TransferTarget) -> bool | None:
        """写后回读：确认真实任务归属已从当前用户变更为目标人。

        返回 True=已变更到目标人；False=仍在当前用户名下（视为失败）；
        None=回读信息不足（不据此判失败）。
        """
        inst_id = self._last_instance_id
        if not inst_id:
            return None
        try:
            raw = self.dws.oa_approval_detail(inst_id)
        except _QUERY_ERRORS as e:
            logger.warning("[钉钉审批] 转交后回读详情失败: %s", e)
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
            return None
        uid = self._current_user_id()
        for t in raw["tasks"]:
            if not isinstance(t, dict):
                continue
            if str(_pick(t, "taskId", "taskid", "task_id", default="") or "").strip() != task_id:
                continue
            new_owner = _user_id_of(t)
            if target.user_id and new_owner == target.user_id:
                return True
            if uid and new_owner == uid:
                return False
            # 任务已不在当前用户名下、但归属人不是目标人：不武断判失败，按已离开本人处理
            if new_owner and new_owner != uid:
                return True
            return None
        return None

    def transfer_task(self, task_id: str, target: TransferTarget,
                      remark: str = "") -> tuple[bool, str]:
        """执行转交并解读钉钉真实回执，写后回读复核。不抛异常。"""
        try:
            data = self.dws.oa_approval_redirect_task(
                task_id=task_id, to_actioner_id=target.user_id, remark=remark)
        except (IMAdapterError, OSError, ValueError, TypeError) as e:
            logger.warning("broad except swallowed in transfer_task() @ src/approval/dingtalk.py:"
                           "transfer_task, see exc_info", exc_info=True)
            return False, f"钉钉转交接口调用失败：{e}"

        if not isinstance(data, dict):
            return False, f"钉钉返回了无法解析的结果：{data!r}"

        # dry-run 预览（全局 dry_run 配置开启时不真实执行，必须如实说明未执行）
        if data.get("dryRun") or data.get("dry_run"):
            return False, "当前为干跑模式（dry_run），转交命令未真实执行"

        if data.get("success") is False:
            reason = data.get("error") or data.get("message") or data.get("errorMessage") or "未知原因"
            return False, f"钉钉拒绝转交：{reason}"

        errcode = data.get("errcode", data.get("errorCode"))
        if errcode not in (None, 0, "0"):
            reason = data.get("errorMessage") or data.get("errmsg") or f"errcode={errcode}"
            return False, f"钉钉拒绝转交：{reason}"

        result = data.get("result")
        if isinstance(result, dict):
            if result.get("result") is False or result.get("success") is False:
                reason = (result.get("message") or result.get("errorMessage")
                          or result.get("error") or "平台校验未通过")
                return False, f"钉钉拒绝转交：{reason}"

        verified = self._verify_redirect(task_id, target)
        if verified is False:
            return False, (f"钉钉接口返回成功，但回读复核发现任务 {task_id} 仍在当前用户名下，"
                           "转交未生效")
        if verified is True:
            return True, f"钉钉已确认转交成功（已回读复核：任务 {task_id} 已归属 {target.name}）"
        return True, f"钉钉已确认转交成功（任务 {task_id}，回读未能复核归属）"
