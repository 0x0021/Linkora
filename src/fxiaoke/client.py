"""纷享销客（FXiaoke）OpenAPI 客户端。

复用自 VPN 账号管理项目（vpn_auto/core/fxiaoke.py）的成熟实现，按 Linkora 约定：
- 只用标准库 + requests（经 ``src.utils.net.safe_http_request`` 出站，SSRF 守卫）；
- 认证走「自建应用 + 永久授权码」换 corpAccessToken，缓存并提前 5 分钟刷新；
- 成功判据只看 ``errorCode == 0``，不用 errorMessage 做逻辑判断；
- 日志只打接口路径和 errorCode，绝不打印请求体/凭据。

能力：
- ``list_users`` / ``find_users``：查员工（映射 TransferTarget）；
- ``query_tasks`` / ``get_instance``：查审批任务/实例（ApprovalTaskObj / ApprovalInstanceObj）；
- ``reassign_task``：调 APL 自定义函数改派任务处理人（Fx.approval.setApprovalIds）；
- ``call_function``：通用 APL 函数调用（``/cgi/crm/v2/special/function``）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

from src.utils.net import safe_http_request

log = logging.getLogger(__name__)

# 审批任务对象字段（v2 data/query 实测可用）
_TASK_FIELDS = [
    "_id", "workflow_instance_id", "state", "task_name", "candidate_ids",
    "owner", "object_data_id", "object_api_name", "create_time",
    "name", "workflow_name",
]
_INSTANCE_FIELDS = [
    "_id", "name", "state", "object_api_name", "object_data_id",
    "workflow_id", "workflow_name", "start_time", "end_time",
    "create_time", "owner",
]


class FxiaokeError(RuntimeError):
    """纷享销客接口调用失败 / 配置不完整。"""


@dataclass
class FxiaokeConfig:
    base_url: str = "https://open.fxiaoke.com"
    app_id: str = ""
    app_secret: str = ""
    permanent_code: str = ""
    corp_id: str = ""
    caller_user_id: str = ""
    certificate: str = ""
    root_department_id: str = "999999"
    timeout: int = 20
    verify_tls: bool = True
    approval_reassign_fn: str = ""

    @classmethod
    def from_env(cls) -> "FxiaokeConfig":
        return cls(
            base_url=(os.environ.get("FXIAOKE_BASE_URL") or "https://open.fxiaoke.com").rstrip("/"),
            app_id=os.environ.get("FXIAOKE_APP_ID", "").strip(),
            app_secret=os.environ.get("FXIAOKE_APP_SECRET", "").strip(),
            permanent_code=os.environ.get("FXIAOKE_PERMANENT_CODE", "").strip(),
            corp_id=os.environ.get("FXIAOKE_CORP_ID", "").strip(),
            caller_user_id=os.environ.get("FXIAOKE_CALLER_USER_ID", "").strip(),
            certificate=os.environ.get("FXIAOKE_CERTIFICATE", "").strip(),
            root_department_id=os.environ.get("FXIAOKE_ROOT_DEPARTMENT_ID", "999999").strip() or "999999",
            timeout=int(os.environ.get("FXIAOKE_TIMEOUT", "20") or 20),
            verify_tls=os.environ.get("FXIAOKE_VERIFY_TLS", "true").lower() not in ("0", "false", "no"),
            approval_reassign_fn=os.environ.get("FXIAOKE_APPROVAL_REASSIGN_FN", "").strip(),
        )

    def validate(self) -> None:
        missing = [k for k in ("app_id", "app_secret", "permanent_code") if not getattr(self, k)]
        if missing:
            raise FxiaokeError(
                "纷享销客凭据未配置：" + "/".join(missing)
                + "；请在 .env 设置 FXIAOKE_APP_ID / FXIAOKE_APP_SECRET / FXIAOKE_PERMANENT_CODE"
            )


def certificate_user_id(certificate: str) -> str:
    """只读证书 JWT payload.userId（不验签），用于缺省调用身份。"""
    if not certificate or "." not in certificate:
        return ""
    try:
        payload = certificate.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return str(data.get("userId") or "").strip()
    except (ValueError, TypeError, KeyError, AttributeError):
        return ""


class FxiaokeClient:
    """轻量客户端：token 缓存 + 通讯录 + 审批查询 + APL 函数调用。"""

    def __init__(self, cfg: FxiaokeConfig | None = None, session: Any | None = None):
        self.cfg = cfg or FxiaokeConfig.from_env()
        self.cfg.validate()
        self.session = session
        self._token = ""
        self._corp_id = self.cfg.corp_id
        self._token_expire = 0.0
        self._users: list[dict[str, Any]] = []
        self._users_fetched = 0.0

    # ---------- 底层 ----------
    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.cfg.base_url}{path}"
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}thirdTraceId={uuid.uuid4()}"
        log.info("纷享销客请求 %s", path)  # 不打印 body：含 corpAccessToken
        try:
            if self.session is not None:
                resp = self.session.post(
                    url, json=body, timeout=self.cfg.timeout, verify=self.cfg.verify_tls)
                resp.raise_for_status()
            else:
                # 端点由部署配置决定（默认官方 open.fxiaoke.com，可信），仍走统一 SSRF 守卫
                resp = safe_http_request(
                    "POST", url, json=body, timeout=self.cfg.timeout,
                    verify=self.cfg.verify_tls)
                resp.raise_for_status()
            data = resp.json()
        except FxiaokeError:
            raise
        except Exception as exc:  # noqa: BLE001 - requests 各类异常统一转 FxiaokeError
            raise FxiaokeError(f"纷享销客 {path} 请求失败: {exc}") from exc
        if not isinstance(data, dict):
            raise FxiaokeError(f"纷享销客 {path} 返回格式异常")
        try:
            code = int(data.get("errorCode", -1))
        except (TypeError, ValueError):
            code = -1
        if code != 0:
            raise FxiaokeError(
                f"纷享销客 {path} 失败（errorCode={code}）: {data.get('errorMessage', '')}")
        return data

    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expire:
            return self._token
        body = {
            "appId": self.cfg.app_id,
            "appSecret": self.cfg.app_secret,
            "permanentCode": self.cfg.permanent_code,
        }
        data = self._post("/cgi/corpAccessToken/get/V2", body)
        token = str(data.get("corpAccessToken") or "")
        if not token:
            raise FxiaokeError("纷享销客 token 接口未返回 corpAccessToken")
        self._token = token
        if data.get("corpId"):
            self._corp_id = str(data["corpId"])
        try:
            expires = int(data.get("expiresIn") or 7200)
        except (TypeError, ValueError):
            expires = 7200
        # 官方：0~6600 秒返回同一个 token；提前 5 分钟刷新，避免临界过期
        self._token_expire = time.time() + max(60, expires - 300)
        log.info("纷享销客 token 已刷新（有效期约 %d 秒）", expires)
        return self._token

    def _common(self) -> dict[str, str]:
        return {"corpAccessToken": self._ensure_token(), "corpId": self._corp_id}

    def current_user_id(self) -> str:
        """调用身份 openUserId（FSUID_...）：显式配置优先，其次证书 payload。"""
        uid = (self.cfg.caller_user_id or certificate_user_id(self.cfg.certificate)).strip()
        return uid

    def _require_caller(self) -> str:
        uid = self.current_user_id()
        if not uid:
            raise FxiaokeError(
                "纷享销客调用身份未配置：请在 .env 设置 FXIAOKE_CALLER_USER_ID（FSUID_...）"
                " 或 FXIAOKE_CERTIFICATE")
        return uid

    # ---------- 通讯录 ----------
    def list_users(self, *, force: bool = False) -> list[dict[str, Any]]:
        """拉取全公司员工（root 部门 + fetchChild），缓存 5 分钟。"""
        if not force and self._users and time.time() - self._users_fetched < 300:
            return self._users
        body = {
            **self._common(),
            "departmentId": self.cfg.root_department_id,
            "fetchChild": True,
        }
        data = self._post("/cgi/user/list", body)
        users = data.get("userList") or data.get("userlist") or data.get("users") or []
        if not isinstance(users, list):
            raise FxiaokeError("纷享销客员工列表格式异常")
        self._users = [u for u in users if isinstance(u, dict)]
        self._users_fetched = time.time()
        log.info("纷享销客员工列表 %d 人", len(self._users))
        return self._users

    @staticmethod
    def _is_stopped_user(user: dict[str, Any]) -> bool:
        return bool(user.get("isStop")) or str(user.get("status") or "").upper() in (
            "STOP", "DISABLED", "LEAVE",
        )

    @classmethod
    def _disambiguate(cls, hits: list[dict[str, Any]],
                      job_number: str = "") -> list[dict[str, Any]]:
        """同名多命中时按工号 / 在职状态确定性消歧，无法判定仍返回全部（交上层转人工）。"""
        if len(hits) <= 1:
            return hits
        job = str(job_number or "").strip()
        if job:
            by_job = [u for u in hits
                      if str(u.get("employeeNumber") or "").strip() == job]
            active_job = [u for u in by_job if not cls._is_stopped_user(u)]
            if len(active_job) == 1:
                return active_job
            if len(by_job) == 1:
                return by_job
        active = [u for u in hits if not cls._is_stopped_user(u)]
        if len(active) == 1:
            return active
        return hits

    def find_users(self, name: str, email: str = "",
                   job_number: str = "") -> list[dict[str, Any]]:
        """按邮箱（优先）或姓名精确匹配；多命中按工号 / 在职状态消歧。"""
        users = self.list_users()
        if email:
            target = email.strip().lower()
            hits = [u for u in users
                    if str(u.get("email") or "").strip().lower() == target]
            if hits:
                return self._disambiguate(hits, job_number)
        if not name:
            return []
        target_name = name.strip()
        hits = [
            u for u in users
            if target_name in {
                str(u.get("name") or "").strip(),
                str(u.get("fullName") or "").strip(),
            }
        ]
        return self._disambiguate(hits, job_number)

    def user_id(self, user: dict[str, Any]) -> str:
        return str(user.get("openUserId") or user.get("open_user_id") or "").strip()

    def is_stopped(self, user: dict[str, Any]) -> bool:
        return self._is_stopped_user(user)

    # ---------- 审批查询 ----------
    def _query(self, obj: str, filters: list[dict], fields: list[str],
               limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        body = {
            **self._common(),
            "currentOpenUserId": self._require_caller(),
            "data": {
                "dataObjectApiName": obj,
                "search_query_info": {
                    "offset": offset, "limit": limit,
                    "filters": filters, "fieldProjection": fields,
                },
            },
        }
        data = self._post("/cgi/crm/v2/data/query", body)
        rows = (data.get("data") or {}).get("dataList") or []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def query_tasks(self, *, instance_id: str = "", state: str = "",
                    candidate_id: str = "", limit: int = 200) -> list[dict[str, Any]]:
        """查询审批任务（ApprovalTaskObj）。实测 filter 键为 ``field_values``。"""
        filters: list[dict[str, Any]] = []
        if instance_id:
            filters.append({"field_name": "workflow_instance_id",
                            "operator": "EQ", "field_values": [instance_id]})
        if state:
            filters.append({"field_name": "state", "operator": "EQ",
                            "field_values": [state]})
        if candidate_id:
            filters.append({"field_name": "candidate_ids", "operator": "CONTAINS",
                            "field_values": [candidate_id]})
        out: list[dict[str, Any]] = []
        offset = 0
        page = 100
        while len(out) < limit:
            batch = self._query("ApprovalTaskObj", filters, _TASK_FIELDS,
                                min(page, limit), offset)
            out.extend(batch)
            if len(batch) < page:
                break
            offset += page
        return out[:limit]

    def find_my_pending_tasks(self, limit: int = 200) -> list[dict[str, Any]]:
        """当前调用身份名下进行中的审批任务。"""
        return self.query_tasks(state="in_progress",
                                candidate_id=self._require_caller(), limit=limit)

    def get_instance(self, instance_id: str) -> dict[str, Any]:
        rows = self._query(
            "ApprovalInstanceObj",
            [{"field_name": "_id", "operator": "EQ", "field_values": [instance_id]}],
            _INSTANCE_FIELDS, limit=1)
        return rows[0] if rows else {}

    # ---------- 审批改派 ----------
    def call_function(self, api_name: str, post_id: str,
                      params: dict[str, Any]) -> dict[str, Any]:
        """调用 APL 自定义控制器函数（/cgi/crm/v2/special/function）。

        参数契约：``parameters=[{name: "data", type: "Map", value: params}]``，
        由租户侧 APL 函数按 ``data.taskId / data.userIds / data.opinion`` 读取。
        """
        if not api_name:
            raise FxiaokeError("未指定 APL 函数 api_name")
        body = {
            **self._common(),
            "currentOpenUserId": self._require_caller(),
            "data": {
                "api_name": api_name,
                "postId": post_id,
                "parameters": [{
                    "name": "data",
                    "type": "Map",
                    "value": params,
                }],
            },
        }
        return self._post("/cgi/crm/v2/special/function", body)

    def reassign_task(self, task_id: str, target_user_id: str,
                      remark: str = "") -> dict[str, Any]:
        """把审批任务处理人改为目标人（调租户 APL 改派函数）。

        租户侧函数需调用 ``Fx.approval.setApprovalIds(taskId, [userId])``
        （或 ``Fx.bpm.changeCandidateIds``）。函数 api_name 由环境变量
        ``FXIAOKE_APPROVAL_REASSIGN_FN`` 配置。
        """
        if not task_id or not target_user_id:
            raise FxiaokeError("task_id / target_user_id 不能为空")
        fn = self.cfg.approval_reassign_fn
        if not fn:
            raise FxiaokeError(
                "未配置纷享审批改派函数：请在 .env 设置 FXIAOKE_APPROVAL_REASSIGN_FN"
                "（租户 APL 函数 api_name，内部调用 Fx.approval.setApprovalIds）")
        params = {
            "taskId": str(task_id),
            "userIds": [str(target_user_id)],
            "opinion": remark or "审批人变更",
        }
        return self.call_function(fn, str(task_id), params)
