"""纷享销客（FXiaoke）集成：OpenAPI 客户端（审批改派 / 通讯录查询）。

凭据与非敏感配置全部从环境变量读取（与 VPN 账号管理项目复用同一套应用凭据）：
- ``FXIAOKE_APP_ID`` / ``FXIAOKE_APP_SECRET`` / ``FXIAOKE_PERMANENT_CODE``（必填）
- ``FXIAOKE_CORP_ID``（可选，token 接口会返回）
- ``FXIAOKE_CALLER_USER_ID``（调用身份 FSUID，可选时尝试从 certificate 解析）
- ``FXIAOKE_APPROVAL_REASSIGN_FN``（审批改派 APL 自定义函数 api_name）
"""
from .client import FxiaokeClient, FxiaokeConfig, FxiaokeError, certificate_user_id

__all__ = [
    "FxiaokeClient",
    "FxiaokeConfig",
    "FxiaokeError",
    "certificate_user_id",
]
