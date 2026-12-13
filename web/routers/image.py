"""图片签名 Token 与图片服务路由。

从 `web/api.py` 抽取（原 639–693 行），业务逻辑不变。
- _IMG_TOKEN_SECRET / _make_image_token / _verify_image_token 随迁（仅本路由使用）。
- _get_cfg 经 `import web.api as _api` 做属性访问。
- 设计：前端经已认证的 /api/image-token 领 token，拼到 <img src> 的 ?it= 参数；
  因浏览器不会自动带 Authorization 头，图片接口改用一次性短时效签名 token 校验，
  既堵住“免认证读 OCR 截图”的洞，又保持 <img> 可用。
"""

from __future__ import annotations

import asyncio as _asyncio
import base64
import hashlib
import hmac
import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse

import httpx
import logging
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from starlette.concurrency import run_in_threadpool
from PIL import Image

import web.api as _api
from src.paths import get_skill_icons_dir
from src.utils.net import is_ssrf_safe, ssrf_safe_get
from web.security import resolve_safe_ip  # SSRF 防护：白名单 host 仍可能 DNS 重绑定到内网，需钉公网 IP

logger = logging.getLogger(__name__)

router = APIRouter()

# ── 图片缩略图 / WebP（F-H3）────────────────────────────────────────────
# OCR 原图常为数 MB 的 PNG，而前端容器仅 320px，直接原图直出浪费带宽。
# 新增可选查询参数：
#   ?w=<width>   目标最大宽度(px)，等比缩放，不放大；
#   ?fmt=webp|jpeg|png  显式输出格式（缺省按 Accept 协商，浏览器通常 image/webp）。
# 缩略图落盘缓存于 <image_temp_dir>/.thumbs/<rel>__w<w>.<ext>，按原图 mtime 判定新鲜度；
# 删除原图时由 purge_orphan_images 一并清理，避免磁盘泄漏。
_THUMB_DIRNAME = ".thumbs"
_THUMB_MAX_WIDTH = 2000  # 缩略图宽度上限，防滥用
_THUMB_EXT_BY_FMT = {"webp": "webp", "jpeg": "jpg", "jpg": "jpg", "png": "png"}
_THUMB_MEDIA_BY_FMT = {
    "webp": "image/webp",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
}


def _thumb_path(base: Path, rel: str, width: int, fmt: str | None) -> Path:
    """计算缩略图缓存路径：<base>/.thumbs/<rel>__w<width>.<ext>。"""
    ext = _THUMB_EXT_BY_FMT.get((fmt or "webp").lower(), "webp")
    candidate = (base / _THUMB_DIRNAME / rel).with_name(
        (base / _THUMB_DIRNAME / rel).name + f"__w{width}.{ext}"
    )
    return candidate


def _make_thumb(orig: Path, thumb: Path, width: int, fmt: str | None, accept_webp: bool):
    """生成缩略图（阻塞，须在线程池执行）。

    返回 (serve_path, media_type)。无需缩放时（width>=原宽且格式未变）直接回原图路径；
    任何异常回退到原图，保证服务不中断。
    """
    try:
        with Image.open(orig) as im:
            orig_fmt = (im.format or "PNG").lower()
            out_fmt = (fmt or ("webp" if accept_webp else orig_fmt)).lower()
            if out_fmt == "jpg":
                out_fmt = "jpeg"
            orig_w, _ = im.size
            # 不放大；且格式与原图一致 → 直接服务原图
            if width >= orig_w and out_fmt == orig_fmt:
                return (str(orig), _THUMB_MEDIA_BY_FMT.get(orig_fmt, "image/png"))
            # 色彩/透明处理：webp/png 保留 alpha；jpeg 合成白底
            if out_fmt == "jpeg":
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            else:
                im = im.convert("RGBA" if out_fmt in ("webp", "png") else "RGB")
            if width < orig_w:
                ratio = width / float(orig_w)
                im = im.resize((width, max(1, int(im.size[1] * ratio))), Image.Resampling.LANCZOS)
            thumb.parent.mkdir(parents=True, exist_ok=True)
            if out_fmt == "webp":
                im.save(thumb, "WEBP", quality=80, method=4)
            elif out_fmt == "jpeg":
                im.save(thumb, "JPEG", quality=82, optimize=True)
            else:
                im.save(thumb, "PNG", optimize=True)
            return (str(thumb), _THUMB_MEDIA_BY_FMT[out_fmt])
    except Exception:
        logger.warning("broad except swallowed in _make_thumb() @ web/routers/image.py:101, see exc_info", exc_info=True)
        # 不支持的格式/损坏文件 → 回退原图直出
        ext = orig.suffix.lstrip(".").lower()
        return (str(orig), _THUMB_MEDIA_BY_FMT.get(ext, "image/png"))


# 图片签名密钥：不再落盘明文，改为从 web.jwt_secret 派生（消除 clear-text-storage 风险）。
# - 已配置 web.jwt_secret（生产推荐）→ 跨重启稳定，已签发 token 不失效；
# - 未配置 → 与 JWT 自身行为一致，回退为本次进程随机密钥（重启失效，仅开发态）。
# 懒加载 + 进程内缓存，确保 _make_image_token / _verify_image_token 使用同一把密钥。
_IMG_TOKEN_SECRET_CACHE: bytes | None = None


def _get_img_token_secret() -> bytes:
    global _IMG_TOKEN_SECRET_CACHE
    if _IMG_TOKEN_SECRET_CACHE is not None:
        return _IMG_TOKEN_SECRET_CACHE
    from web.auth_middleware import _resolve_jwt_secret

    jwt_secret = _resolve_jwt_secret()
    _IMG_TOKEN_SECRET_CACHE = hmac.new(
        b"linkora-image-token-v1", jwt_secret.encode("utf-8"), hashlib.sha256
    ).digest()
    return _IMG_TOKEN_SECRET_CACHE
_IMG_TOKEN_TTL = 300  # 秒（5 分钟）


def _make_image_token() -> str:
    exp = int(time.time()) + _IMG_TOKEN_TTL
    sig = hmac.new(_get_img_token_secret(), str(exp).encode(), hashlib.sha256).digest()
    return f"{exp}." + base64.urlsafe_b64encode(sig).decode()


def _verify_image_token(token: Optional[str]) -> bool:
    if not token or "." not in token:
        return False
    try:
        exp_s, sig_b64 = token.split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    try:
        sig = base64.urlsafe_b64decode(sig_b64)
    except Exception as e:
        # 安全边界：签名解码失败 fail-closed 拒绝（return False），debug 级记录便于排查伪造/异常 token
        logger.debug("图片 token 签名解码失败（拒绝访问）: %s", e)
        return False
    expected = hmac.new(_get_img_token_secret(), str(exp).encode(), hashlib.sha256).digest()
    return hmac.compare_digest(sig, expected)


@router.get("/api/image-token")
async def issue_image_token(response: Response, request: Request = None):  # type: ignore[reportArgumentType]
    """领取图片访问 token（需 Basic Auth）。

    除返回 JSON 兼容旧前端外，同时下发 HttpOnly Cookie(img_token)。
    新版前端改由 Cookie 携带鉴权、图片 URL 不再含 token，从而保证图片地址
    稳定、浏览器可长期缓存，避免每轮 token 轮换引发整屏图片重复下载。

    Cookie 的 Secure 标记按连接方式推断：仅当请求经 HTTPS 时才置 Secure，
    本地 HTTP（如 localhost 开发）不加，避免图片 Cookie 在明文下被丢弃导致
    图片加载失败（2026-08-31 P3 安全增强）。
    """
    token = _make_image_token()
    secure = bool(request is not None and getattr(request.url, "scheme", "") == "https")
    response.set_cookie(
        "img_token",
        token,
        max_age=_IMG_TOKEN_TTL,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    return {"token": token, "ttl": _IMG_TOKEN_TTL}


@router.get("/api/image/{path:path}")
async def serve_image(
    path: str,
    it: Optional[str] = None,
    w: Optional[int] = None,
    fmt: Optional[str] = None,
    request: Request = None,  # type: ignore[reportArgumentType]
):
    """提供持久化 OCR 图片（签名 token 校验，嵌套子目录如 张三/ocr_xxx.png）。

    鉴权优先级：Cookie(img_token) > ?it= 查询参数（兼容旧前端）。
    图片地址不再随 token 变化 → 可稳定缓存；FileResponse 自带 ETag/Last-Modified
    支持 304 协商，重复访问几乎零字节。

    F-H3 可选参数：
      ?w=<width>   缩略图目标宽度(px)，等比不放大；
      ?fmt=webp|jpeg|png  显式输出格式（缺省按 Accept 协商，浏览器通常 image/webp）。
    两者皆缺 → 原图直出（灯箱放大 / 向后兼容 / 既有测试）。
    """
    token = (request.cookies.get("img_token") if request is not None else None) or it
    if not _verify_image_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired image token")
    try:
        cfg = _api._get_cfg()
        if cfg is None:
            raise HTTPException(status_code=500, detail="Config unavailable")
        base = Path(cfg.poller.image_temp_dir).expanduser().resolve()
        full = (base / path).resolve()
        # 防止路径穿越：严格判定 full 必须位于 base 之内（base 自身或以 base/ 为前缀）
        if full != base and not str(full).startswith(str(base) + os.sep):
            raise HTTPException(status_code=403, detail="Forbidden")
        if not full.exists() or not full.is_file():
            raise HTTPException(status_code=404, detail="Not found")

        # ── F-H3 缩略图 / WebP ──
        width = None
        if w is not None and w > 0:
            width = min(int(w), _THUMB_MAX_WIDTH)
        out_fmt: str | None = None
        if fmt and fmt.lower() in _THUMB_EXT_BY_FMT:
            out_fmt = fmt.lower()
        if width is None and out_fmt is None:
            # 无缩略图请求 → 原图直出（灯箱/向后兼容/既有测试）
            return FileResponse(
                str(full),
                headers={"Cache-Control": "private, max-age=300"},
            )

        # 内容协商：客户端 Accept 含 image/webp 则优先 webp
        accept_webp = False
        if request is not None:
            hdrs = getattr(request, "headers", None)
            if hdrs is not None:
                try:
                    accept_webp = "image/webp" in (hdrs.get("accept", "") or "")
                except TypeError:
                    accept_webp = False

        thumb = _thumb_path(base, path, width or 0, out_fmt or ("webp" if accept_webp else "png"))
        # 新鲜度：原图更新则重建
        if not (thumb.exists() and thumb.stat().st_mtime >= full.stat().st_mtime):
            serve_path, media = await run_in_threadpool(
                _make_thumb, full, thumb, width or 999999, out_fmt, accept_webp
            )
        else:
            ext = thumb.suffix.lstrip(".").lower()
            media = _THUMB_MEDIA_BY_FMT.get(ext, "image/png")
            serve_path = str(thumb)
        return FileResponse(
            serve_path,
            media_type=media,
            headers={"Cache-Control": "private, max-age=300"},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


# ── 外部图片代理（解决 CSP img-src 限制）──────────────────────────────
# SkillHub 技能市场图标托管在 cloudcache.tencent-cloud.com 等外网 CDN，浏览器
# 受 CSP `img-src 'self' data: blob:` 拦截直接加载。后端经白名单代理后，浏览器
# 只同源（self）拉取，规避 CSP 并复用浏览器缓存。
# 安全：仅放行白名单 host（防 SSRF）；https only；响应 content-type 必须 image/*；
# 大小 ≤ 8MB；单请求 ≤ 15s。

_IMAGE_PROXY_ALLOWED_HOSTS: frozenset[str] = frozenset({
    "cloudcache.tencent-cloud.com",
    "tencent-cloud.com",
    "mycloud.com",
    "qcloud.com",
    "cloudcache-1258344699.cos.ap-guangzhou.myqcloud.com",
})
_IMAGE_PROXY_TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)
_IMAGE_PROXY_MAX_BYTES = 8 * 1024 * 1024


@router.get("/api/proxy/image")
async def proxy_image(url: str = ""):
    """代理加载白名单外部图片（CSP 友好）。"""
    if not url:
        raise HTTPException(status_code=400, detail="url 参数必填")
    try:
        parsed = urlparse(url)
    except Exception:
        raise HTTPException(status_code=400, detail="url 格式无效") from None
    if parsed.scheme != "https":
        raise HTTPException(status_code=400, detail="仅支持 https")
    host = (parsed.hostname or "").lower()
    # 白名单后缀匹配：支持子域名（如 xxx.tencent-cloud.com 匹配 tencent-cloud.com）
    allowed = any(host == h or host.endswith("." + h) for h in _IMAGE_PROXY_ALLOWED_HOSTS)
    if not allowed:
        raise HTTPException(status_code=403, detail=f"host 不在白名单: {host}")

    # SSRF 纵深：白名单 host 仍可能经 DNS 重绑定解析到内网 IP，故再解析并钉死
    # 公网 IP，用钉 IP 的 URL 发起请求（Host/SNI 仍为原域名，TLS 校验不降）。
    dest_ip = resolve_safe_ip(host)
    if not dest_ip:
        raise HTTPException(status_code=502, detail="上游地址解析失败或被 SSRF 防护拦截")
    _port = f":{parsed.port}" if parsed.port else ""
    pinned_url = urlunparse(parsed._replace(netloc=f"{dest_ip}{_port}"))

    try:
        # 不跟随重定向（防 SSRF 重定向到非白名单 host）；CDN 直链通常不重定向
        # ssrf-ok: 上行已做 https-only + host 后缀白名单 + resolve_safe_ip 钉死公网 IP
        # + follow_redirects=False，等价且强于统一 guard（见本函数上方注释）
        async with httpx.AsyncClient(timeout=_IMAGE_PROXY_TIMEOUT, follow_redirects=False) as client:
            r = await client.get(
                pinned_url,
                headers={"User-Agent": "Linkora-ImageProxy/1.0", "Host": host},
            )
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail="上游请求失败") from e

    if r.status_code != 200 or r.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"上游返回 {r.status_code}")

    ctype = r.headers.get("content-type", "")
    if not ctype.startswith("image/"):
        raise HTTPException(status_code=502, detail=f"非图片内容: {ctype[:40]}")

    body = r.content
    if len(body) > _IMAGE_PROXY_MAX_BYTES:
        raise HTTPException(status_code=502, detail="图片过大")

    return Response(
        content=body,
        media_type=ctype.split(";")[0].strip() or "application/octet-stream",
        headers={
            "Cache-Control": "public, max-age=86400, immutable",
            "X-Proxy-Source": host,
        },
    )


# ── SkillHub 技能图标本地缓存服务 ──────────────────────────────────────
# 技能安装/同步时将图标下载到 data/skill_icons/<slug_safe>.png 本地存储，
# 彻底摆脱外部云存储 URL 的可用性/认证/签名过期依赖。图标缺失时返回基于
# slug 首字母 + 哈希色的 SVG 兜底图标，不依赖任何外部资源。

def _slug_to_safe_name(slug: str) -> str:
    """将 skill slug 转为安全文件名：去 @、/→-、保留字母数字-_.

    末尾 ``os.path.basename`` 为路径穿越防护兜底：即便上游 slug 含路径分隔符，
    也只保留最后一段，确保拼到 ``get_skill_icons_dir()`` 后不会越界写文件。
    （CodeQL py/path-injection 的显式 sanitizer 触发点。）
    """
    s = slug.lstrip("@").replace("/", "-")
    s = "".join(c for c in s if c.isalnum() or c in "_-") or "default"
    return os.path.basename(s)

def _slug_color(slug: str) -> str:
    """基于 slug 生成稳定的 HSL 色相（同一 slug 始终同色）。"""
    import hashlib as _hl
    h = int(_hl.md5(slug.encode()).hexdigest(), 16) % 360
    return f"hsl({h}, 55%, 50%)"


# 正在下载中的 safe_name 集合，防止并发重复下载
_downloading: set[str] = set()

# 后台任务强引用池。事件循环只持有 task 的弱引用，裸 create_task 的返回值若不
# 保存，任务可能在完成前被 GC（CPython 官方文档明示）。对图标下载而言后果是
# _download_and_release 的 finally 不执行 → safe_name 永远留在 _downloading，
# 该图标此后永久卡在 SVG 兜底、不再重试。故统一经 _spawn_bg 持有引用。
_BG_TASKS: set[_asyncio.Task] = set()


def _spawn_bg(coro) -> _asyncio.Task:
    """派发后台任务并持有强引用，完成后自动移除。"""
    task = _asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


@router.get("/api/skill-icons/{slug}")
async def serve_skill_icon(slug: str):
    """提供 SkillHub 技能图标。

    优先级：本地 PNG 缓存 > 异步触发下载 + SVG 兜底。
    首次请求时若本地无缓存，会自动触发后台下载；下次请求命中 PNG。
    """
    safe = _slug_to_safe_name(slug)
    # os.path.basename 在 sink 拼接处显式净化（CodeQL py/path-injection sanitizer），
    # 与 _slug_to_safe_name 内部兜底构成双重保险，确保拼入路径的只有文件名。
    icon_path = get_skill_icons_dir() / f"{os.path.basename(safe)}.png"
    # icon_path 已用 os.path.basename 净化（只含文件名），且经 _slug_to_safe_name
    # 兜底；CodeQL 不识别 basename 作为 sanitizer，故在此显式抑制。
    # codeql[py/path-injection]
    if icon_path.is_file():
        return FileResponse(
            # codeql[py/path-injection] 同上：icon_path basename 净化后无路径穿越。
            str(icon_path),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400, immutable"},
        )

    # 无本地缓存：尝试获取原始 iconUrl 并异步下载
    raw_url = _lazy_resolve_icon_url(slug, safe)
    if raw_url and safe not in _downloading:
        _downloading.add(safe)
        _spawn_bg(_download_and_release(slug, raw_url, safe))

    # 返回 SVG 兜底图标（首字母 + 哈希色）
    initial = next((c.upper() for c in slug if c.isalnum()), "S")
    color = _slug_color(slug)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"'
        f' viewBox="0 0 64 64">'
        f'<rect width="64" height="64" rx="12" fill="{color}"/>'
        f'<text x="32" y="42" text-anchor="middle" font-size="28"'
        f' font-family="system-ui,sans-serif" font-weight="700"'
        f' fill="#fff">{initial}</text></svg>'
    )
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400, immutable"},
    )


async def _download_and_release(slug: str, raw_url: str, safe: str) -> None:
    """下载图标并释放 _downloading 锁。"""
    try:
        await _download_skill_icon(slug, raw_url)
    finally:
        _downloading.discard(safe)


def _lazy_resolve_icon_url(slug: str, safe: str) -> str | None:
    """懒解析图标原始 URL：先查 _ICON_URL_MAP，若为空则触发排行榜刷新。"""
    from web.dependencies import _get_raw_icon_url

    # 用原始 slug 和 safe_name 分别查
    raw = _get_raw_icon_url(slug) or _get_raw_icon_url(safe)
    if raw:
        return raw

    # _ICON_URL_MAP 为空 → 排行榜数据从未加载，触发异步刷新
    # （不阻塞当前请求，后台填充后后续请求可命中）
    from web.dependencies import _ICON_URL_MAP
    if not _ICON_URL_MAP:
        _spawn_bg(_lazy_fill_icon_url_map())

    return None


async def _lazy_fill_icon_url_map() -> None:
    """后台填充 _ICON_URL_MAP（仅在首次请求且 map 为空时调用）。"""
    try:
        from web.dependencies import _fetch_market_rankings
        await _fetch_market_rankings(force=False)
    except Exception as _e:
        logger.debug("_lazy_fill_icon_url_map 失败，忽略: %s", _e)


async def _download_skill_icon(slug: str, icon_url: str) -> bool:
    """下载技能图标到本地缓存 data/skill_icons/<safe>.png。

    仅处理 http(s) 外链；目标已存在时跳过（幂等）。返回是否成功落盘。
    """
    if not icon_url or not icon_url.startswith(("http://", "https://")):
        return False
    # SSRF 防护：icon_url 来自 SkillHub 排行榜外部元数据，可被投毒指向内网/回环/
    # 链路本地（169.254.169.254 云元数据）。抓取前强制校验目标为公网地址，否则拒绝。
    if not is_ssrf_safe(icon_url):
        logger.warning("[图标] 拒绝下载非公网图标 URL（疑似 SSRF）: %s", icon_url)
        return False
    # slug 来自外部排行榜元数据，视为不可信输入。
    # 三重净化：os.path.basename 剥离目录分隔符 → allowlist 仅留 [A-Za-z0-9_-]
    # （safe_name 在数学上不可能含路径分隔符或 ".."，这是主防线）
    # → os.path.realpath 规范化拼接结果 → 前缀校验兜底，确保 dest 落在图标目录内。
    #
    # 前缀校验务必保持「单个 not startswith → return False」的最简形式：
    # 实测写成 `dest != icons_dir_abs and not dest.startswith(...)` 这种复合条件时，
    # CodeQL 无法将其识别为 barrier guard，py/path-injection 告警消不掉
    # （且前半段恒真——dest 永远是 dir/xxx.png，本就是冗余条件）。
    raw = os.path.basename(slug)
    safe_name = "".join(c for c in raw if c.isalnum() or c in "_-") or "default"
    icons_dir_abs = os.path.realpath(str(get_skill_icons_dir()))
    dest = os.path.realpath(os.path.join(icons_dir_abs, safe_name + ".png"))
    if not dest.startswith(icons_dir_abs + os.sep):
        logger.warning("[图标] 拒绝越界写入（slug 经净化后仍越界）")
        return False
    # 全程保持 dest 为 str 并走 os 路径函数：os.path.realpath() 返回的就是 str，
    # 若包一层 Path(dest) 再调 .is_file()/.write_bytes() 反而会打断后续推导，
    # 且那层包装正是当初 AttributeError 的来源。直接用 os.path.isfile / open 即可。
    if os.path.isfile(dest):
        return True  # 已有缓存，幂等跳过
    try:
        # 复用 net.ssrf_safe_get：解析一次即钉死公网 IP、默认不跟随重定向，
        # 消除 DNS 重绑定 TOCTOU 与重定向 SSRF（与 /api/proxy/image 同源防护）。
        resp = await run_in_threadpool(ssrf_safe_get, icon_url, timeout=15.0)
        if resp.status_code == 200:
            ctype = resp.headers.get("content-type", "")
            if ctype.startswith("image/"):
                with open(dest, "wb") as _f:
                    _f.write(resp.content)
                return True
    except Exception as _e:
        logger.debug("下载技能图标失败，忽略: %s", _e)
    return False


def _skill_icon_local_url(slug: str) -> str | None:
    """若技能图标已本地缓存则返回 /api/skill-icons/<safe> 路径，否则 None。"""
    safe = _slug_to_safe_name(slug)
    if (get_skill_icons_dir() / f"{os.path.basename(safe)}.png").is_file():
        return f"/api/skill-icons/{safe}"
    return None


# ── 主动批量预取图标 ──────────────────────────────────────────────────
# 排行榜数据加载后立即批量下载所有技能图标到本地缓存，确保用户首次打开
# 市场页面时图标已就绪，彻底消除"首次 SVG 兜底→刷新才显示"的体验割裂。

_MAX_CONCURRENT_DOWNLOADS = 8  # 并发下载上限，避免打爆网络


async def prefetch_all_skill_icons(icon_url_map: dict[str, str]) -> None:
    """批量下载所有尚未缓存的技能图标到 data/skill_icons/。

    在后台异步执行，不影响主请求响应。跳过已存在的图标（幂等）。
    """
    to_download: list[tuple[str, str]] = []
    for slug, raw_url in icon_url_map.items():
        if not raw_url or not raw_url.startswith(("http://", "https://")):
            continue
        safe = _slug_to_safe_name(slug)
        # 跳过安全名的反向映射条目（safe→url），只处理真正的 slug
        if safe != slug and slug in icon_url_map and safe in icon_url_map:
            continue
        dest = get_skill_icons_dir() / f"{os.path.basename(safe)}.png"
        if dest.is_file():
            continue
        to_download.append((slug, raw_url))

    if not to_download:
        return

    sem = _asyncio.Semaphore(_MAX_CONCURRENT_DOWNLOADS)

    async def _download_one(slug: str, url: str) -> None:
        async with sem:
            await _download_skill_icon(slug, url)

    tasks = [_download_one(slug, url) for slug, url in to_download]
    await _asyncio.gather(*tasks, return_exceptions=True)
