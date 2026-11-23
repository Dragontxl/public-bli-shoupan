"""交易日判定：复用源项目的「东方财富财经早餐存在性」逻辑。

与 analyz_panzh / analyz_lhb / analyz_shpan 的 trading_day.py 思路一致，
但这里的匹配按「东方财富财经早餐」条目的 showTime 日期精确匹配（含年份），
避免子串 `{M月D日}` 匹配到往年同月同日的早餐造成误判。

某日存在「东方财富财经早餐」且 showTime 为当日，即代表为交易日
（周一至周五，节假日无早餐）。非交易日源项目不会生成/上传产物，
故发布项目应跳过，避免空等后失败。
"""
import json
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

_EASTMONEY_BREAKFAST_API = (
    "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
    "?client=web&biz=web_news_col&column=1207&order=1&needInteractData=0"
    "&page_index={page_index}&page_size={page_size}&req_trace={trace}&"
    "fields=code,showTime,title,mediaName,summary,image,url,uniqueUrl,Np_dst"
    "&types=1,20&callback=_emcb"
)
_EASTMONEY_BREAKFAST_HEADERS = dict(HEADERS)
_EASTMONEY_BREAKFAST_HEADERS.update({"Referer": "https://stock.eastmoney.com/a/czpnc.html"})

PAGE_SIZE = 150  # 与源项目一致：盘后新闻较多，范围扩大到 150 条
MAX_PAGES = 3    # 仍取不到时最多再翻 2 页兜底
_TIMEOUT = 15

_BREAKFAST_TITLE_KEY = "东方财富财经早餐"


def _today_ymd() -> str:
    """北京时间日期 YYYY-MM-DD。"""
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def _parse_response(text: str) -> list:
    t = text.strip()
    if t.startswith("_emcb("):
        t = t[6:]
    if t.endswith(");"):
        t = t[:-2]
    elif t.endswith(")"):
        t = t[:-1]
    data = json.loads(t)
    return (data.get("data") or {}).get("list", []) or []


def find_eastmoney_breakfast(ymd: str) -> bool:
    """东方财富财经早餐存在性校验（按 showTime 日期精确匹配）。命中返回 True。"""
    for page in range(1, MAX_PAGES + 1):
        api = _EASTMONEY_BREAKFAST_API.format(
            page_index=page, page_size=PAGE_SIZE, trace=uuid.uuid4()
        )
        try:
            resp = requests.get(api, headers=_EASTMONEY_BREAKFAST_HEADERS, timeout=_TIMEOUT)
            items = _parse_response(resp.text)
        except Exception as e:  # noqa: BLE001
            print(f"[TRADING] 东方财富早餐接口解析失败(第{page}页): {e}")
            continue
        for it in items:
            show = (it.get("showTime") or "")
            title = (it.get("title") or "")
            if show[:10] == ymd and _BREAKFAST_TITLE_KEY in title:
                return True
        if len(items) < PAGE_SIZE:
            # 已到末页仍无命中，无需继续翻页
            break
    return False


def is_trading_day(ymd: str = None) -> bool:
    """是否存在当日「东方财富财经早餐」即代表为交易日。"""
    ymd = ymd or _today_ymd()
    try:
        return find_eastmoney_breakfast(ymd)
    except Exception as e:  # noqa: BLE001
        print(f"[TRADING] 交易日判定失败（按非交易日处理）: {e}")
        return False


if __name__ == "__main__":
    print("交易日判定:", is_trading_day())
