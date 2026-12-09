"""价位段（价格分层）定义与判定。

价格一律以人民币元的整数存储；价位段为左闭右开区间 ``[low, high)``，
``high=None`` 表示上不封顶。报告可以携带自定义分段，分析时按曝光时落库的
价格重新分段，因此事后调整边界不会改变原始价格事实。
"""

from app.errors import BusinessError

# 回程车行默认四档：低价 / 中价 / 高价 / 豪华。
DEFAULT_BANDS = [
    {"code": "low", "label": "低价(<8万)", "low": 0, "high": 80_000},
    {"code": "mid", "label": "中价(8-12万)", "low": 80_000, "high": 120_000},
    {"code": "high", "label": "高价(12-20万)", "low": 120_000, "high": 200_000},
    {"code": "premium", "label": "豪华(>=20万)", "low": 200_000, "high": None},
]

DEFAULT_BAND_CODES = [band["code"] for band in DEFAULT_BANDS]

VERSION_ALIASES = {
    "old": "old", "legacy": "old", "v1": "old", "version1": "old",
    "high_price": "old", "high-price": "old", "highprice": "old",
    "high": "old", "old_version": "old", "oldversion": "old",
    "旧版": "old", "旧版本": "old", "旧": "old", "高价版": "old",
    "new": "new", "v2": "new", "version2": "new",
    "low_price": "new", "low-price": "new", "lowprice": "new",
    "low": "new", "new_version": "new", "newversion": "new",
    "新版": "new", "新版本": "new", "新": "new", "低价版": "new",
}


def normalize_version(value):
    """把各种版本写法归一化为 ``old`` / ``new``。"""
    if not isinstance(value, str):
        raise BusinessError("version must be 'old' or 'new'")
    raw = value.strip()
    if raw in VERSION_ALIASES:
        return VERSION_ALIASES[raw]
    key = raw.lower().replace(" ", "_").replace("-", "_")
    if key in VERSION_ALIASES:
        return VERSION_ALIASES[key]
    raise BusinessError("version must be 'old' (旧版) or 'new' (新版)")


def normalize_bands(value):
    """校验并规范化价位段配置；``None`` 使用默认分段。返回新的列表。"""
    if value is None:
        return [dict(band) for band in DEFAULT_BANDS]
    if not isinstance(value, list) or not 1 <= len(value) <= 12:
        raise BusinessError("bands must be a list of 1..12 price segments")
    bands = []
    seen = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise BusinessError(f"bands[{index}] must be an object")
        code = raw.get("code")
        if not isinstance(code, str) or not code.strip() or len(code) > 40:
            raise BusinessError(f"bands[{index}].code must be 1..40 characters")
        code = code.strip()
        if code in seen:
            raise BusinessError(f"duplicate band code: {code}")
        seen.add(code)
        label = raw.get("label", code)
        if not isinstance(label, str) or len(label) > 60:
            raise BusinessError(f"bands[{index}].label must be at most 60 characters")
        low = raw.get("low", 0)
        high = raw.get("high")
        if type(low) is not int or not 0 <= low <= 10**9:
            raise BusinessError(f"bands[{index}].low must be a non-negative integer")
        if high is not None and (type(high) is not int or high <= low or high > 10**9):
            raise BusinessError(f"bands[{index}].high must be null or an integer greater than low")
        bands.append({"code": code, "label": label.strip() or code, "low": low, "high": high})
    bands.sort(key=lambda band: band["low"])
    if bands[0]["low"] != 0:
        raise BusinessError("the first price segment must start at 0")
    if bands[-1]["high"] is not None:
        raise BusinessError("the last price segment must have high=null")
    for previous, current in zip(bands, bands[1:]):
        if previous["high"] is None or previous["high"] != current["low"]:
            raise BusinessError("price segments must be contiguous and non-overlapping")
    return bands


def segment_for(price, bands):
    """返回价格命中的段 code；理论上默认/规范化分段总能命中。"""
    for band in bands:
        high = band["high"]
        if price >= band["low"] and (high is None or price < high):
            return band["code"]
    return "unbucketed"
