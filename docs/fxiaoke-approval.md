# 纷享销客审批改派

`transfer_approval` 的 `system=fxiaoke` 分支用于把纷享销客审批任务的处理人转交给同事
（原审批人离职 / 休假等场景），复用 Linkora 已有的审批编排层
（`ApprovalTransferService` + `FXiaokeApprovalProvider`）。

## 1. 配置（`.env`）

```dotenv
FXIAOKE_APP_ID=...
FXIAOKE_APP_SECRET=...
FXIAOKE_PERMANENT_CODE=...
FXIAOKE_CALLER_USER_ID=FSUID_...          # 调用身份，也可用 FXIAOKE_CERTIFICATE
FXIAOKE_APPROVAL_REASSIGN_FN=linkora_approval_reassign__c
```

前三个凭据与 VPN 账号管理项目（`vpn_auto`）共用同一套自建应用，可直接复制其 `.env` 里的值。

## 2. 租户侧 APL 函数

纷享公开 OpenAPI 没有「更换任务处理人」接口，官方支持路径是 APL 函数
`Fx.approval.setApprovalIds(taskId, userList)`（以系统身份 `-10000` 执行更换）。
需在纷享后台新建一个 APL 自定义函数，函数名与 `FXIAOKE_APPROVAL_REASSIGN_FN` 保持一致：

- 入参：一个 `Map` 类型的 `data`，字段为 `taskId`、`userIds`（FSUID 列表）、`opinion`；
- 函数体调用 `Fx.approval.setApprovalIds(data.taskId, data.userIds)`，返回成功。

调用链：Linkora → `POST /cgi/crm/v2/special/function`
（`api_name=<函数名>`，`parameters=[{name: "data", type: "Map", value: {...}}]`）。

## 3. 工具用法

```json
{
  "system": "fxiaoke",
  "instance_id": "INST-EXAMPLE",
  "target_name": "李明",
  "remark": "原处理人离职，转交接手人"
}
```

没有 `instance_id` 时可用 `approval_title`（如流程名「领料单」「销售订单审批」），会在
「当前处理人是我」的进行中任务里匹配实例。

## 4. 权限与校验

- 任务查询：`/cgi/crm/v2/data/query`，`ApprovalTaskObj`
  （`workflow_instance_id`、`state=in_progress`、`candidate_ids` 含当前调用身份）；
- 改派后回读 `ApprovalTaskObj` 确认 `candidate_ids` 已变为目标人，未生效则报失败；
- 执行身份需为 CRM 管理员或具备「变更审批过程处理人」权限的节点处理人；
- 与钉钉侧一致：先只读预检生成预览，用户回复「确认」后带 `confirm_token` 才真正执行。
