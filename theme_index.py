# -*- coding: utf-8 -*-
"""题材索引（2026-12-12）：全市场「个股 ↔ 概念/行业」双向索引

为什么新建
----------
原 theme_board.py 走东财 push2 概念成分接口，本机 push2 长期 RemoteDisconnected，
构建失败后降级成 19 只股票的假索引（data/theme_board.json），导致：
    · pulse 的「题材几家涨停」只剩行业兜底
    · 情报 → 题材 → 个股 的映射根本无从谈起

本模块改走**东财数据中心**（datacenter-web.eastmoney.com，与龙虎榜同域，实测可用）：
    RPT_F10_CORETHEME_BOARDTYPE  全市场 11 万行 / 5674 只 / 576 个概念
一次分页拉取约 9 秒，按天缓存到 data/theme_index.json。

对外只读接口
------------
    ti = instance()
    ti.codes_for("华为昇腾")      -> [("000066","中国长城"), ...]
    ti.themes_for("000066")       -> ["华为鲲鹏", "算力概念", ...]
    ti.names()                    -> 全部（已过滤噪音标签）
    ti.match_names(text)          -> 从一段新闻里找出命中哪些题材名

噪音过滤
--------
融资融券/深股通/富时罗素/机构重仓/连续亏损… 这类"风格标签"不是题材，
保留会让「题材 → 个股」变成全市场扫描，必须剔除（NOISE_PATTERNS）。
"""
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
CACHE_FILE = DATA_DIR / "theme_index.json"

_DATACENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_REPORT = "RPT_F10_CORETHEME_BOARDTYPE"
_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/122 Safari/537.36"}

# 风格/资金/指数标签：不是题材，必须剔除
NOISE_PATTERNS = (
    "融资融券", "深股通", "沪股通", "机构重仓", "基金重仓", "基金减仓", "QFII", "社保重仓",
    "保险重仓", "信托重仓", "券商重仓", "富时", "标准普尔", "MSCI", "沪深300", "中证500",
    "上证50", "创业板综", "深成500", "深证100", "上证180", "科创50", "北证50", "超大盘",
    "破发", "破净", "破增发", "疑似减持", "连续亏损", "最近多板", "昨日", "今日",
    "东方财富热股", "中盘股", "小盘股", "大盘股", "微盘股", "久不分红", "养老金",
    "含GDR", "含H股", "含B股", "AB股", "预盈预增", "预亏预减", "业绩", "送转", "解禁",
    "摘帽", "ST板块", "准ST", "次新", "股权激励", "举牌", "高股息", "低价股", "高价股",
    "活跃股", "高振幅", "含可转债", "转债标的", "AH股", "注册制", "参股新三板",
    "机构调研", "券商相关", "基金持股", "重仓", "增持", "回购", "减持",
    "超跌股", "强势股", "热门股", "人气股", "题材股", "龙头股", "妖股",
)

_CJK = re.compile(r"[\u4e00-\u9fff]")


def is_noise(name):
    """该板块名是否为"风格标签"而非题材。"""
    if not name:
        return True
    s = str(name).strip()
    if not s:
        return True
    for p in NOISE_PATTERNS:
        if p in s:
            return True
    # 纯英文/数字短标签（HS300_ / AIPC 之类）保留 AIPC、CPO 等有意义英文，
    # 但 "_" 结尾或纯数字的丢掉
    if s.endswith("_") or s.isdigit():
        return True
    return False


def _fetch_rows(timeout=25, max_pages=40):
    """分页拉全市场题材归属。返回 list[dict]。"""
    import requests
    rows, page = [], 1
    while page <= max_pages:
        params = {
            "reportName": _REPORT,
            "columns": "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,BOARD_NAME,BOARD_TYPE",
            "pageNumber": page,
            "pageSize": 5000,
            "sortColumns": "SECUCODE",
            "sortTypes": 1,
            "source": "WEB",
            "client": "WEB",
        }
        r = requests.get(_DATACENTER, params=params, headers=_UA, timeout=timeout)
        r.raise_for_status()
        d = r.json()
        data = ((d.get("result") or {}).get("data") or [])
        if not data:
            break
        rows.extend(data)
        if len(data) < 5000:
            break
        page += 1
    return rows


def build_from_rows(rows):
    """纯函数：rows -> 索引 dict（便于单测，不联网）。"""
    by_code, by_name, stocks, kinds = {}, {}, {}, {}
    for r in rows:
        code = str(r.get("SECURITY_CODE") or "").strip()
        name = str(r.get("SECURITY_NAME_ABBR") or "").strip()
        board = str(r.get("BOARD_NAME") or "").strip()
        btype = str(r.get("BOARD_TYPE") or "").strip()
        if not code or not board:
            continue
        # 只收 A 股 6 位代码
        if not (len(code) == 6 and code.isdigit()):
            continue
        if is_noise(board):
            continue
        if code in stocks and stocks[code] != name and not name:
            name = stocks[code]
        stocks[code] = name or stocks.get(code, "")
        lst = by_code.setdefault(code, [])
        if board not in lst:
            lst.append(board)
        cl = by_name.setdefault(board, [])
        if code not in cl:
            cl.append(code)
        kinds[board] = btype or "概念"
    meta = {k: len(v) for k, v in by_name.items()}
    return {
        "updated_at": time.time(),
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "by_code": by_code,
        "by_name": by_name,
        "stocks": stocks,
        "kinds": kinds,
        "meta": meta,
    }


class ThemeIndex:
    def __init__(self):
        self._lock = threading.RLock()
        self._by_code = {}
        self._by_name = {}
        self._stocks = {}
        self._kinds = {}
        self._meta = {}
        self._updated_at = 0.0
        self._state = "init"
        self._err = ""
        self._thread = None
        self._stop = threading.Event()
        self._load()

    # ---------- 缓存 ----------
    def _load(self):
        try:
            if not CACHE_FILE.exists():
                return
            d = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            with self._lock:
                self._by_code = d.get("by_code") or {}
                self._by_name = d.get("by_name") or {}
                self._stocks = d.get("stocks") or {}
                self._kinds = d.get("kinds") or {}
                self._meta = d.get("meta") or {}
                self._updated_at = float(d.get("updated_at") or 0)
                self._state = "ready" if self._by_name else "init"
        except Exception as e:
            print(f"[theme_index] 读缓存失败: {type(e).__name__}: {e}")

    def _save(self):
        try:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE_FILE.with_suffix(".json.tmp")
            payload = {
                "updated_at": self._updated_at,
                "updated": datetime.fromtimestamp(self._updated_at).strftime("%Y-%m-%d %H:%M"),
                "by_code": self._by_code,
                "by_name": self._by_name,
                "stocks": self._stocks,
                "kinds": self._kinds,
                "meta": self._meta,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            tmp.replace(CACHE_FILE)
        except Exception as e:
            print(f"[theme_index] 写缓存失败: {type(e).__name__}: {e}")

    # ---------- 刷新 ----------
    def refresh(self, force=False):
        t0 = time.time()
        try:
            rows = _fetch_rows()
            if len(rows) < 1000:
                raise RuntimeError(f"数据中心返回异常，仅 {len(rows)} 行")
            idx = build_from_rows(rows)
            with self._lock:
                self._by_code = idx["by_code"]
                self._by_name = idx["by_name"]
                self._stocks = idx["stocks"]
                self._kinds = idx["kinds"]
                self._meta = idx["meta"]
                self._updated_at = idx["updated_at"]
                self._state = "ready"
                self._err = ""
            self._save()
            print(f"[theme_index] 构建完成: {len(self._stocks)} 只 / {len(self._by_name)} 题材 "
                  f"/ {len(rows)} 行 / {time.time() - t0:.1f}s")
            return True
        except Exception as e:
            with self._lock:
                self._state = "degraded" if self._by_name else "init"
                self._err = f"{type(e).__name__}: {str(e)[:140]}"
            print(f"[theme_index] 构建失败（沿用旧索引）: {self._err}")
            return False

    def start(self, max_age_hours=20):
        """后台线程：缓存过期则刷新；否则直接就绪。"""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, args=(max_age_hours,),
                                        name="theme-index", daemon=True)
        self._thread.start()

    def _loop(self, max_age_hours):
        age_h = (time.time() - self._updated_at) / 3600 if self._updated_at else 999
        if age_h > max_age_hours:
            self.refresh()
        while not self._stop.wait(3600):
            age_h = (time.time() - self._updated_at) / 3600 if self._updated_at else 999
            if age_h > max_age_hours:
                self.refresh()

    # ---------- 查询 ----------
    def codes_for(self, name, limit=0):
        """题材名 -> [(code, name)]；支持精确 + 包含匹配。"""
        if not name:
            return []
        with self._lock:
            by_name = self._by_name
            stocks = self._stocks
            hits = [name] if name in by_name else []
            if not hits:
                key = str(name).strip()
                hits = [n for n in by_name
                        if n == key or (len(key) >= 2 and (key in n or n in key))]
            out, seen = [], set()
            for n in hits:
                for c in by_name.get(n, ()):
                    if c in seen:
                        continue
                    seen.add(c)
                    out.append((c, stocks.get(c, "")))
                    if limit and len(out) >= limit:
                        return out
            return out

    def themes_for(self, code):
        with self._lock:
            return list(self._by_code.get(str(code), ()))

    def name_of(self, code):
        with self._lock:
            return self._stocks.get(str(code), "")

    def names(self):
        with self._lock:
            return list(self._by_name.keys())

    def meta(self, name):
        with self._lock:
            return int(self._meta.get(name) or 0)

    def kind_of(self, name):
        """题材类型：「概念」/「行业」/空。行业级太泛（计算机 400 只），做替代标的没意义。"""
        with self._lock:
            return self._kinds.get(str(name), "")

    def match_names(self, text, min_theme_len=2, concept_only=False):
        """从一段文本里找出命中的题材名（概念优先、长名优先）。

        concept_only=True 时丢掉「行业」类名字（汽车/钢铁/教育…）——行业级消息
        不适合直接推票，避免"洗选煤厂开工"把钢铁整个板块挂进关注池。
        """
        if not text:
            return []
        with self._lock:
            kinds = dict(self._kinds)
            names = sorted(self._by_name.keys(),
                           key=lambda n: (0 if kinds.get(n) == "概念" else 1, -len(n)))
        hit = []
        for n in names:
            if len(n) < min_theme_len:
                continue
            if concept_only and kinds.get(n) == "行业":
                continue
            if not _CJK.search(n) and len(n) < 3:
                continue          # 纯英文短名（AI）容易误命中，交给 config 关键词表
            if n in text:
                hit.append(n)
                if len(hit) >= 12:
                    break
        return hit

    def kind_of(self, name):
        with self._lock:
            return self._kinds.get(str(name), "")

    def snapshot(self):
        with self._lock:
            return {
                "state": self._state,
                "err": self._err,
                "updated": datetime.fromtimestamp(self._updated_at).strftime("%m-%d %H:%M")
                           if self._updated_at else None,
                "stocks": len(self._stocks),
                "themes": len(self._by_name),
                "stale": bool(self._updated_at and time.time() - self._updated_at > 86400 * 2),
            }


_INSTANCE = None
_INST_LOCK = threading.Lock()


def instance():
    global _INSTANCE
    with _INST_LOCK:
        if _INSTANCE is None:
            _INSTANCE = ThemeIndex()
        return _INSTANCE


if __name__ == "__main__":
    import sys

    ti = instance()
    if "--build" in sys.argv:
        ok = ti.refresh()
        print("build:", "OK" if ok else "FAILED", ti.snapshot())
    elif "--selftest" in sys.argv:
        rows = [
            {"SECURITY_CODE": "000066", "SECURITY_NAME_ABBR": "中国长城",
             "BOARD_NAME": "华为鲲鹏", "BOARD_TYPE": ""},
            {"SECURITY_CODE": "000066", "SECURITY_NAME_ABBR": "中国长城",
             "BOARD_NAME": "融资融券", "BOARD_TYPE": ""},
            {"SECURITY_CODE": "600839", "SECURITY_NAME_ABBR": "四川长虹",
             "BOARD_NAME": "算力概念", "BOARD_TYPE": "行业"},
        ]
        idx = build_from_rows(rows)
        assert idx["by_code"]["000066"] == ["华为鲲鹏"], idx["by_code"]
        assert idx["by_name"]["算力概念"] == ["600839"]
        assert is_noise("融资融券") and not is_noise("华为昇腾")
        print("[1] 噪音过滤 + 双向索引 PASS")
        print("[2] match:", instance().match_names("华为昇腾发货量突破百万，国产算力竞争加剧"))
        print("[selftest] PASS")
    else:
        print(__doc__)
