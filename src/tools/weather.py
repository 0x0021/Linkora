from __future__ import annotations

import datetime
import logging
import math
import os
import threading
import re
import time
import urllib.parse
import urllib.error
from http.client import HTTPException

from src.tools.base import BaseTool
from src.utils.net import ssrf_safe_get

logger = logging.getLogger(__name__)


def _http_get(url: str, timeout: int, retries: int = 3):
    """带重试的 GET，缓解沙箱/代理偶发的 TLS 断连（SSL EOF）。

    出站统一经 ssrf_safe_get（src.utils.net）：先校验 URL 公网可达并钉死 IP，
    杜绝 SSRF DNS 重绑定。
    """
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            return ssrf_safe_get(url, headers=_HEADERS, timeout=timeout, allow_redirects=True)
        except ValueError:
            # SSRF 拦截/DNS 失败不应重试
            raise
        except (urllib.error.URLError, HTTPException, TimeoutError, OSError) as e:
            # 网络/TLS 瞬时错误，重试
            last_err = e
            if attempt < retries - 1:
                time.sleep(0.5 + attempt * 0.5)
    assert last_err is not None
    raise last_err

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# 国内地理编码数据源（不依赖 OpenStreetMap / Nominatim，国内直连可用）：
# 1) 阿里云 DataV.GeoAtlas 行政区划：无需密钥，覆盖省/市/区县中心点，开箱即用；
# 2) 高德 Web 服务 API：可选，配置 AMAP_KEY（或 LINKORA_AMAP_KEY）后精确到街道/楼栋/POI。
_DATAV_BASE = "https://geo.datav.aliyun.com/areas_v3/bound"
_AMAP_GEO_URL = "https://restapi.amap.com/v3/geocode/geo"
# 中央气象台：国内官方预报源，Open-Meteo 不可达时兜底（同样无需密钥）。
_NMC_BASE = "http://www.nmc.cn/rest"

# Open-Meteo 使用的 WMO 天气代码 -> 中文描述
WMO_CODES = {
    0: "晴",
    1: "大致晴朗",
    2: "局部多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛雨",
    53: "毛毛雨",
    55: "大毛雨",
    56: "冻毛雨",
    57: "强冻毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "雷阵雨伴大冰雹",
}

# WMO 代码 -> emoji（用于 markdown 卡片，纯文本装饰，不影响事实）
def _weather_emoji(code: int) -> str:
    if code in (0, 1):
        return "☀️"
    if code == 2:
        return "🌤️"
    if code == 3:
        return "☁️"
    if code in (45, 48):
        return "🌫️"
    if 51 <= code <= 57:
        return "🌦️"
    if 61 <= code <= 67:
        return "🌧️"
    if 71 <= code <= 77:
        return "🌨️"
    if 80 <= code <= 82:
        return "🌧️"
    if code in (85, 86):
        return "🌨️"
    if 95 <= code <= 99:
        return "⛈️"
    return "🌡️"

_CN_WEEKDAY = ["一", "二", "三", "四", "五", "六", "日", "天"]
_WEEKDAY_CN = ["一", "二", "三", "四", "五", "六", "日"]
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
           "七": 7, "八": 8, "九": 9, "十": 10, "两": 2}


def _beaufort(kmh: float) -> str:
    """把风速(km/h)转换为风力等级描述。"""
    if kmh < 1:
        return "0级静风"
    if kmh < 6:
        return "1级软风"
    if kmh < 12:
        return "2级轻风"
    if kmh < 20:
        return "3级微风"
    if kmh < 29:
        return "4级和风"
    if kmh < 39:
        return "5级清风"
    if kmh < 50:
        return "6级强风"
    if kmh < 62:
        return "7级疾风"
    if kmh < 75:
        return "8级大风"
    if kmh < 89:
        return "9级烈风"
    if kmh < 103:
        return "10级狂风"
    if kmh < 118:
        return "11级暴风"
    return "12级飓风"


# 判定为「高概率降水时段」的阈值（通用信号，非通勤专属）
_WET_THRESHOLD = 40


def _derive_wet_windows(hour_probs):
    """由逐小时降水概率推导连续的高概率时段（数据驱动、与场景无关）。

    hour_probs: list of (hour:int, prob:int)。返回 [{start, end, max_prob}]，
    每段为概率 >= _WET_THRESHOLD 的连续小时。工具只给信号，是否「通勤/出游要带伞」
    由 LLM 结合用户问题自行判断。
    """
    windows = []
    run = []
    for hour, prob in sorted(hour_probs, key=lambda x: x[0]):
        if prob < _WET_THRESHOLD:
            if run:
                windows.append(_close_wet_window(run))
                run = []
            continue
        if run and hour == run[-1][0] + 1:
            run.append((hour, prob))
        elif run:
            windows.append(_close_wet_window(run))
            run = [(hour, prob)]
        else:
            run = [(hour, prob)]
    if run:
        windows.append(_close_wet_window(run))
    return windows


def _close_wet_window(run):
    hours = [h for h, _ in run]
    probs = [p for _, p in run]
    return {"start": min(hours), "end": max(hours), "max_prob": max(probs)}


# ── 地点抽取与细粒度地理解析 ─────────────────────────────────
# 用户常把「城市/区/街道/楼栋/POI」混在一句话里（如『杭州市西湖区文三路明天天气』、
# 『北京国贸三期今天下雨吗』）。下面这组正则把尽量完整的地点从原始问句中切出来，
# 而非只抓 2~5 个汉字当城市——这是「能搜具体街道/楼栋」的关键第一步。
_LOC_LEADING_FILLER = re.compile(
    r"^(帮我查一下|帮我查|查一下|查查|帮我看一下|帮我看|问一下|询问|请问|"
    r"我想(知道|查|看|了解)?|看看|搜(索|一下|索)?|了解|告诉我|知道|"
    r"给(我)?(查|看)|帮)\s*"
)
# 终止词：天气/日期/疑问等，切到首个终止词之前即为地点。
# 注意「周」必须后接星期/末才终止，避免误切「周口店」等地名。
_LOC_TERMINATOR = re.compile(
    r"(天气|气温|温度|下雨|降雨|降水|刮风|台风|大风|暴风|打雷|雷电|下雪|下霜|起雾|"
    r"紫外线|带伞|通勤|穿衣|穿|冷|热|怎么样|如何|怎样|情况|"
    r"吗|呢|？|\?|"
    r"今天|明天|后天|大后天|昨天|前天|周末|"
    r"下周|本周|这周|"
    r"下?个?星期|下?个?礼拜|这(个)?星期|这(个)?礼拜|"
    r"周\s*[一二三四五六日天末几]|"
    r"星期\s*[一二三四五六日天末几]|"
    r"礼拜\s*[一二三四五六日天末几]|"
    r"\d+\s*[号日])"
)
# 位于句首的日期短语（地点可能在日期之后，如『周末深圳天气』『下周一到周五某城市天气』）。
# 先从开头剥掉它，再按终止词切地点，避免把日期当成地点或把地点吞掉。
_LOC_LEADING_DATE = re.compile(
    r"^(?:"
    r"今天|明天|后天|大后天|昨天|前天|周末|"
    r"(?:下|本|这)(?:个)?(?:周|星期|礼拜)"
    r"(?:\s*[一二三四五六日天末几]"
    r"(?:\s*(?:到|至|[-—~])\s*(?:周|星期|礼拜)?\s*[一二三四五六日天末几])?)?|"
    r"(?:周|星期|礼拜)\s*[一二三四五六日天末几]"
    r"(?:\s*(?:到|至|[-—~])\s*(?:周|星期|礼拜)?\s*[一二三四五六日天末几])?|"
    r"(?:未来|今后|接下来|近)\s*[一二两三四五六七八九十\d]+\s*天"
    r")\s*"
)

# 地名中暗示「细粒度」的后缀：街道/楼栋/POI/行政区等。命中即视为用户给了具体地点，
# 地理解析时优先选 specific feature（楼栋/街道/POI）而非笼统的城市/省。
_DETAIL_HINT = re.compile(
    r"(路|街|道|大道|号|弄|里|期|幢|栋|楼|大厦|大楼|广场|中心|园|苑|城|花园|"
    r"小区|公寓|大学|学院|学校|医院|站|机场|港口|码头|商场|市场|公园|校区|基地)"
)

def _extract_location_from_query(query: str) -> str:
    """从原始天气问句中切出尽量完整的地点（城市/区/街道/楼栋/POI 均可）。

    仅作「未显式传 location」时的兜底：先去口语填充词（帮我查/请问…），
    再剥掉句首日期短语（地点可能在日期之后，如『周末深圳天气』），
    最后截到首个天气/日期/疑问终止词之前，并清掉尾部『的/，/空格』。
    仍抽空（罕见）则全局去掉关键词、取首个含中文的片段。
    """
    q = (query or "").strip()
    if not q:
        return ""
    q = _LOC_LEADING_FILLER.sub("", q, count=1)
    q = _LOC_LEADING_DATE.sub("", q)
    m = _LOC_TERMINATOR.search(q)
    loc = q[: m.start()] if m else q
    loc = re.sub(r"^[的，, 。.、；; ]+|[的，, 。.、；; ]+$", "", loc)
    if not loc:
        # 兜底：全局去关键词，取首个含中文片段（如『周末深圳』日期被吞后剩『深圳』）
        cleaned = _LOC_TERMINATOR.sub(" ", q)
        for tok in re.split(r"[\s,，。.、；;？?！!]+", cleaned):
            tok = tok.strip()
            if tok and re.search(r"[\u4e00-\u9fa5]", tok):
                return tok
    return loc


def _gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """国内地图坐标（GCJ-02）转 WGS-84，避免与 Open-Meteo 预报网格错位。

    阿里云 DataV 与高德返回的经纬度均为 GCJ-02；偏差约 0.3~0.6 km，
    对天气网格影响很小，但统一坐标系可避免跨源对不齐。
    """
    a = 6378245.0
    ee = 0.00669342162296594323

    def _tlat(x: float, y: float) -> float:
        ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
        ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
        return ret

    def _tlon(x: float, y: float) -> float:
        ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
        ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
        ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
        ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
        return ret

    dlat = _tlat(lon - 105.0, lat - 35.0)
    dlon = _tlon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1 - ee * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((a * (1 - ee)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (a / sqrtmagic * math.cos(radlat) * math.pi)
    return lat - dlat, lon - dlon


_REGION_SUFFIX = re.compile(
    r"(特别行政区|维吾尔自治区|回族自治区|壮族自治区|自治区|自治州|地区|盟|省|市|县|区|旗)$"
)


def _norm_region(name: str) -> str:
    """归一化行政区名，剥掉省/市/区/自治区等后缀（『北京市』→『北京』）。"""
    n = (name or "").strip()
    for _ in range(2):
        n2 = _REGION_SUFFIX.sub("", n)
        if n2 == n:
            break
        n = n2
    return n


def _match_datav_area(areas: list[dict], query: str) -> dict | None:
    """在同级行政区列表中挑与 query 最贴合的一项：完全归一化命中优先，
    其次取 query 中包含的最长行政区名（『北京市海淀区』→『北京市』）。
    """
    norm_q = _norm_region(query)
    if not norm_q:
        return None
    best: dict | None = None
    best_score = 0
    for area in areas:
        nm = _norm_region(area.get("name") or "")
        if not nm:
            continue
        if nm == norm_q:
            score = 1000 + len(nm)
        elif nm in norm_q:
            # 同层候选长度相同时，取在 query 中更靠后的（更贴近用户指定的具体区县）
            score = 500 + len(nm) * 10 + norm_q.find(nm)
        elif len(norm_q) >= 2 and norm_q in nm:
            score = 200 + len(norm_q) * 10
        else:
            continue
        if score > best_score:
            best_score, best = score, area
    return best


def _relaxed_location_candidates(q: str) -> list[str]:
    """详细地点（楼栋/POI）未在 OSM 精确命中时的回退候选：逐级缩短尾串，
    优先保留前缀（城市/区），直到能解析出某个上级地点，避免整条请求失败。"""
    cands: list[str] = []
    if len(q) > 3:
        cands.append(q[:-2])
    if len(q) > 4:
        cands.append(q[:-3])
    cands.append(q[: max(2, len(q) // 2)])
    seen: set[str] = set()
    out: list[str] = []
    for c in cands:
        c = c.strip()
        if c and c not in seen and c != q:
            seen.add(c)
            out.append(c)
    return out


_DATAV_AREA_CACHE: dict[str, tuple[float, list[dict]]] = {}
_DATAV_AREA_TTL = 30 * 24 * 3600  # 行政区划变动极少，缓存 30 天
_DATAV_AREA_LOCK = threading.Lock()


def _load_datav_areas(key: str, timeout: int) -> list[dict]:
    """拉取并缓存阿里云 DataV 行政区划 JSON（如 100000_full / 110000_full）。"""
    now = time.time()
    with _DATAV_AREA_LOCK:
        hit = _DATAV_AREA_CACHE.get(key)
        if hit and now - hit[0] < _DATAV_AREA_TTL:
            return hit[1]
    resp = _http_get(f"{_DATAV_BASE}/{key}.json", timeout)
    resp.raise_for_status()
    features = (resp.json() or {}).get("features") or []
    areas = [f.get("properties") or {} for f in features]
    if not areas:
        raise ValueError("行政区划数据为空")
    with _DATAV_AREA_LOCK:
        if len(_DATAV_AREA_CACHE) > 64:
            _DATAV_AREA_CACHE.clear()
        _DATAV_AREA_CACHE[key] = (now, areas)
    return areas


_DATAV_INDEX_CACHE: tuple[float, list[dict]] | None = None
_DATAV_INDEX_LOCK = threading.Lock()


def _load_datav_city_index(timeout: int) -> list[dict]:
    """建立全国市/区县 -> 所属省份索引（仅在 query 未含省名时按需拉取一次）。

    省级文件 100000_full.json 只有省级条目，用户常直接说『廊坊市』『杭州西湖区文三路』
    而不带省名；并发拉取各省下级表（共约 2MB）后即可反查所属省份，缓存 30 天。
    """
    global _DATAV_INDEX_CACHE
    with _DATAV_INDEX_LOCK:
        if _DATAV_INDEX_CACHE and time.time() - _DATAV_INDEX_CACHE[0] < _DATAV_AREA_TTL:
            return _DATAV_INDEX_CACHE[1]
    provinces = _load_datav_areas("100000_full", timeout)
    from concurrent.futures import ThreadPoolExecutor

    def _fetch(prov: dict) -> list[dict]:
        try:
            return _load_datav_areas(f"{prov.get('adcode')}_full", timeout)
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as e:
            logger.debug("省级下级表拉取失败（%s）: %s", prov.get("name"), e)
            return []

    children: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for items in pool.map(_fetch, provinces):
            children.extend(items)
    with _DATAV_INDEX_LOCK:
        _DATAV_INDEX_CACHE = (time.time(), children)
    return children


def _geocode_datav(city: str, timeout: int) -> dict | None:
    """国内行政区划地理解析（无需密钥）：省 → 市 → 区县逐级下钻取中心点。

    数据源为阿里云 DataV.GeoAtlas，国内直连可用；覆盖全国省市县。
    街道/楼栋/POI 精度需配置 AMAP_KEY 走高德（见 _geocode_amap）。
    """
    try:
        provinces = _load_datav_areas("100000_full", timeout)
        prov = _match_datav_area(provinces, city)
        if not prov:
            # query 未含省名（如『廊坊市』『杭州西湖区文三路』）：由全国市县索引反查省份
            hit = _match_datav_area(_load_datav_city_index(timeout), city)
            if not hit:
                return None
            p_code = str((hit.get("parent") or {}).get("adcode")
                         or (hit.get("acroutes") or [None])[-1])
            for p in provinces:
                if str(p.get("adcode")) == p_code:
                    prov = p
                    break
            if not prov:
                return None
        admin1 = prov.get("name") or ""
        p_code = str(prov.get("adcode") or "")
        is_municipality = admin1 in ("北京市", "上海市", "天津市", "重庆市")
        admin2 = ""
        admin3 = ""
        name = admin1
        feature_type = "province"
        chosen = prov
        try:
            subs = _load_datav_areas(f"{p_code}_full", timeout)
            sub = _match_datav_area(subs, city)
            if sub:
                chosen = sub
                if sub.get("level") == "city":
                    admin2 = sub.get("name") or ""
                    name = admin2
                    feature_type = "city"
                    try:
                        districts = _load_datav_areas(f"{sub.get('adcode')}_full", timeout)
                        dist = _match_datav_area(districts, city)
                        if dist:
                            chosen = dist
                            admin3 = dist.get("name") or ""
                            name = admin3
                            feature_type = "district"
                    except (OSError, HTTPException, ValueError, KeyError, TypeError) as e:
                        logger.debug("区县级行政区划下钻失败（%s）: %s", city, e)
                else:
                    admin3 = sub.get("name") or ""
                    name = admin3
                    feature_type = "district" if is_municipality else (sub.get("level") or "district")
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as e:
            logger.debug("市级行政区划下钻失败（%s）: %s", city, e)
        center = chosen.get("center") or prov.get("center")
        if not center or len(center) < 2:
            return None
        lat, lon = _gcj02_to_wgs84(float(center[1]), float(center[0]))
        return {
            "name": name,
            "feature_type": feature_type,
            "admin1": admin1,
            "admin2": admin2,
            "admin3": admin3,
            "admin4": "",
            "country": "中国",
            "latitude": lat,
            "longitude": lon,
            "source": "datav",
        }
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as e:
        logger.warning("国内行政区划地理解析失败（城市=%s）: %s", city, e)
        return None


def _get_amap_key() -> str:
    """高德 Web 服务密钥（可选）。未配置时跳过高德，直接走国内行政区划解析。"""
    return (os.environ.get("AMAP_KEY") or os.environ.get("LINKORA_AMAP_KEY") or "").strip()


def _geocode_amap(city: str, timeout: int) -> dict | None:
    """高德地理编码（可选增强，精确到街道/楼栋/POI）。

    需配置环境变量 AMAP_KEY（或 LINKORA_AMAP_KEY）；详细地点未命中时逐级缩短回退。
    """
    key = _get_amap_key()
    if not key:
        return None
    try:
        def _search(q: str) -> list[dict]:
            params = urllib.parse.urlencode({"address": q, "key": key, "output": "json"})
            resp = _http_get(f"{_AMAP_GEO_URL}?{params}", timeout)
            resp.raise_for_status()
            return (resp.json() or {}).get("geocodes") or []

        data = _search(city)
        if not data and _DETAIL_HINT.search(city):
            for cand in _relaxed_location_candidates(city):
                data = _search(cand)
                if data:
                    break
        if not data:
            return None
        top = data[0]
        loc = str(top.get("location") or "").split(",")
        if len(loc) != 2:
            return None
        lon, lat = float(loc[0]), float(loc[1])
        lat, lon = _gcj02_to_wgs84(lat, lon)
        province = top.get("province") if isinstance(top.get("province"), str) else ""
        acity = top.get("city") if isinstance(top.get("city"), str) else ""
        district = top.get("district") if isinstance(top.get("district"), str) else ""
        street = top.get("street") if isinstance(top.get("street"), str) else ""
        number = top.get("number") if isinstance(top.get("number"), str) else ""
        name = f"{street}{number}" if street else (district or acity or province or city)
        return {
            "name": name,
            "feature_type": str(top.get("level") or "").lower(),
            "admin1": province,
            "admin2": acity,
            "admin3": district,
            "admin4": street,
            "country": "中国",
            "latitude": lat,
            "longitude": lon,
            "source": "amap",
        }
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as e:
        logger.warning("高德地理解析失败（城市=%s）: %s", city, e)
        return None


# 地理编码缓存（只缓存成功结果 + 带 TTL）。
# 旧实现用 functools.lru_cache 会把瞬时失败(限流/抖动)返回的 None 永久缓存，
# 导致该城市此后永远解析失败、再不重试正常路径。改为「仅成功入缓存」。
_GEO_CACHE: dict[str, tuple[float, dict]] = {}
_GEO_TTL_SECONDS = 7 * 24 * 3600  # 7 天
_GEO_LOCK = threading.Lock()


def _geocode(city: str, timeout: int) -> dict | None:
    """把地名解析为经纬度，尽量细（街道/社区优先），并与预报数据源一致。

    顺序：高德（配置 AMAP_KEY 时可到街道/楼栋/POI）-> 阿里云 DataV 行政区划（省市县，
    无需密钥、国内直连）-> None。彻底移除 OpenStreetMap/Nominatim 依赖。
    成功结果按城市缓存 7 天（带 TTL），减少对第三方地理服务的请求与限流风险；
    失败结果不缓存，下次调用仍会正常重试。
    """
    now = time.time()
    with _GEO_LOCK:
        hit = _GEO_CACHE.get(city)
        if hit and now - hit[0] < _GEO_TTL_SECONDS:
            return hit[1]

    geo = _geocode_amap(city, timeout)
    if geo:
        _geo_store(city, geo, now)
        return geo
    geo = _geocode_datav(city, timeout)
    if geo:
        _geo_store(city, geo, now)
        return geo
    return None


def _geo_store(city: str, geo: dict, now: float) -> None:
    with _GEO_LOCK:
        if len(_GEO_CACHE) > 256:
            _GEO_CACHE.clear()
        _GEO_CACHE[city] = (now, geo)


def _compose_display_name(geo: dict, fallback: str) -> str:
    """由层级地名拼出尽量细的展示名（如「文三路(西湖区, 杭州市, 浙江省)」）。

    由细到粗收集 admin4~admin1，剔除与 name 重复、相互重复，或中文行政后缀
    包含关系（如「北京」⊂「北京市」、「朝阳」⊂「朝阳区」）造成的冗余项。
    """
    name = geo.get("name") or fallback
    levels = []
    for key in ("admin4", "admin3", "admin2", "admin1"):
        v = geo.get(key)
        if not v or v == name or name in v or v in name or v in levels:
            continue
        levels.append(v)
    if not levels:
        return name
    return f"{name}({', '.join(levels)})"


def _fetch_forecast(lat: float, lon: float, days: int, timeout: int) -> dict | None:
    """拉取 Open-Meteo 多日预报（含当前、每日、逐小时降水概率与湿度）。"""
    days = max(1, min(days, 16))
    daily = (
        "weather_code,temperature_2m_max,temperature_2m_min,"
        "apparent_temperature_max,apparent_temperature_min,"
        "precipitation_probability_max,precipitation_probability_mean,"
        "precipitation_sum,rain_sum,precipitation_hours,"
        "wind_speed_10m_max,wind_gusts_10m_max,wind_direction_10m_dominant,"
        "uv_index_max,sunrise,sunset"
    )
    current = (
        "temperature_2m,relative_humidity_2m,apparent_temperature,"
        "weather_code,wind_speed_10m,wind_direction_10m,precipitation"
    )
    params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": "Asia/Shanghai",
        "forecast_days": days,
        "current": current,
        "daily": daily,
        "hourly": "precipitation_probability,temperature_2m,relative_humidity_2m",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    try:
        resp = _http_get(url, timeout)
        resp.raise_for_status()
        return resp.json()
    except (urllib.error.URLError, HTTPException, TimeoutError, ValueError) as e:
        logger.warning("Open-Meteo 预报拉取失败: %s", e)
        return None


# ── 国内预报兜底（中央气象台 nmc.cn，无需密钥） ──────────────
_NMC_CACHE: dict[str, tuple[float, object]] = {}
_NMC_LOCK = threading.Lock()


def _nmc_get_json(path: str, timeout: int, ttl: int) -> object | None:
    """带 TTL 缓存的中央气象台 GET（站点表 7 天，实况/预报 10 分钟）。"""
    now = time.time()
    with _NMC_LOCK:
        hit = _NMC_CACHE.get(path)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        resp = _http_get(f"{_NMC_BASE}{path}", timeout)
        resp.raise_for_status()
        data = resp.json()
    except (urllib.error.URLError, HTTPException, TimeoutError, ValueError) as e:
        logger.warning("中央气象台请求失败（%s）: %s", path, e)
        return None
    with _NMC_LOCK:
        if len(_NMC_CACHE) > 128:
            _NMC_CACHE.clear()
        _NMC_CACHE[path] = (now, data)
    return data


_NMC_WMO_RULES = [
    ("冰雹", 96), ("雷阵雨", 95), ("暴雨", 65), ("大雨", 65), ("中雨", 63),
    ("小雨", 61), ("阵雨", 80), ("雨夹雪", 66), ("大雪", 75), ("中雪", 73),
    ("小雪", 71), ("阵雪", 85), ("雾", 45), ("霾", 45), ("沙尘", 45),
    ("阴", 3), ("多云", 2), ("晴", 0),
]
_NMC_POWER_KMH = [
    ("12级", 118), ("11级", 110), ("10级", 103), ("9级", 95), ("8级", 88),
    ("7级", 75), ("6级", 62), ("5级", 50), ("4级", 39), ("3级", 29),
    ("2级", 18), ("1级", 9), ("微风", 5), ("静风", 0),
]


def _nmc_weather_code(text: str | None) -> int:
    """中央气象台中文天气现象 -> WMO 代码（与 Open-Meteo 卡片共用）。"""
    for kw, code in _NMC_WMO_RULES:
        if kw in (text or ""):
            return code
    return -1


def _nmc_power_to_kmh(power: str | None) -> float | None:
    """中央气象台风力描述 -> km/h 中值（用于复用 _beaufort 展示）。"""
    p = str(power or "").strip()
    if not p or p == "9999":
        return None
    for kw, kmh in _NMC_POWER_KMH:
        if kw in p:
            return float(kmh)
    return None


def _nmc_num(value: object) -> float | None:
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if f < -900 or f > 900 else f


def _nmc_station_id(geo: dict, timeout: int) -> str | None:
    """由解析出的省/市/区县名匹配中央气象台站点 code。"""
    provinces = _nmc_get_json("/province", timeout, 7 * 24 * 3600)
    if not isinstance(provinces, list):
        return None
    prov_q = _norm_region(geo.get("admin1") or geo.get("name") or "")
    prov = None
    for item in provinces:
        if prov_q and _norm_region(item.get("name") or "") == prov_q:
            prov = item
            break
    if not prov:
        return None
    stations = _nmc_get_json(f"/province/{prov.get('code')}", timeout, 7 * 24 * 3600)
    if not isinstance(stations, list):
        return None
    # 优先区县 -> 城市 -> 展示名，先精确后包含
    for key in ("admin3", "admin2", "name"):
        q = _norm_region(geo.get(key) or "")
        if not q:
            continue
        for s in stations:
            if _norm_region(s.get("city") or "") == q:
                return s.get("code")
        for s in stations:
            sc = _norm_region(s.get("city") or "")
            if len(sc) >= 2 and (sc in q or q in sc):
                return s.get("code")
    return None


def _fetch_nmc_forecast(geo: dict, days: int, timeout: int) -> dict | None:
    """Open-Meteo 不可达时的国内预报兜底，输出与 _fetch_forecast 同构的字典。"""
    try:
        sid = _nmc_station_id(geo, timeout)
        if not sid:
            return None
        data = _nmc_get_json(f"/weather?stationid={urllib.parse.quote(str(sid))}", timeout, 600)
        if not isinstance(data, dict):
            return None
        d = data.get("data") or {}
        detail = (d.get("predict") or {}).get("detail") or []
        real = d.get("real") or {}
        if not detail:
            return None
        times, codes, tmaxs, tmins, p_sums, winds = [], [], [], [], [], []
        for item in detail[: max(1, min(days, 16))]:
            date = item.get("date")
            if not date:
                continue
            day = item.get("day") or {}
            night = item.get("night") or {}
            dw = day.get("weather") or {}
            nw = night.get("weather") or {}
            d_text = dw.get("info") if dw.get("info") != "9999" else ""
            n_text = nw.get("info") if nw.get("info") != "9999" else ""
            times.append(date)
            codes.append(_nmc_weather_code(d_text or n_text))
            tmaxs.append(_nmc_num(dw.get("temperature")))
            tmins.append(_nmc_num(nw.get("temperature")))
            p_sums.append(_nmc_num(item.get("precipitation")))
            power = (day.get("wind") or {}).get("power") or (night.get("wind") or {}).get("power")
            winds.append(_nmc_power_to_kmh(power))
        if not times:
            return None
        rw = real.get("weather") or {}
        rwind = real.get("wind") or {}
        current = {
            "temperature_2m": _nmc_num(rw.get("temperature")),
            "apparent_temperature": _nmc_num(rw.get("feelst")),
            "relative_humidity_2m": _nmc_num(rw.get("humidity")),
            "weather_code": _nmc_weather_code(rw.get("info") or ""),
            "wind_speed_10m": _nmc_power_to_kmh(rwind.get("power")) or _nmc_num(rwind.get("speed")),
        }
        return {
            "source": "nmc.cn",
            "daily": {
                "time": times,
                "weather_code": codes,
                "temperature_2m_max": tmaxs,
                "temperature_2m_min": tmins,
                "precipitation_sum": p_sums,
                "wind_speed_10m_max": winds,
            },
            "current": current,
            "hourly": None,
        }
    except (urllib.error.URLError, HTTPException, TimeoutError, ValueError, KeyError, TypeError) as e:
        logger.warning("中央气象台预报拉取失败: %s", e)
        return None


def _parse_cn_number(text: str) -> int | None:
    """解析阿拉伯数字或中文数字（支持 一到十 / 两）。"""
    m = re.search(r"(\d+)", text)
    if m:
        return int(m.group(1))
    # 中文数字：十一~十九 / 十 / 一~九
    if "十" in text:
        if text.strip() == "十":
            return 10
        m2 = re.search(r"([一二三四五六七八九])?十([一二三四五六七八九])?", text)
        if m2:
            tens = 1 if m2.group(1) is None else _CN_NUM[m2.group(1)]
            ones = 0 if m2.group(2) is None else _CN_NUM[m2.group(2)]
            return tens * 10 + ones
    for ch, val in _CN_NUM.items():
        if ch in text:
            return val
    return None


def _parse_date_range(query: str, today: datetime.date) -> tuple[list[datetime.date], str]:
    """解析中文天气问句中的日期范围，返回 (目标日期列表, 范围描述)。

    支持：今天/明天/后天/大后天、周X、下周X、本周X、周X到周Y、下周X到Y、
    未来N天/今后N天/N天、周末、X号/X日。无日期信息时按问题开放度默认 1~3 天。
    """
    q = query or ""
    target_week_offset = None  # None=自动, 0=本周, 1=下周
    if re.search(r"下(个)?(星期|周|礼拜)", q):
        target_week_offset = 1
    elif re.search(r"(本|这)(个)?(星期|周|礼拜)", q):
        target_week_offset = 0

    this_monday = today - datetime.timedelta(days=today.weekday())

    # 1) 相对日：今天/明天/后天/大后天/昨天/前天
    rel_days = []
    if "大后天" in q:
        rel_days.append(today + datetime.timedelta(days=3))
    if "后天" in q:
        rel_days.append(today + datetime.timedelta(days=2))
    if "明天" in q:
        rel_days.append(today + datetime.timedelta(days=1))
    if "今天" in q:
        rel_days.append(today)
    if "前天" in q:
        rel_days.append(today - datetime.timedelta(days=2))
    if "昨天" in q:
        rel_days.append(today - datetime.timedelta(days=1))

    # 2) 周末
    weekend = []
    if "周末" in q:
        # 周日(weekday=6)时当前周末仍在进行，周六应回退到昨天
        if today.weekday() == 6:
            sat = today - datetime.timedelta(days=1)
        else:
            sat = today + datetime.timedelta(days=(5 - today.weekday()) % 7)
        weekend = [sat, sat + datetime.timedelta(days=1)]

    # 3) X号 / X日
    date_of_month = []
    for m in re.finditer(r"(\d{1,2})\s*[号日]", q):
        day = int(m.group(1))
        if 1 <= day <= 31:
            y, mo = today.year, today.month
            if day < today.day:
                mo += 1
                if mo > 12:
                    mo = 1
                    y += 1
            try:
                date_of_month.append(datetime.date(y, mo, day))
            except ValueError as _e:
                logger.debug("日期非法（如 2 月 30 日），跳过: %s", _e)

    # 4) 未来/今后/接下来 N 天
    future_n = None
    fm = re.search(r"(未来|今后|接下来|近)\s*(\d+|[一二两三四五六七八九十]+)\s*天", q)
    if fm:
        n = _parse_cn_number(fm.group(2))
        if n:
            future_n = max(1, min(n, 16))

    # 5) 星期范围（周X 到 周Y）或单个星期
    weekday_mentions = []
    for m in re.finditer(r"(周|星期|礼拜)\s*([一二三四五六日天])", q):
        wd = _CN_WEEKDAY.index(m.group(2))  # 0=周一
        weekday_mentions.append(wd)
    week_dates = []
    if weekday_mentions:
        # 是否成对出现「X到Y」
        range_m = re.search(
            r"(周|星期|礼拜)\s*([一二三四五六日天])\s*(到|至|[-—~])\s*(周|星期|礼拜)?\s*([一二三四五六日天])",
            q,
        )
        if range_m:
            start_wd = _CN_WEEKDAY.index(range_m.group(2))
            end_wd = _CN_WEEKDAY.index(range_m.group(5))
            if target_week_offset is None:
                target_week_offset = 1 if end_wd < today.weekday() else 0
            base = this_monday + datetime.timedelta(weeks=target_week_offset or 0)
            # 若起点已早于今天，顺延一周
            if (base + datetime.timedelta(days=start_wd)) < today:
                base += datetime.timedelta(weeks=1)
            step = 1 if end_wd >= start_wd else -1
            wd = start_wd
            while True:
                week_dates.append(base + datetime.timedelta(days=wd))
                if wd == end_wd:
                    break
                wd += step
        else:
            base = this_monday + datetime.timedelta(weeks=target_week_offset or 0)
            for wd in weekday_mentions:
                d = base + datetime.timedelta(days=wd)
                if target_week_offset is None and d < today:
                    d += datetime.timedelta(weeks=1)
                week_dates.append(d)

    # 汇总所有解析到的日期
    all_dates = []
    all_dates.extend(rel_days)
    all_dates.extend(weekend)
    all_dates.extend(date_of_month)
    all_dates.extend(week_dates)
    # 去重保序
    seen = set()
    all_dates = [d for d in all_dates if not (d in seen or seen.add(d))]

    if future_n is not None:
        all_dates = [today + datetime.timedelta(days=i) for i in range(future_n)]
    elif not all_dates:
        # 无日期信息：开放问题默认 3 天，否则仅今天
        open_ended = any(k in q for k in ("怎么样", "如何", "怎样", "天气", "气温", "温度", "穿", "带伞", "下雨", "情况"))
        n = 3 if open_ended else 1
        all_dates = [today + datetime.timedelta(days=i) for i in range(n)]

    all_dates.sort()
    # 范围描述
    if len(all_dates) == 1:
        d = all_dates[0]
        label = f"{d.month}/{d.day} 周{_WEEKDAY_CN[d.weekday()]}"
    else:
        a, b = all_dates[0], all_dates[-1]
        label = f"{a.month}/{a.day} 周{_WEEKDAY_CN[a.weekday()]} 至 {b.month}/{b.day} 周{_WEEKDAY_CN[b.weekday()]}"
    return all_dates, label


def _label(d: datetime.date) -> str:
    return f"{d.month}/{d.day} 周{_WEEKDAY_CN[d.weekday()]}"


def _build_day_card(day: dict, date_obj: datetime.date, hourly: dict | None) -> dict:
    """由 Open-Meteo 单日数据构造结构化卡片（纯数据 + 通用极端值信号）。

    不在这里写死任何"带伞/穿衣/通勤"类结论——那是 LLM 的职责。
    工具只负责把数据挖全：逐小时降水概率(precip_hourly) 与数据驱动推导的
    高概率降水时段(wet_windows) 都作为原始信号给出，极端数值打上通用阈值信号
    （如高温/大风）。具体建议由 LLM 结合用户实际问题解读，工具不预设场景。
    """
    code = day.get("weather_code", -1)
    desc = WMO_CODES.get(code, "未知")
    tmax = day.get("temperature_2m_max")
    tmin = day.get("temperature_2m_min")
    precip_prob_max = day.get("precipitation_probability_max")
    precip_prob_mean = day.get("precipitation_probability_mean")
    wind = day.get("wind_speed_10m_max")
    gust = day.get("wind_gusts_10m_max")
    uv = day.get("uv_index_max")
    rain_sum = day.get("rain_sum")
    precip_sum = day.get("precipitation_sum")
    precip_hours = day.get("precipitation_hours")
    # 体感温度（新增）
    feels_max = day.get("apparent_temperature_max")
    feels_min = day.get("apparent_temperature_min")
    # 日出日落（新增）
    sunrise = day.get("sunrise")
    sunset = day.get("sunset")

    # 逐小时降水概率与湿度（原始数据，按小时归集，供 LLM 自由解读任何场景）
    precip_hourly = {}
    humidity_hourly = {}
    wet_windows = []
    day_probs = []  # 逐小时降水概率（仅 hourly 存在时填充；提前初始化防 hourly=None 时 UnboundLocalError）
    if hourly:
        times = hourly.get("time") or []
        probs = hourly.get("precipitation_probability") or []
        hums = hourly.get("relative_humidity_2m") or []
        day_prefix = str(date_obj)
        for i, t in enumerate(times):
            if not t.startswith(day_prefix):
                continue
            hour = int(t[11:13])
            if i < len(probs) and probs[i] is not None:
                precip_hourly[hour] = probs[i]
                day_probs.append((hour, probs[i]))
            if i < len(hums) and hums[i] is not None:
                humidity_hourly[hour] = hums[i]
        # 数据驱动推导「高概率降水时段」（与具体场景无关，LLM 自行决定如何解读）
        wet_windows = _derive_wet_windows(day_probs)

    # 降水概率：优先用 Open-Meteo 的 daily 聚合值；若该日 daily 字段为空
    #（API 偶发返回 null，尤其降水量为 0 或预报不确定时），从逐小时概率
    # 回退推导 max/mean，避免字段为空导致下游拿不到数值。
    if precip_prob_max is None and day_probs:
        precip_prob_max = max(p for _, p in day_probs)
    if precip_prob_mean is None and day_probs:
        precip_prob_mean = round(sum(p for _, p in day_probs) / len(day_probs))

    # 从逐小时湿度推导日均值（Open-Meteo 不提供 daily 湿度聚合）
    humidity_mean = None
    if humidity_hourly:
        vals = list(humidity_hourly.values())
        humidity_mean = round(sum(vals) / len(vals))
    elif hourly:
        # 兜底：当日逐小时湿度缺失时，用全量逐小时湿度整体均值
        all_hums = [v for v in (hourly.get("relative_humidity_2m", []) or []) if v is not None]
        if all_hums:
            humidity_mean = round(sum(all_hums) / len(all_hums))

    # 通用极端值信号：按数值阈值打标，与具体天气类型无关，可无限扩展
    alerts = []
    if tmax is not None and tmax >= 35:
        alerts.append("高温")
    if tmin is not None and tmin <= 4:
        alerts.append("低温")
    if (gust is not None and gust >= 50) or (wind is not None and wind >= 39):
        alerts.append("大风")
    if precip_prob_max is not None and precip_prob_max >= 60:
        alerts.append("强降水")
    if uv is not None and uv >= 8:
        alerts.append("强紫外线")

    card = {
        "date": str(date_obj),
        "label": _label(date_obj),
        "weather": desc,
        "weather_code": code,
        "temp_max": f"{tmax}°C" if tmax is not None else "",
        "temp_min": f"{tmin}°C" if tmin is not None else "",
        # 降水信息（分层展示，避免 LLM 混淆「概率」与「量」）
        "precip_prob_max": f"{precip_prob_max}%" if precip_prob_max is not None else "",
        "precip_prob_mean": f"{precip_prob_mean}%" if precip_prob_mean is not None else "",
        "rain_sum": f"{rain_sum}mm" if rain_sum is not None else "",
        "precip_sum": f"{precip_sum}mm" if precip_sum is not None else "",
        "precip_hours": int(precip_hours) if precip_hours is not None else None,
        # 风力
        "wind": _beaufort(wind) if wind is not None else "",
        "wind_gust": f"{gust} km/h" if gust is not None else "",
        # 紫外线
        "uv_index": uv if uv is not None else "",
        # 体感温度（新增）
        "feels_like_max": f"{feels_max}°C" if feels_max is not None else "",
        "feels_like_min": f"{feels_min}°C" if feels_min is not None else "",
        # 湿度（从 hourly 聚合）
        "humidity_mean": f"{humidity_mean}%" if humidity_mean is not None else "",
        # 日出日落（新增）
        "sunrise": _fmt_time(sunrise),
        "sunset": _fmt_time(sunset),
        # 告警
        "alerts": alerts,
        # 逐时数据
        "precip_hourly": precip_hourly,
        "humidity_hourly": humidity_hourly,
        "wet_windows": wet_windows,
    }
    return card


def _fmt_time(t: str | None) -> str:
    """格式化 ISO 时间为 HH:MM（处理 Open-Meteo 返回的 2026-08-03T04:46 格式）。"""
    if not t:
        return ""
    # Open-Meteo 返回 "2026-08-03T04:46"
    if "T" in t:
        return t.split("T")[1]
    return t[:5] if len(t) >= 5 else t


def _build_summary(city: str, range_label: str, cards: list[dict],
                   resolved: list[str]) -> str:
    """生成事实性摘要（不替 LLM 下结论）。

    每行为该日事实数据 + 通用极端值信号；高概率降水时段(wet_windows) 作为
    结构化信号单列一段，由 LLM 结合用户问题自行解读，不绑定通勤等特定场景。
    """
    lines = [f"【{city} {range_label} 天气预报】", ""]
    past = []
    for c in cards:
        if c.get("_past"):
            past.append(c["label"])
            continue
        line = (
            f"{c['label']}：{c['weather']}，"
            f"{c['temp_min']}~{c['temp_max']}"
        )
        # 体感温度（如有）
        if c.get("feels_like_min") and c.get("feels_like_max"):
            line += f"，体感 {c['feels_like_min']}~{c['feels_like_max']}"
        # 降水概率（核心字段，必须明确标注为百分比）
        if c.get("precip_prob_max"):
            line += f"，降水概率 {c['precip_prob_max']}"
        # 降雨量（与概率分开，避免混淆）
        if c.get("rain_sum") and c["rain_sum"] != "0mm":
            line += f"，降雨量 {c['rain_sum']}"
        if c.get("precip_hours") is not None and c["precip_hours"] > 0:
            line += f"，降水时长约 {c['precip_hours']}小时"
        # 湿度
        if c.get("humidity_mean"):
            line += f"，湿度 {c['humidity_mean']}"
        # 风力
        if c.get("wind"):
            line += f"，{c['wind']}"
        if c.get("uv_index") not in (None, "", "0"):
            line += f"，紫外线 {c['uv_index']}"
        alerts = c.get("alerts") or []
        if alerts:
            line += " [" + "][".join(alerts) + "]"
        lines.append(line)

    if past:
        lines.append("")
        lines.append(f"（{ '、'.join(past) } 已过去，无预报数据）")

    # 高概率降水时段（数据驱动，供 LLM 结合用户问题自由解读，不在此下结论）
    wet_days = [c for c in cards if c.get("wet_windows")]
    if wet_days:
        lines.append("")
        lines.append("高概率降水时段：")
        for c in wet_days:
            for w in c["wet_windows"]:
                lines.append(
                    f"  {c['label']}：{w['start']:02d}:00-{w['end']:02d}:00 "
                    f"（最高 {w['max_prob']}%）"
                )

    return "\n".join(lines)


def _build_markdown(city: str, range_label: str, cards: list[dict],
                    current: dict | None, resolved: list[str],
                    source: str = "open-meteo.com") -> str:
    """生成可直接作为回复的 markdown 卡片（渲染为 markdown 消息卡片）。

    与 summary 的区别：summary 是纯文本事实串，markdown 是排版好的卡片正文，
    含标题层级、**加粗**、emoji、列表式明细与极端值告警，更利于在聊天里阅读。
    工具不替 LLM 下结论，告警仅列通用信号（高温/大风等），建议由 LLM 结合问题补述。
    """
    lines = [f"## 🌤 {city}天气 · {range_label}", ""]
    if current:
        lines.append(
            f"**当前** {current.get('weather', '')} "
            f"{current.get('temperature', '')}（体感 {current.get('feels_like', '')}），"
            f"湿度 {current.get('humidity', '')}，{current.get('wind', '')}"
        )
        lines.append("")

    past = [c["label"] for c in cards if c.get("_past")]
    for c in cards:
        if c.get("_past"):
            continue
        icon = _weather_emoji(c.get("weather_code", -1))
        line = f"**{c['label']}** {icon} {c['weather']} {c.get('temp_min', '')}~{c.get('temp_max', '')}"
        lines.append(line)
        detail = []
        # 体感温度
        if c.get("feels_like_min") and c.get("feels_like_max"):
            detail.append(f"体感 {c['feels_like_min']}~{c['feels_like_max']}")
        # 降水概率（核心字段，明确标注）
        if c.get("precip_prob_max"):
            detail.append(f"降水概率 {c['precip_prob_max']}")
        # 降雨量（与概率分开行）
        if c.get("rain_sum") and c["rain_sum"] != "0mm":
            detail.append(f"降雨量 {c['rain_sum']}")
        if c.get("precip_hours") is not None and c["precip_hours"] > 0:
            detail.append(f"降水约 {c['precip_hours']}h")
        # 湿度
        if c.get("humidity_mean"):
            detail.append(f"湿度 {c['humidity_mean']}")
        # 风力
        if c.get("wind"):
            detail.append(c["wind"])
        uv = c.get("uv_index")
        if uv not in (None, "", "0"):
            detail.append(f"紫外线 {uv}")
        # 日出日落
        if c.get("sunrise") and c.get("sunset"):
            detail.append(f"{c['sunrise']}日出 / {c['sunset']}日落")
        if detail:
            lines.append("> " + " · ".join(detail))
        alerts = c.get("alerts") or []
        if alerts:
            lines.append(f"> ⚠️ {' / '.join(alerts)}")

    # 高概率降水时段（数据驱动，供 LLM 自行解读，不绑定通勤等特定场景）
    wet_days = [c for c in cards if c.get("wet_windows")]
    if wet_days:
        lines.append("")
        lines.append("**高概率降水时段**")
        for c in wet_days:
            for w in c["wet_windows"]:
                lines.append(
                    f"> {c['label']}：{w['start']:02d}:00-{w['end']:02d}:00（最高 {w['max_prob']}%）"
                )

    if past:
        lines.append("")
        lines.append(f"_（{ '、'.join(past) } 已过去，无预报数据）_")

    lines.append("")
    lines.append(f"> 来源：{source}")
    return "\n".join(lines)


class WeatherTool(BaseTool):
    name = "get_weather"
    display_name = "查询天气"
    short_description = "查询天气与多日预报（结构化数据，含温度/降水概率(%)/降雨量(mm)/体感温度/湿度/风力/紫外线/逐小时降水概率/日出日落；国内地理编码，支持城市/区县/街道/楼栋/地标定位）"
    description = (
        "查询指定地点的天气与多日预报。预报数据优先 Open-Meteo，国内不可达时自动切中央气象台（nmc.cn），"
        "提供未来最多 16 天的预报，"
        "返回结构化数据：每日天气、最高/最低温、体感温度(feels_like_max/min)、"
        "降水概率(precip_prob_max, 百分比数值)、平均降水概率(precip_prob_mean)、"
        "降雨量(rain_sum, 毫米)、降水量(precip_sum)、降水时长(precip_hours, 小时)、"
        "风力、阵风、紫外线指数、湿度(humidity_mean, 从逐时数据聚合)、日出日落时间，"
        "以及逐小时降水概率(precip_hourly) 与逐小时湿度(humidity_hourly)，"
        "并打上通用极端值信号（高温/低温/大风/强降水/强紫外线）。"
        "重要：precip_prob_max 是降水概率百分比（如 \"65%\"），rain_sum 是累计降雨量毫米数（如 \"4.4mm\"），"
        "两者是不同维度，回复时请分别报告，不要把降雨量当作概率来报。"
        "地理定位全部走国内资源：默认阿里云 DataV 行政区划（无需密钥，覆盖省/市/区县），"
        "配置 AMAP_KEY 时优先高德（可精确到街道/楼栋/POI）；不再依赖国内无法访问的 OpenStreetMap。"
        "也可直接传 lat/lon 精确坐标。若给出的具体楼栋/POI 无精确覆盖，"
        "会自动回退到所在区/城市并在返回 note 中说明。"
        "覆盖'今天/明天/周X/下周X到Y/未来N天/周末/X号'等中文日期表达。"
        "当用户询问天气、气温、下雨、刮风、带伞、通勤、某天天气、冷不冷、热不热、台风、紫外线、出游、户外运动时使用。"
        "注意：本工具只提供数据与极端值信号，不预设任何场景（例如不再固定提醒通勤），"
        "请由你根据用户的实际问法决定该强调什么。"
        "请读取返回的结构化字段（days/current/alerts/precip_hourly/humidity_hourly/wet_windows），结合用户问题"
        "（如'带伞''穿衣''防晒''通勤''出游''户外运动''婚礼外拍'等）自行判断并组织自然语言回复——"
        "工具不替你下结论，按问法筛选关键信息，用通顺的口语化方式回答即可。"
        "建议把用户的原始天气问题整体作为 query 传入，以便精准判断日期范围与需求。"
        "天气回复一律用卡片格式输出：以 <card title=\"🌤 {city}天气 · {range}\"> 开头"
        "（{city} 直接用本工具返回的 city 字段——已尽量细到街道/楼栋/地标，不要笼统成'某城市'；{range} 用返回的 range 字段），"
        "卡片正文首行：若本工具返回 note 非空，先写「> ⚠️ {note}」说明已回退到的定位级别，再列当前实况与每日预报。"
        "这样对话里会以专门天气卡片呈现，'定位地点'醒目展示，便于用户一眼看清查的是哪个具体位置。"
    )
    # 场景关键词统一维护在 IntentRegistry 的 domain.weather（单一真源），
    # 此处仅声明服务类别，路由时自动解析。
    intent_categories = ["domain.weather"]
    parameters = {
        "type": "object",
        "properties": {
            "location": {
                "type": "string",
                "description": (
                    "地点（自由文本，越具体越好）：城市、区、街道、楼栋、地标、POI 均可，"
                    "例如'北京'、'杭州市西湖区文三路'、'上海中心大厦'、'某城市市广阳区'，"
                    "甚至'北京国贸三期'。从用户消息中自动提取完整地点传入，无需询问用户。"
                    "（兼容旧字段 city，二选一即可）"
                ),
            },
            "lat": {
                "type": "number",
                "description": "可选。直接给定纬度（如 30.2741），与 lon 同时提供时跳过地理解析、精确命中该坐标。适用于用户给出精确坐标的场景。",
            },
            "lon": {
                "type": "number",
                "description": "可选。直接给定经度（如 120.1551），与 lat 同时提供时跳过地理解析。",
            },
            "query": {
                "type": "string",
                "description": (
                    "用户的原始天气问题（可选但强烈建议传入），用于判断日期范围与具体需求，"
                    "例如'下周一到周五某城市天气怎么样，上下班需不需要带伞'、'明天北京国贸三期下雨吗'、'周末深圳天气'。"
                    "工具会自动解析'今天/明天/周X/下周X到Y/未来N天/周末/X号'等中文日期表达；"
                    "若未显式传 location，也会尝试从 query 中切出完整地点。"
                ),
            },
        },
        "required": [],
    }

    def __init__(self, timeout: int = 10):
        self.timeout = timeout

    def execute(self, args: dict) -> str | dict:
        # location 优先，兼容旧字段 city
        location = (args.get("location") or args.get("city") or "").strip()
        query = (args.get("query") or "").strip()
        # 未显式传 location 时，从 query 切出尽量完整的地点（而非只截 2~5 字当城市）
        if not location and query:
            location = _extract_location_from_query(query)
        if not location:
            location = "北京"

        today = datetime.date.today()
        dates, range_label = _parse_date_range(query, today)
        # 需要的预报天数（覆盖到最远目标日）
        max_days = (dates[-1] - today).days + 1
        max_days = max(1, min(max_days, 16))

        # 直接坐标：跳过地理解析，精确命中
        lat = args.get("lat")
        lon = args.get("lon")
        if lat is not None and lon is not None:
            try:
                geo = {
                    "name": location or "指定坐标",
                    "feature_type": "coords",
                    "admin1": "", "admin2": "", "admin3": "", "admin4": "",
                    "country": "",
                    "latitude": float(lat), "longitude": float(lon),
                    "source": "coords",
                }
            except (TypeError, ValueError):
                geo = None
        else:
            geo = _geocode(location, self.timeout)
        if not geo:
            return self._fallback(location, query)
        fc = _fetch_forecast(geo["latitude"], geo["longitude"], max_days, self.timeout)
        if not fc:
            # 国内网络下 Open-Meteo 可能不可达，切中央气象台（官方、无需密钥）
            fc = _fetch_nmc_forecast(geo, max_days, self.timeout)
        if not fc:
            return self._fallback(location, query)

        daily = fc.get("daily") or {}
        d_times = daily.get("time", [])
        hourly = fc.get("hourly")
        current = fc.get("current")

        # 建立 date -> day 索引
        day_by_date = {}
        for i, t in enumerate(d_times):
            day_by_date[t] = i

        cards = []
        resolved = []
        for d in dates:
            ds = str(d)
            if d < today:
                cards.append({"label": _label(d), "_past": True, "date": ds})
                continue
            if ds in day_by_date:
                idx = day_by_date[ds]
                day = {k: (daily[k][idx] if idx < len(daily[k]) else None)
                       for k in daily if k != "time"}
                card = _build_day_card(day, d, hourly)
                cards.append(card)
                resolved.append(ds)
            else:
                cards.append({"label": _label(d), "_past": True, "date": ds})

        display_city = _compose_display_name(geo, location)

        # 细粒度地点（含路/楼/大厦等提示）却只解析到城市/区县级：行政区划不含该楼栋/POI，
        # 已回退到上级地点，给出透明提示，避免用户误以为命中了具体楼栋。
        note = ""
        if (_DETAIL_HINT.search(location)
                and geo.get("source") in ("amap", "datav")
                and geo.get("feature_type") in ("city", "state", "administrative",
                                                "county", "region", "province", "district")):
            note = f"未找到精确楼栋/POI，已按区/城市级定位：{display_city}"

        source = fc.get("source") or "open-meteo.com"

        # 当前实况（若今天在范围内）
        current_block = None
        if current:
            c_code = current.get("weather_code", -1)
            current_block = {
                "temperature": f"{current.get('temperature_2m')}°C",
                "feels_like": f"{current.get('apparent_temperature')}°C",
                "weather": WMO_CODES.get(c_code, "未知"),
                "humidity": f"{current.get('relative_humidity_2m')}%",
                "wind": _beaufort(current.get("wind_speed_10m") or 0),
            }

        return {
            "city": display_city,
            "location": location,
            "range": range_label,
            "resolved_dates": resolved,
            "current": current_block,
            "days": [c for c in cards if not c.get("_past")],
            "note": note,
            "source": source,
        }

    def _fallback(self, city: str, query: str) -> dict:
        """国内地理编码 + 国内外双预报源均不可用时的明确失败（不再依赖境外 wttr.in）。"""
        logger.warning("天气服务全部不可用（城市=%s）", city)
        return {"error": f"无法获取 {city} 的天气信息（国内地理编码与预报服务暂不可用）"}
