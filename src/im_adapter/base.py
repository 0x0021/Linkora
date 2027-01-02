"""IM CLI 适配器抽象基类。

把「执行引擎」（拼命令 → subprocess → 解析 JSON → 错误分类 → 退避重试 →
文件下载校验）从具体平台（钉钉 ``dws``）中抽离出来，作为可继承的模板。
平台差异通过以下**钩子方法**注入，子类覆写即可：

====================  =========================================================
钩子                   作用
====================  =========================================================
``_build_command``    把业务 args 拼成完整 CLI 命令（输出格式 / 干跑 / profile 等平台语法）
``_classify_error``    把 CLI 错误文本映射为 ``IMAdapter*`` 异常类
``_make_no_browser_env`` 子进程环境（阻止 OAuth 弹窗等）
``_is_benign_error``   业务级错误是否降级为 debug 日志（如「保密群」）
``_retryable_error_class`` 等 4 个  返回本平台使用的异常类（便于日志 / 类型区分）
====================  =========================================================

能力方法（发消息 / 拉会话 / 上传媒体等）**不在此声明**，由各具体平台适配器实现，
接口契约见 ``src.im_adapter.capabilities.IMCapabilitySkeleton``（含全部方法桩与文档）。

典型用法::

    class MyAdapter(BaseIMAdapter):
        def _build_command(self, args, force_no_dry_run=False): ...
        def _classify_error(self, text): ...

线程安全：用 ``force_no_dry_run`` 局部化干跑参数，**从不修改实例状态**，
因此单个共享实例可被 poller / web / 后台线程安全复用。
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
from typing import Any

from .constants import MAX_DOWNLOAD_SIZE
from .errors import (
    IMAdapterError,
    IMAdapterNonRetryableError,
    IMAdapterPermissionError,
    IMAdapterRetryableError,
    IMAdapterShutdownError,
)

# 重试退避上限（秒）：防止 retries 配置被调大时 2**attempt 指数退避暴涨，
# 长时间阻塞调用线程（原逻辑 wait = min(2 ** attempt, MAX_BACKOFF_SECONDS) 无封顶）。
MAX_BACKOFF_SECONDS = 30

logger = logging.getLogger(__name__)


class BaseIMAdapter:
    """IM CLI 适配器基类：提供通用执行引擎，平台语法通过钩子注入。

    不要直接实例化本类——请继承并实现 ``_build_command`` / ``_classify_error``
    以及各能力方法（参考 ``src/im_adapter/feishu.py`` / ``wecom.py`` 骨架）。
    """

    #: 干跑参数名。钉钉用 ``--dry-run``，部分平台语法不同，可覆写。
    dry_run_flag: str = "--dry-run"

    def __init__(self, cli_path: str = "dws", timeout: int = 30,
                 retries: int = 2, dry_run: bool = True, profile: str = ""):
        self.cli_path = cli_path
        self.timeout = timeout
        self.retries = retries
        self.dry_run = dry_run
        self.profile = profile
        # 子进程环境（阻止 CLI 内部 OAuth 弹窗），具体值由子类 _make_no_browser_env 决定
        self._no_browser_env: dict[str, str] = self._make_no_browser_env()

    # ------------------------------------------------------------------
    # 可覆写钩子
    # ------------------------------------------------------------------

    def _make_no_browser_env(self) -> dict[str, str]:
        """构造无浏览器弹窗的子进程环境（通用版）。平台可覆写以追加专属变量。"""
        return {
            **os.environ,
            "BROWSER": "/bin/echo",
            "BROWSER_NON_INTERACTIVE": "1",
        }

    def _build_command(self, args: list[str], *,
                       force_no_dry_run: bool = False) -> list[str]:
        """把业务参数拼成完整 CLI 命令（通用版：仅加干跑 / profile）。

        钉钉 / 飞书 / 企微的语法差异很大，请在各子类覆写本方法。
        """
        cmd = [self.cli_path, *list(args)]
        if self.dry_run and not force_no_dry_run:
            cmd.append(self.dry_run_flag)
        if self.profile and "--profile" not in args:
            cmd.extend(["--profile", self.profile])
        return cmd

    @staticmethod
    def _extract_json(output: str) -> Any | None:
        """从 CLI stdout 中提取最后一个合法 JSON 对象/数组。

        某些 CLI（如 lark-cli）会把安装提示、进度条、npm 风格日志等非 JSON
        内容打到 stdout，真正的 JSON 响应夹杂其中。委托给 ``llm_json`` 的
        唯一真源实现 ``extract_last_json``（取最后一次成功解析的对象），
        消除本地的裸 json 解析副本。空输出兼容旧行为返回 ``{}``。
        """
        if not output:
            return {}
        from src.utils.llm_json import extract_last_json
        return extract_last_json(output)

    @staticmethod
    def _extract_cli_failure(data: Any) -> str | None:
        """从 CLI 响应里提取失败原因串；非失败返回 ``None``。

        各平台 CLI 的失败外壳不统一，且同一平台跨版本也会变（如钉钉 dws 在
        v1.0.68-beta.1 把失败外壳从 ``{"success": false, ...}`` 改成
        ``{"ok": false, "outcome": "failure", ...}`` 或裸 ``{"error": {...}}``）。
        若不统一识别，失败会被当成成功原样返回、下游静默取到空结果。

        覆盖三种外壳（飞书/企微的成功响应用 ``errcode``/``code``/``msg``，不含
        ``ok``/``outcome``/嵌套 ``error``，不会被误判）：

        - 旧 dws / 通用：``{"success": false, "error": {...}}``
        - 新 dws      ：``{"ok": false, "outcome": "failure", "error": {...}}``
        - 裸 error    ：``{"error": {...}}``（dws 业务/鉴权错误，exit 0 返回）

        真正原因常只写在 ``error.message`` 里（笼统的 "business error"），细节
        藏在 ``technical_detail``/``reason``/``server_error_code``/``category``/
        ``type``/``subtype``/``code``/``exit_code`` 中——不把这些喂给
        ``_classify_error`` 会让瞬时抖动（TIMEOUT_ERROR 等）被误判为不可重试、
        一次后端抖动就永久失败（见 2026-09-02 线上 dws exit 1 事故）。
        """
        if not isinstance(data, dict):
            return None

        def _fmt(err: Any) -> str | None:
            if not isinstance(err, dict):
                return str(err) if err else None
            parts = [str(err.get("message", "") or "")]
            for key in ("technical_detail", "reason", "server_error_code",
                        "category", "type", "subtype", "code", "exit_code"):
                v = err.get(key)
                if v not in (None, ""):
                    parts.append(f"{key}={v}")
            msg = " | ".join(p for p in parts if p)
            return msg or None

        if data.get("success") is False:
            return _fmt(data.get("error")) or "success=false"
        if data.get("ok") is False or data.get("outcome") == "failure":
            return _fmt(data.get("error")) or "ok=false"
        err = data.get("error")
        if isinstance(err, dict):
            # 空 error({}) 或仅含 null 字段 → 不误判成功
            return _fmt(err)
        return None

    def _classify_error(self, error_msg: str) -> type[IMAdapterError]:
        """把 CLI 错误文本映射为异常类。通用版：一律 ``IMAdapterError``（不可重试）。

        子类应覆写以识别各自平台的「可重试 / 权限 / 不可重试」模式。
        """
        return IMAdapterError

    def _is_benign_error(self, error_msg: str) -> bool:
        """业务级错误是否降级为 debug 日志。通用版：``False``（按 error 记）。"""
        return False

    def _retryable_error_class(self) -> type[IMAdapterRetryableError]:
        return IMAdapterRetryableError

    def _non_retryable_error_class(self) -> type[IMAdapterNonRetryableError]:
        return IMAdapterNonRetryableError

    def _permission_error_class(self) -> type[IMAdapterPermissionError]:
        return IMAdapterPermissionError

    def _base_error_class(self) -> type[IMAdapterError]:
        return IMAdapterError

    def _shutdown_error_class(self) -> type[IMAdapterShutdownError]:
        """子进程被信号终止（Ctrl+C 等关机场景），非可重试。"""
        return IMAdapterShutdownError

    # ------------------------------------------------------------------
    # 通用执行引擎
    # ------------------------------------------------------------------

    def run(self, args: list[str], timeout: int | None = None,
            retries: int | None = None,
            operation: str = "",
            force_no_dry_run: bool = False,
            stdin_text: str | None = None) -> dict:
        """执行一条 CLI 命令，返回解析后的 JSON dict（通用引擎）。

        流程：拼命令 → subprocess → 解析 stdout JSON → 失败按 ``_classify_error``
        抛异常 → 可重试错误指数退避重试。线程安全：干跑靠 ``force_no_dry_run``
        局部化，不触碰实例状态。

        ``stdin_text``：非 None 时作为子进程标准输入喂入（配合命令的 ``--content -``
        之类「从 stdin 读大 JSON」用法，避免命令行参数长度/转义问题；A2UI 卡片走这条）。
        """
        timeout = timeout if timeout is not None else self.timeout
        retries = retries if retries is not None else self.retries
        if retries < 0:
            raise ValueError(f"retries must be >= 0, got {retries}")

        cmd = self._build_command(args, force_no_dry_run=force_no_dry_run)
        last_error: IMAdapterError | None = None
        for attempt in range(retries + 1):
            try:
                logger.debug("正在运行: %s", " ".join(str(x) for x in cmd))
                result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=timeout, encoding="utf-8",
                    env=self._no_browser_env,
                    input=stdin_text,
                )
                if result.returncode != 0:
                    stderr = result.stderr.strip() or result.stdout.strip()
                    if result.returncode < 0:
                        # 负数退出码 = 子进程被信号杀死（如 Ctrl+C 时整个进程组
                        # 收到 SIGINT，lark-cli 被一并终止 → returncode 为 -2）。
                        # 这几乎只发生在父进程退出阶段，属正常关机而非真实故障，
                        # 降级为 debug 且不重试，避免关机时刷满 ERROR 日志。
                        sig = -result.returncode
                        logger.debug("%s 子进程被信号 %d 终止（可能处于关机阶段）: %s",
                                     self.cli_path, sig, stderr)
                        raise self._shutdown_error_class()(
                            f"{self.cli_path} terminated by signal {sig}: {stderr}")
                    error_class = self._classify_error(stderr)
                    raise error_class(f"{self.cli_path} exit {result.returncode}: {stderr}")

                output = result.stdout.strip()
                if not output:
                    return {}

                data = self._extract_json(output)
                if data is None:
                    raise IMAdapterError(
                        f"Failed to parse JSON from {self.cli_path} stdout\n{output[:500]}")

                # 统一失败检测：覆盖 dws 多版本不一致的错误外壳（2026-11-06 dws 升级到
                # v1.0.68-beta.1 后，失败外壳从 {"success": false, ...} 变为
                # {"ok": false, "outcome": "failure", ...} 或裸 {"error": {...}}，
                # success 字段消失 → 旧逻辑不再判失败，CLI 报错被当成成功原样返回、
                # 下游静默取到空结果）。飞书/企微成功响应用 errcode/code/msg，不含
                # ok/outcome/嵌套 error，不会被误判。
                failure_msg = self._extract_cli_failure(data)
                if failure_msg is not None:
                    error_class = self._classify_error(failure_msg)
                    raise error_class(f"{self.cli_path} error: {failure_msg}")

                return data

            except subprocess.TimeoutExpired as err:
                last_error = self._retryable_error_class()(
                    f"{self.cli_path} timeout after {timeout}s")
                if attempt < retries:
                    wait = min(2 ** attempt, MAX_BACKOFF_SECONDS)
                    logger.warning("%s 第 %d 次尝试超时，%d秒后重试",
                                   self.cli_path, attempt + 1, wait)
                    time.sleep(wait)
                else:
                    logger.error("%s 重试 %d 次后失败: 超时", self.cli_path, retries + 1)
                    raise last_error from err

            except self._permission_error_class() as e:
                logger.debug("%s 权限错误（不重试）: %s", self.cli_path, e)
                raise

            except self._non_retryable_error_class() as e:
                logger.debug("%s 不可重试错误: %s", self.cli_path, e)
                raise

            except self._retryable_error_class() as e:
                # 双保险：即便错误被分类为「可重试」，只要命中良性模式（如钉钉保密群、
                # 无权限等业务级错误），也降级为 debug 且不再重试——避免每轮 poller 都
                # 对注定失败的请求做指数退避刷满 ERROR 日志。
                if self._is_benign_error(str(e)):
                    logger.debug("%s 良性错误（不重试，降级）: %s", self.cli_path, e)
                    raise
                last_error = e
                if attempt < retries:
                    wait = min(2 ** attempt, MAX_BACKOFF_SECONDS)
                    logger.debug("%s 第 %d 次尝试失败（可重试）: %s，%d秒后重试",
                                 self.cli_path, attempt + 1, e, wait)
                    time.sleep(wait)
                else:
                    logger.error("%s 重试 %d 次后失败: %s", self.cli_path, retries + 1, e)
                    raise

            except self._shutdown_error_class():
                # 关机阶段子进程被信号杀掉：已按 debug 记过，原样抛出让上层感知中断
                raise

            except self._base_error_class() as e:
                err_str = str(e)
                if self._is_benign_error(err_str):
                    logger.debug("%s 业务错误（降级）: %s", self.cli_path, e)
                else:
                    logger.error("%s 未知错误: %s", self.cli_path, e)
                raise

        raise last_error  # type: ignore[possibly-undefined]  # retry 分支均对 last_error 赋值，但 pyright 在所有 path 分析后仍报可能未绑定

    def _run_download(self, args: list[str], output_path: str,
                      *, timeout: int | None = None,
                      retries: int | None = None,
                      cwd: str | None = None,
                      locate_from_dir: bool = False) -> str:
        """通用文件下载执行器：拼命令 → subprocess → 校验产物非空。

        各平台把「下载命令尾参」作为 ``args`` 传入即可复用重试与文件校验逻辑。
        仅用于会写出本地文件的命令（不受全局 ``dry_run`` 影响，强制真实执行）。

        返回写入的本地文件路径；命令退出非 0 或产物文件不存在 / 为空时抛
        ``IMAdapterError``（或其子类）。

        ``locate_from_dir``：部分 CLI（如 dws v1.0.68+ 的
        ``chat +messages-resource-download``）把 ``--output`` 当作【目标目录】，
        文件以自动命名落在该目录内；此时无法预知最终文件名，故下载后在目录里
        定位「本轮新产生的文件」并把它重命名到 ``output_path``（保留扩展名）。
        """
        timeout = timeout or self.timeout
        retries = retries if retries is not None else self.retries
        cmd = self._build_command(args, force_no_dry_run=True)
        dl_dir = cwd or os.path.dirname(os.path.abspath(output_path)) or "."
        before: set[str] | None = self._snapshot_dir(dl_dir) if locate_from_dir else None
        last_error: IMAdapterError | None = None
        for attempt in range(retries + 1):
            try:
                _result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=timeout, encoding="utf-8",
                    env=self._no_browser_env,
                    cwd=cwd,
                )
                if _result.returncode != 0:
                    stderr = (_result.stderr or _result.stdout or "").strip()
                    if _result.returncode < 0:
                        sig = -_result.returncode
                        logger.debug("%s 下载子进程被信号 %d 终止（可能处于关机阶段）: %s",
                                     self.cli_path, sig, stderr)
                        raise self._shutdown_error_class()(
                            f"{self.cli_path} terminated by signal {sig}: {stderr}")
                    error_class = self._classify_error(stderr)
                    raise error_class(f"{self.cli_path} exit {_result.returncode}: {stderr}")
                # 部分 CLI（dws v1.0.68+）即便 API 失败也返回 0，把错误塞进 stdout
                # JSON（{"error": {...}} 或 {"success": false, "error": {...}}）。
                # 不在此拦截会被误判成「未生成有效文件」，掩盖真实原因（失效的
                # message id / 资源过期 / 鉴权失败等），故先解析 stdout 报真实错误。
                _stdout = (_result.stdout or "").strip()
                if _stdout:
                    _data = self._extract_json(_stdout)
                    if isinstance(_data, dict):
                        _err = _data.get("error")
                        if _err is not None or _data.get("success") is False:
                            _msg = self._format_cli_error(_err if _err is not None
                                                          else _data.get("error", {}))
                            raise self._classify_error(_msg)(
                                f"{self.cli_path} error: {_msg}")
                if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                    pass  # 旧语义：CLI 直接写到 output_path
                elif locate_from_dir:
                    # 新语义：CLI 把文件以自动命名写到 dl_dir，定位后重命名到 output_path
                    produced = self._locate_new_file(dl_dir, before, output_path)
                    if produced:
                        output_path = self._finalize_output(produced, output_path)
                if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
                    raise self._base_error_class()(
                        f"{self.cli_path} 下载未生成有效文件: {output_path}")
                file_size = os.path.getsize(output_path)
                if file_size > MAX_DOWNLOAD_SIZE:
                    raise self._base_error_class()(
                        f"{self.cli_path} 下载文件过大 ({file_size / 1024 / 1024:.1f}MB)，"
                        f"超出 {MAX_DOWNLOAD_SIZE / 1024 / 1024:.0f}MB 限制: {output_path}")
                return output_path
            except subprocess.TimeoutExpired as err:
                last_error = self._retryable_error_class()(
                    f"{self.cli_path} download timeout after {timeout}s")
                if attempt < retries:
                    wait = min(2 ** attempt, MAX_BACKOFF_SECONDS)
                    logger.warning("%s 下载第 %d 次尝试超时，%d秒后重试",
                                   self.cli_path, attempt + 1, wait)
                    time.sleep(wait)
                else:
                    raise last_error from err
            except self._permission_error_class() as e:
                logger.debug("%s 下载权限错误（不重试）: %s", self.cli_path, e)
                raise
            except self._non_retryable_error_class() as e:
                logger.debug("%s 下载不可重试错误: %s", self.cli_path, e)
                raise
            except self._retryable_error_class() as e:
                # 双保险：即便错误被分类为「可重试」，只要命中良性模式（如保密群、
                # 无权限等业务级错误），也降级为 debug 且不再重试。
                if self._is_benign_error(str(e)):
                    logger.debug("%s 下载良性错误（不重试，降级）: %s", self.cli_path, e)
                    raise
                last_error = e
                if attempt < retries:
                    wait = min(2 ** attempt, MAX_BACKOFF_SECONDS)
                    logger.warning("%s 下载第 %d 次失败（可重试）: %s，%d秒后重试",
                                   self.cli_path, attempt + 1, e, wait)
                    time.sleep(wait)
                else:
                    raise
            except self._shutdown_error_class():
                # 关机阶段子进程被信号杀掉：已按 debug 记过，原样抛出
                raise
            except self._base_error_class() as e:
                err_str = str(e)
                if self._is_benign_error(err_str):
                    logger.debug("%s 下载业务错误（降级）: %s", self.cli_path, e)
                else:
                    logger.error("%s 下载未知错误: %s", self.cli_path, e)
                raise
        raise last_error  # type: ignore[possibly-undefined]  # retry 分支均对 last_error 赋值，但 pyright 在所有 path 分析后仍报可能未绑定

    # ------------------------------------------------------------------
    # 下载辅助：目录定位 / 产物重命名 / CLI 错误串拼装
    # ------------------------------------------------------------------

    @staticmethod
    def _snapshot_dir(d: str) -> set[str]:
        """记录目录下已有常规文件名集合（供 locate_from_dir 找「新文件」）。"""
        try:
            if not os.path.isdir(d):
                return set()
            return {n for n in os.listdir(d) if os.path.isfile(os.path.join(d, n))}
        except OSError:
            return set()

    @staticmethod
    def _locate_new_file(d: str, before: set[str] | None,
                         exclude: str) -> str | None:
        """在目录 ``d`` 内找出本轮下载新产生的常规文件（before 快照里没有的）。

        命中多个时取 mtime 最新者。返回其绝对路径；找不到返回 ``None``。
        """
        if not os.path.isdir(d):
            return None
        exclude_name = os.path.basename(exclude)
        candidates: list[tuple[float, str]] = []
        try:
            for name in os.listdir(d):
                if name == exclude_name:
                    continue
                if before is not None and name in before:
                    continue
                p = os.path.join(d, name)
                if not os.path.isfile(p):
                    continue
                candidates.append((os.path.getmtime(p), p))
        except OSError:
            return None
        if not candidates:
            return None
        candidates.sort()
        return candidates[-1][1]

    @staticmethod
    def _finalize_output(produced: str, target: str) -> str:
        """把定位到的产物 ``produced`` 重命名到期望路径 ``target``。

        若 ``target`` 缺扩展名而产物带扩展名（如 dws 自动命名 ``xxx.mp4``），
        则补上扩展名，避免下游按扩展名识别媒体类型时失效。返回最终路径。
        """
        t_ext = os.path.splitext(target)[1]
        s_ext = os.path.splitext(produced)[1]
        if not t_ext and s_ext:
            target = target + s_ext
        if os.path.abspath(produced) != os.path.abspath(target):
            os.replace(produced, target)
        return target

    @staticmethod
    def _format_cli_error(err: Any) -> str:
        """把 CLI 返回的 error 对象拼成可分类诊断串（与 ``run`` 一致）。

        CLI 常在 ``error.message`` 只给笼统的 "business error: success=false"，
        真正原因藏在 ``technical_detail / reason / server_error_code / category /
        code`` 里；不把这些喂给 ``_classify_error`` 会令瞬时错误被误判为不可重试。
        """
        if isinstance(err, dict):
            parts = [str(err.get("message", ""))]
            for key in ("technical_detail", "reason",
                        "server_error_code", "category", "code"):
                v = err.get(key)
                if v:
                    parts.append(f"{key}={v}")
            return " | ".join(p for p in parts if p)
        return str(err)
