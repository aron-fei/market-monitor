# -*- coding: utf-8 -*-
"""情报哨兵（2026-12-12）：市场消息 → 题材 → 关注池 → 加速触发 → 待确认买入单

用户要的东西
------------
「我们现在是涨停了才归因，其实还需要一个市场信息捕捉的排头兵。
 比如美国最新消息、国家政策最新信息一直在捕捉，捕捉到就作为因子，
 分析热点相关题材、对应股票，先加入关注；
 等关注的开始加速放量，立马弹出信号，直接生成待确认买入单。」

这条链路本模块一次做完：
    1) 采集   财联社电报 / 东财快讯 / 同花顺 / 新浪 / 新闻联播 / 宏观日历 / 财经早餐
    2) 分级   L3 国家级政策 · L2 部委/地方/外盘重大 · L1 一般快讯
    3) 归题材  config 关键词表 + theme_index（东财数据中心 576 概念）双向命中
    4) 进关注  L3 无条件；L2 需题材当日有强度；每线索 ≤5 只，带理由与失效期
    5) 盯加速  关注池每 30s 用全A实时帧算「5 分钟涨幅 + 量比 + 1 分钟涨速」
    6) 出单    命中 → 落一条信号（前端弹窗 + 语音）+ 直接写待确认买入单
               写单格式与 market_scheduler.write_pending_buy_confirm 完全一致，
               确认台点「买入」后由 confirm_pending_buy(session) 写 50 万模拟盘。

设计约束
--------
* 绝不编造：任一情报源失败只标 degraded，不生成假消息；无数据就说无数据。
* 不改任何对外通道：只写本地 reports/pending_buy_confirm_*.json（待确认，不是自动成交）。
* 全部纯函数可单测：classify / extract_themes / pick_candidates / accel_signal / build_confirm_items。
* 落盘：data/intel_state.json（watch / seen / signals / fired）
"""
import hashlib
import json
import re
import queue
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import config
import theme_index

DATA_DIR = Path(__file__).parent / "data"
STATE_FILE = DATA_DIR / "intel_state.json"
REPORTS_DIR = Path(getattr(config, "REPORTS_DIR", Path(__file__).parent / "reports"))

# ---------------- 阈值（集中放这里，方便调） ----------------
REFETCH_SEC = 120           # 情报刷新间隔
SRC_TIMEOUT = 8          # 单源超时（秒）：弱网/DNS 挂起时不让一个源卡死整轮刷新
SRC_COOLDOWN = 600      # 超时源的冷却（秒）：冷却期内直接跳过，避免僵尸线程堆积
TICK_SEC = 30               # 加速检测间隔
KEEP_HOURS = 36             # 情报保留时长
CLUE_MIN_LEVEL = 2          # 进关注池的最低消息级别
CLUE_MIN_COUNT = 2          # L2 需要同题材至少几条才算成线索
WATCH_MAX = 60              # 关注池上限
WATCH_PER_CLUE = 5          # 单条线索最多带几只
WATCH_TTL_DAYS = 3          # 关注池失效期（自然日）
ACCEL_CHG5 = 2.5            # 5 分钟涨幅门槛（%）：1.5 太低，开盘几分钟全市场都在涨
ACCEL_CHG5_STRONG = 3.0     # 强加速门槛
ACCEL_VOL_RATIO = 3.0       # 量比门槛：2.0 → 3.0，只有真放量才算
ACCEL_SPEED_1M = 0.3        # 1 分钟涨速门槛
ACCEL_NEAR_ZT = 7.0         # 接近涨停（%）
ACCEL_REL_EDGE = 1.0        # 必须跑赢上证 1 个百分点：只看绝对涨幅在普涨日等于没筛
ACCEL_WARMUP_MIN = 5        # 09:30–09:35 只进事件流，不出确认单（开盘噪声区）
CONFIRM_MAX_LOTS = 30       # 单票手数上限
CONFIRM_MAX_PER_TICK = 3    # 单轮最多出 3 单，按强度排序，其余不出（原：命中即全出，15 分钟 44 单）
CONFIRM_MAX_PER_DAY = 8     # 单日新增上限：8 单 × 3 万 ≈ 24 万，卡在 50 万现金的可执行范围内
# ---- 竞价一字/准一字 → 涨停价排队单（2026-12-14 用户口径：一字要提示+出单，他要排队打） ----
SEAL_PCT = 9.5              # 视为已封板的涨幅门槛（8% 高开冲板的烂板不算）
SEAL_MAX_PER_DAY = 4        # 盘中滚动封板额度（2026-12-16：原来 3 张被竞价一轮全用光）
SEAL_AUCTION_MAX = 2        # 竞价一字单独额度：一字买不到只排队，且必须快照回填
SEAL_MIN_THICK = 0.8        # 封单占流通 <0.8% 不出排队单（大流通盘薄封 = 挂着排队接货）
SEAL_WINDOW = (565, 870)    # 09:25–14:30 每 30s 滚一轮（原：09:25–09:45 一天只一次）
SUB_PER_SEAL = 2            # 每只一字/封板票派生几只同题材「替代观察」
SUB_MIN_AMT = 1.0           # 替代票成交额下限（亿）：没量的接不住主线
SUB_MIN_VR = 1.5            # 替代票量比下限
SUB_THEME_N5 = 2            # 做替代的题材，今天至少要有 2 只票涨超 5%（1 只叫孤票，不叫主线）
# 做替代时要剔除的「伪题材」：指数/资金/财报/股东类标签，它们对"同题材"毫无指向性
# （西安饮食挂着「近期新高/高市净率/百日新高/央国企改革」，按这些去找替代只会找到一堆不相干的票）
SUB_THEME_NOISE = ("新高", "新低", "市净率", "市盈率", "破净", "次新", "送转", "融资融券",
                   "深股通", "沪股通", "转债", "预盈", "预亏", "业绩", "股权", "举牌",
                   "回购", "增持", "定增", "百元股", "低价股", "高价股", "壳资源",
                   "MSCI", "标普", "富时", "机构重仓", "基金重仓", "社保", "QFII",
                   "AH股", "B股", "ST板块", "央国企改革", "西部大开发", "国企改革",
                   "注册制", "同花顺", "东方财富")
CONFIRM_CASH_PCT = 0.20     # 单票占可用现金比例
# ---- 追高保护（2026-12-16）：出单即顶的根因是"瞬时斜率选股" ----
CHASE_CHG5 = 4.0            # 5 分钟已涨超 4% 视为追高
CHASE_GIVEBACK = 1.5        # 距当日最高回落超 1.5% 就不出单（冲高回落的票不接）
# ---- 题材地位闸：加速单只在"真共振 + 题材前排"里出 ----
THEME_MIN_ZT = 3            # 题材今日涨停 ≥3 家
THEME_TOP_N = 3             # 且本票在题材内涨幅前 3
# ---- 复盘闸门（读 reports/trade_gate_current.json） ----
GATE_FILE = REPORTS_DIR / "trade_gate_current.json"

# 2026-12-16：挂钟时段硬闸。tick 原来只看 md.snapshot()["market_status"]，
# 但快照是昨天收盘的旧值时，07:49 / 22:35 照样出单记账 —— 影子账本里那两笔
# 「中国长城 成本10.0」「万科Ａ 成本8.0」的幽灵单就是这么来的（价格根本不是当时的价）。
SESSION_HM = (915, 1505)      # 09:15 竞价 ~ 15:05 收盘后合账


def in_session(now=None):
    n = now or datetime.now()
    hm = n.hour * 100 + n.minute
    return SESSION_HM[0] <= hm <= SESSION_HM[1]


# ---------------- 消息分级 ----------------
_L3_KW = ("国务院", "国常会", "中央", "政治局", "总书记", "主席", "总理", "印发", "出台",
          "若干措施", "行动方案", "实施方案", "指导意见", "规划", "试点", "央行", "证监会",
          "发改委", "工信部", "财政部", "科技部", "商务部", "国家数据局", "能源局", "降准",
          "降息", "大规模设备更新", "以旧换新", "专项债", "特别国债")
_L2_KW = ("美联储", "鲍威尔", "关税", "制裁", "出口管制", "实体清单", "白宫", "国会",
          "英伟达", "台积电", "纳斯达克", "美股", "OPEC", "原油", "黄金", "稀土",
          "部委", "省政府", "市政府", "人民日报", "新华社", "央视", "财联社", "路透",
          "彭博", "欧盟", "日本央行", "汇率", "降息预期")
_US_KW = ("美国", "美联储", "美股", "白宫", "国会", "纳斯达克", "道琼斯", "标普",
          "英伟达", "特斯拉", "苹果", "微软", "谷歌", "亚马逊", "台积电", "关税", "制裁")
_POLICY_KW = ("国务院", "国常会", "中央", "政治局", "部委", "证监会", "央行", "发改委",
              "工信部", "财政部", "科技部", "商务部", "能源局", "数据局", "印发", "政策",
              "规划", "试点", "补贴", "税收", "降准", "降息")

# 方向判定：同一条消息对 A 股题材是利好还是利空（"约谈通用汽车"这类必须拦下来）
_NEG_KW = ("约谈", "调查", "处罚", "罚款", "立案", "禁止", "限制进口", "限制出口", "下架",
           "召回", "停产", "退市", "减持", "冻结", "违规", "警示", "诉讼", "暴跌", "下调",
           "亏损", "爆雷", "延期", "取消", "撤销", "暂停", "问询", "质疑", "造假", "清理",
           "乱象", "整治", "反垄断", "处罸")
_POS_KW = ("印发", "出台", "支持", "推动", "加快", "补贴", "减税", "退税", "下达", "批复",
           "同意", "试点", "扩围", "开工", "投产", "量产", "突破", "中标", "签约", "订单",
           "增持", "回购", "提价", "涨价", "超预期", "翻倍", "获批", "落地", "提振", "利好",
           "规划", "行动方案", "实施方案", "指导意见")
# 外部限制 → 国产替代（制裁/管制的反向利好题材）
_DOMESTIC_SUB = ("半导体", "芯片", "信创", "国产软件", "国产替代", "华为", "算力", "光刻",
                 "EDA", "存储", "军工", "稀土", "操作系统", "工业母机")

# 明显与 A 股题材无关的社会/体育/灾害新闻，直接丢
_DROP_KW = ("爆炸", "地震", "台风", "暴雨", "暴雪", "洪水", "火灾", "车祸", "坠机",
            "伤亡", "死亡", "枪击", "疫情", "选举", "足球", "篮球", "奥运会")


def classify(text):
    """文本 → (level, geo)。level: 1/2/3；geo: policy/us/industry/other。"""
    s = str(text or "")
    if not s:
        return 1, "other"
    geo = "other"
    if any(k in s for k in _US_KW):
        geo = "us"
    if any(k in s for k in _POLICY_KW):
        geo = "policy" if geo == "other" else geo
    if any(k in s for k in _L3_KW):
        lv = 3
    elif any(k in s for k in _L2_KW):
        lv = 2
    else:
        lv = 1
    # 社会新闻降级（即使含"美国"也只是外盘噪音，不进关注池）
    if any(k in s for k in _DROP_KW):
        lv = min(lv, 1)
    return lv, geo


def is_droppable(text):
    s = str(text or "")
    return any(k in s for k in _DROP_KW) and not any(k in s for k in ("政策", "部委", "产业"))


def extract_themes(text):
    """文本 → 题材名列表（config 关键词优先，其次 theme_index 概念名）。

    英文短词（≤2 字符，如 IP / AI）单独命中极易误判——"汇聚IP、芯片设计" 曾把
    RISC-V 新闻错挂到「短剧互动游戏」。规则：短英文词必须同时命中该题材的
    其它中文关键词才算数。
    """
    if not text:
        return []
    out = []
    for theme, kws in getattr(config, "FB_THEME_KEYWORDS", {}).items():
        cn_hit = False
        short_en_hit = False
        for kw in kws:
            if kw.isascii():
                pat = r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])"
                if re.search(pat, text, re.I) is None:
                    continue
                if len(kw) <= 2:
                    short_en_hit = True
                else:
                    cn_hit = True
            elif kw in text:
                cn_hit = True
        if cn_hit:      # 只有中文/长英文关键词命中才算（短英文词单独不算）
            out.append(theme)
    try:
        ti = theme_index.instance()
        for n in ti.match_names(text, concept_only=True):
            if ti.meta(n) < 3:          # 太小的概念不当题材
                continue
            if n not in out:
                out.append(n)
    except Exception as e:
        print(f"[intel] 题材索引不可用: {type(e).__name__}: {e}")
    return out[:4]


def direction_of(text, themes, geo="other"):
    """消息 → 方向：good / neg / mixed / neutral。

    外部限制（制裁/出口管制/实体清单）命中国产替代类题材时，按利好处理：
    这正是「美国制裁 → 国产替代」的传导，用户盯的就是这条。
    """
    s = str(text or "")
    neg = any(k in s for k in _NEG_KW)
    pos = any(k in s for k in _POS_KW)
    if geo == "us" and any(k in s for k in ("制裁", "出口管制", "实体清单", "限制出口",
                                            "打压", "封锁")):
        if any(any(d in str(t) for d in _DOMESTIC_SUB) for t in (themes or ())):
            return "good"
    if pos and neg:
        return "mixed"
    if pos:
        return "good"
    if neg:
        return "neg"
    return "neutral"


def _run_with_timeout(fn, timeout):
    """在 daemon 线程里跑 fn，超时即放弃（返回 ok=False）。

    为什么不用 socket 默认超时：公司机实测 DNS/连接可能永久挂起，
    socket 超时管不住 getaddrinfo，只有把调用丢进线程才能真正脱身。
    """
    q = queue.Queue(maxsize=1)

    def _run():
        try:
            q.put((True, fn()))
        except BaseException as e:  # noqa: BLE001 — 任何异常都归一成源失败
            q.put((False, e))

    th = threading.Thread(target=_run, daemon=True, name="intel-src")
    th.start()
    try:
        ok, val = q.get(timeout=timeout)
    except queue.Empty:
        return False, [], f"TimeoutError: >{timeout}s 无响应"
    if not ok:
        return False, [], f"{type(val).__name__}: {str(val)[:100]}"
    return True, val or [], ""


def _norm_time(s, fallback=""):
    """各种时间串 → 'MM-DD HH:MM'。解析失败回退原串尾部。"""
    raw = str(s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M",
                "%m-%d %H:%M:%S", "%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
        try:
            dt = datetime.strptime(raw, fmt)
            if fmt.startswith("%H"):
                return datetime.now().strftime("%m-%d ") + raw[:5]
            if fmt.startswith("%m"):
                return raw[:11]
            return dt.strftime("%m-%d %H:%M")
        except ValueError:
            continue
    if raw:
        m = re.search(r"(\d{2})-(\d{2})[ T](\d{2}):(\d{2})", raw)
        if m:
            return f"{m.group(1)}-{m.group(2)} {m.group(3)}:{m.group(4)}"
        m = re.search(r"(\d{2}):(\d{2})", raw)
        if m and not fallback:
            return datetime.now().strftime("%m-%d ") + m.group(0)
    return str(fallback or raw)[-16:]


def _hash(s):
    return hashlib.md5(str(s).encode("utf-8")).hexdigest()[:12]


# ==================== 采集 ====================
def _fetch_cls():
    import akshare as ak
    df = ak.stock_info_global_cls(symbol="全部")
    out = []
    for _, r in df.iterrows():
        title = str(r.get("标题") or "").strip()
        content = str(r.get("内容") or "").strip()
        t = f"{r.get('发布日期') or ''} {r.get('发布时间') or ''}".strip()
        out.append({"title": title, "text": content, "time": t})
    return out


def _fetch_em():
    import akshare as ak
    df = ak.stock_info_global_em()
    return [{"title": str(r.get("标题") or ""), "text": str(r.get("摘要") or ""),
             "time": str(r.get("发布时间") or ""), "url": str(r.get("链接") or "")}
            for _, r in df.iterrows()]


def _fetch_ths():
    import akshare as ak
    df = ak.stock_info_global_ths()
    return [{"title": str(r.get("标题") or ""), "text": str(r.get("内容") or ""),
             "time": str(r.get("发布时间") or "")} for _, r in df.iterrows()]


def _fetch_sina():
    import akshare as ak
    df = ak.stock_info_global_sina()
    return [{"title": "", "text": str(r.get("内容") or ""), "time": str(r.get("时间") or "")}
            for _, r in df.iterrows()]


def _fetch_cctv(days_back=1):
    """新闻联播文字稿：政策类最高优先级来源（T-1 晚间播）。"""
    import akshare as ak
    out = []
    for d in range(days_back + 1):
        day = (datetime.now() - timedelta(days=d)).strftime("%Y%m%d")
        try:
            df = ak.news_cctv(date=day)
        except Exception:
            continue
        for _, r in df.iterrows():
            out.append({"title": str(r.get("title") or ""), "text": str(r.get("content") or ""),
                        "time": f"{day[:4]}-{day[4:6]}-{day[6:]} 19:00", "source_bonus": 1})
    return out


def _fetch_macro():
    """百度宏观日历：含美国重要数据（非农/CPI/议息），只取重要性≥2 的。"""
    import akshare as ak
    day = datetime.now().strftime("%Y%m%d")
    df = ak.news_economic_baidu(date=day)
    out = []
    for _, r in df.iterrows():
        try:
            imp = int(r.get("重要性") or 0)
        except Exception:
            imp = 0
        if imp < 2:
            continue
        ev = str(r.get("事件") or "")
        region = str(r.get("地区") or "")
        out.append({"title": f"[{region}] {ev}",
                    "text": f"公布 {r.get('公布')} 预期 {r.get('预期')} 前值 {r.get('前值')}",
                    "time": f"{r.get('日期')} {r.get('时间')}"})
    return out


SOURCES = (
    ("cls", "财联社电报", _fetch_cls, 60),
    ("em", "东财快讯", _fetch_em, 180),
    ("ths", "同花顺快讯", _fetch_ths, 120),
    ("sina", "新浪快讯", _fetch_sina, 60),
    ("cctv", "新闻联播", _fetch_cctv, 4),
    ("macro", "宏观日历", _fetch_macro, 4),
)


class IntelSentinel:
    def __init__(self):
        self._lock = threading.RLock()
        self._items = []        # 归一条目（按时间倒序）
        self._clues = []        # 题材线索
        self._watch = []        # 关注池
        self._signals = []      # 今日加速信号
        self._fired = {}        # code -> 今日已出单时间（加速通道）
        self._sealed_codes = {}  # code -> {ts, one_word} 今日已出排队单的封板票
        self._seen = set()      # 已处理条目 id
        self._src_state = {}    # 源 -> {ok, err, at, n, sec}
        self._src_down = {}     # 源 -> 冷却截止时间戳（超时后跳过，避免僵尸线程）
        self._thread = None
        self._stop = threading.Event()
        self._last_fetch = 0.0
        self._shadow_done = False   # 当日收盘影子账本是否已合账（防重复结算）
        self._shadow_sell_done = False  # 当日是否已推送影子卖点
        self._load()

    # ---------------- 落盘 ----------------
    def _load(self):
        try:
            if not STATE_FILE.exists():
                return
            d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            today = datetime.now().strftime("%Y-%m-%d")
            with self._lock:
                self._watch = [w for w in (d.get("watch") or []) if w.get("code")]
                if d.get("date") == today:
                    self._signals = d.get("signals") or []
                    self._fired = d.get("fired") or {}
                    self._sealed_codes = d.get("sealed_codes") or {}
                self._seen = set(d.get("seen") or [])
                self._items = d.get("items") or []
                self._clues = d.get("clues") or []
                self._src_state = d.get("src_state") or {}
        except Exception as e:
            print(f"[intel] 读状态失败（将重建）: {type(e).__name__}: {e}")

    def _save(self):
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "saved_at": datetime.now().strftime("%H:%M:%S"),
                    "items": self._items[:400],
                    "clues": self._clues[:80],
                    "watch": self._watch,
                    "signals": self._signals[-80:],
                    "fired": self._fired,
                    "sealed_codes": self._sealed_codes,
                    "src_state": self._src_state,
                    "seen": list(self._seen)[-1500:],
                }
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(STATE_FILE)
        except Exception as e:
            print(f"[intel] 写状态失败: {type(e).__name__}: {e}")

    # ---------------- 采集 ----------------
    def refresh(self, md=None):
        """拉所有源 → 归一 → 分级 → 归题材 → 建线索 → 更新关注池。"""
        t0 = time.time()
        now = datetime.now()
        all_items = []
        # 弱网保护（公司机实测 1 个源可能永久挂起）：每个源单独线程 + 超时，
        # 超时的源进冷却期直接跳过，避免僵尸线程堆积。绝不让一个源卡死整轮刷新。
        for sid, sname, fn, limit in SOURCES:
                _t = time.time()
                if self._src_down.get(sid, 0) > _t:
                    ok, rows, err = False, [], f"冷却中（上次超时，{int(self._src_down[sid] - _t)}s 后重试）"
                else:
                    ok, rows, err = _run_with_timeout(fn, SRC_TIMEOUT)
                    if not ok and err.startswith("TimeoutError"):
                        self._src_down[sid] = _t + SRC_COOLDOWN
                    elif ok:
                        self._src_down.pop(sid, None)
                _dt = time.time() - _t
                if _dt > 5 or not ok:
                    print(f"[intel] 源 {sname} {_dt:.1f}s ok={ok} n={len(rows)} {err}")
                with self._lock:
                    self._src_state[sid] = {"name": sname, "ok": ok, "err": err,
                                            "at": now.strftime("%H:%M:%S"), "n": len(rows),
                                            "sec": round(_dt, 1)}
                for r in rows[:limit]:
                    title = str(r.get("title") or "").strip()
                    text = str(r.get("text") or "").strip()
                    if not title and not text:
                        continue
                    merged = (title + " " + text)[:400]
                    if is_droppable(merged):
                        continue
                    iid = sid + ":" + _hash(merged[:120])
                    lv, geo = classify(merged)
                    themes = extract_themes(merged)
                    direction = direction_of(merged, themes, geo)
                    all_items.append({
                        "id": iid, "source": sid, "source_name": sname,
                        "title": title or text[:50], "text": text[:180],
                        "time": _norm_time(r.get("time")), "url": r.get("url") or "",
                        "level": lv, "geo": geo, "themes": themes, "direction": direction,
                    })
        # 去重 + 按时间近似排序（同源内本来就是新的在前，跨源按 level 再排）
        seen_local, uniq = set(), []
        for it in sorted(all_items, key=lambda x: (-x["level"], x["source"])):
            if it["id"] in seen_local:
                continue
            seen_local.add(it["id"])
            uniq.append(it)
        with self._lock:
            old = {x["id"]: x for x in self._items}
            merged_items = []
            for it in uniq:
                prev = old.get(it["id"])
                if prev and prev.get("first_seen"):
                    it["first_seen"] = prev["first_seen"]
                else:
                    it["first_seen"] = now.strftime("%m-%d %H:%M")
                merged_items.append(it)
            # 只留 36h 内见过的
            self._items = merged_items[:400]
            self._seen |= {x["id"] for x in merged_items[:400]}
            self._last_fetch = time.time()
        self._rebuild_clues()
        if md is not None:
            self._update_watch(md)
        self._save()
        print(f"[intel] 刷新: {len(uniq)} 条 / 线索 {len(self._clues)} / 关注 {len(self._watch)} "
              f"/ {time.time() - t0:.1f}s")
        return True

    def _rebuild_clues(self):
        with self._lock:
            items = list(self._items)
        agg = {}
        for it in items:
            if it["level"] < CLUE_MIN_LEVEL:
                continue
            for th in it["themes"]:
                c = agg.setdefault(th, {"theme": th, "count": 0, "max_level": 0,
                                        "items": [], "geo": set(),
                                        "pos": 0, "neg": 0})
                c["count"] += 1
                c["max_level"] = max(c["max_level"], it["level"])
                c["geo"].add(it["geo"])
                d = it.get("direction") or "neutral"
                if d in ("good", "mixed"):
                    c["pos"] += 1
                elif d == "neg":
                    c["neg"] += 1
                if len(c["items"]) < 4:
                    c["items"].append({"title": it["title"], "time": it["time"],
                                       "level": it["level"], "source": it["source_name"],
                                       "url": it["url"], "direction": d})
        clues = []
        for c in agg.values():
            if c["max_level"] < 3 and c["count"] < CLUE_MIN_COUNT:
                continue
            # 方向：neg 占多数 → 利空，只展示不推票
            if c["neg"] > c["pos"]:
                direction = "neg"
            elif c["pos"] > 0 and c["neg"] == 0:
                direction = "good"
            elif c["pos"] > 0:
                direction = "mixed"
            else:
                direction = "neutral"
            score = c["max_level"] * 10 + min(c["count"], 10) * 2
            if direction == "neg":
                score -= 8
            elif direction == "good":
                score += 4
            clues.append({
                "theme": c["theme"], "count": c["count"], "max_level": c["max_level"],
                "score": score, "geo": sorted(c["geo"]), "items": c["items"],
                "direction": direction, "pos": c["pos"], "neg": c["neg"],
            })
        clues.sort(key=lambda x: -x["score"])
        with self._lock:
            self._clues = clues[:30]

    # ---------------- 关注池 ----------------
    def _update_watch(self, md):
        rows = {}
        try:
            with md.lock:
                for r in list(getattr(md, "full_rows", []) or []):
                    rows[r["code"]] = r
        except Exception as e:
            print(f"[intel] 全A快照不可用: {type(e).__name__}: {e}")
        if not rows:
            # 没有实时快照（盘前/周末/数据源故障）时不铺候选：
            # 靠索引顺序瞎选会把中联重科、厦门信达这类塞进「算力概念」，
            # 宁可空着等开盘用真实涨幅/成交额/量比排序。
            with self._lock:
                self._watch = [w for w in self._watch
                               if (datetime.now()
                                   - datetime.strptime(w["added_at"][:10], "%Y-%m-%d")).days
                               < WATCH_TTL_DAYS]
            return
        ti = theme_index.instance()
        with self._lock:
            clues = [c for c in self._clues
                     if c.get("direction") != "neg"
                     and (c["max_level"] >= 3 or
                          (c["max_level"] >= 2 and c["count"] >= CLUE_MIN_COUNT))]
            watch = [w for w in self._watch
                     if (datetime.now() - datetime.strptime(w["added_at"][:10], "%Y-%m-%d")).days
                     < WATCH_TTL_DAYS]
            have = {w["code"] for w in watch}
        for c in clues[:12]:
            picked = pick_candidates(c["theme"], rows, ti, limit=WATCH_PER_CLUE)
            for code, name, px, pct, why in picked:
                if code in have:
                    continue
                watch.append({
                    "code": code, "name": name, "theme": c["theme"],
                    "level": c["max_level"], "clue_count": c["count"],
                    "direction": c.get("direction"),
                    "clues": c["items"][:2],
                    "added_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "base_price": px, "base_pct": pct, "why": why,
                    "state": "watching",
                })
                have.add(code)
        with self._lock:
            # 保住「封板票替代」（state=sub）：它由 sealed_tick 写入，刷新线程重建池时必须带上，
            # 否则一字票派生的替代观察会被这一行的覆盖直接抹掉。
            have2 = {w["code"] for w in watch}
            subs = [w for w in self._watch
                    if w.get("state") == "sub" and w["code"] not in have2]
            self._watch = (subs + watch)[:WATCH_MAX]

    # ---------------- 加速检测 ----------------
    def _five_min_chg(self, md, code):
        """用全A快照历史算 5 分钟涨幅；不可用返回 None。"""
        try:
            hist = list(getattr(md, "_price_hist", []) or [])
            if len(hist) < 2:
                return None
            now_ts, cur = hist[-1]
            base = None
            for ts, snap in hist:
                if now_ts - ts >= 240:
                    base = snap
                    break
            if not base:
                return None
            p_now, p_base = cur.get(code), base.get(code)
            if p_now is None or p_base is None:
                return None
            return round(p_now - p_base, 2)
        except Exception:
            return None

    def tick(self, md):
        """交易时段每 30s：关注池加速检测 → 排序取前几 → 待确认单。

        【2026-12-14 修】原来「命中即出单」，开盘 15 分钟出了 44 单（关注池 60 只踩了 73%），
        其中四川长虹 09:30 冲 +2% 出单、随后大跌 —— 全是开盘噪声。
        现在四道闸：①开盘前 5 分钟不出单 ②必须跑赢上证 1 个点（accel_signal 内）
        ③单轮最多 3 单，按强度排序 ④单日最多 8 单（卡现金可执行量）。
        """
        self._tick_n = getattr(self, "_tick_n", 0) + 1
        tickn = self._tick_n

        def _beat(msg):
            if tickn % 20 == 0:
                print(f"[intel] 心跳 tick#{tickn} {msg}")

        if md is None:
            _beat("无 md")
            return
        snap = {}
        try:
            snap = md.snapshot() or {}
        except Exception as e:
            print(f"[intel] 快照不可用: {type(e).__name__}: {e}")
        status = snap.get("market_status") or ""
        if status != "trading":
            _beat(f"非交易 status={status or '空'}")
            return
        mkt_pct = 0.0
        for ix in (snap.get("indices") or []):
            if "上证" in str(ix.get("name") or ""):
                mkt_pct = float(ix.get("pct") or 0)
                break
        rows = {}
        try:
            with md.lock:
                for r in list(getattr(md, "full_rows", []) or []):
                    rows[r["code"]] = r
        except Exception as e:
            print(f"[intel] 全A行读取失败: {type(e).__name__}: {e}")
            return
        if not rows:
            _beat("全A行为空（数据源未就绪）")
            return
        with self._lock:
            watch = list(self._watch)
            fired = dict(self._fired)
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        # 开盘噪声区：09:30–09:35 只跑判定不落单（竞价后的第一波拉升没有参考价值）
        warmup = now.hour == 9 and now.minute < (30 + ACCEL_WARMUP_MIN)

        cands = []
        best5 = -99.0
        for w in watch:
            code = w["code"]
            r = rows.get(code)
            if not r:
                continue
            pct = float(r.get("pct") or 0)
            px = float(r.get("price") or 0)
            vr = float(r.get("vol_ratio") or 0)
            sp1 = float(r.get("speed_1m") or 0)
            chg5 = self._five_min_chg(md, code)
            if chg5 is not None:
                best5 = max(best5, chg5)
            hit, why = accel_signal(pct=pct, chg5=chg5, vol_ratio=vr, speed_1m=sp1,
                                    mkt_pct=mkt_pct, price=px, open_px=r.get("open"))
            if not hit or f"{today}:{code}" in fired:
                continue
            score = (chg5 or 0) * 2.0 + vr * 0.5 + sp1 * 3.0 + max(pct, 0) * 0.3
            cands.append((score, code, w, r, pct, px, vr, sp1, chg5, why))
        _beat(f"关注{len(watch)} 最高5分钟{best5:.1f}% 上证{mkt_pct:+.2f}% "
              f"门槛{ACCEL_CHG5}% 命中{len(cands)}")
        if not cands:
            return
        cands.sort(key=lambda x: -x[0])
        # 追高保护 + 题材地位闸（2026-12-16）：加速信号本身就是瞬时斜率，
        # 不加这两道闸，出单价就贴在当日最高点，成交即被套（今天 8 单 6 跌）。
        ti_live = theme_index.instance()
        # 索引整体为空（首次启动还没拉完概念成分）时不能把加速通道全掐死——
        # 那是"判定不了"，不是"判定不合格"，放行并打日志，等索引就绪后自动生效。
        try:
            idx_ready = bool(getattr(ti_live, "_by_code", None))
        except Exception:
            idx_ready = False
        if not idx_ready:
            print("[intel] 题材索引为空，本轮跳过题材地位闸（只做追高保护）")
        kept = []
        for c in cands:
            score, code, w, r, pct, px, vr, sp1, chg5, why = c
            nm = w.get("name") or code
            ok, wy = chase_guard(chg5, px, r.get("high"))
            if not ok:
                print(f"[intel] 按住 {nm}：{wy}")
                continue
            if idx_ready:
                ok2, wy2, _n, _r = theme_rank_gate(code, rows, ti_live)
                if not ok2:
                    print(f"[intel] 按住 {nm}：{wy2}")
                    continue
            else:
                wy2 = "题材闸跳过（索引未就绪）"
            kept.append((score, code, w, r, pct, px, vr, sp1, chg5, f"{why}·{wy2}"))
        cands = kept
        if not cands:
            return
        # 复盘闸门（D 项）：加速单是"新开仓"性质，hard_block 一律停。
        # 封板排队单只读"高度/退潮"并降级成手动确认（见 sealed_tick）。
        gate = load_gate()
        if gate.get("hard_block"):
            print(f"[intel] 加速单全部停：复盘闸门 {gate.get('stage')} · hard_block"
                  f"（{gate.get('review_date')} 复盘，命中 "
                  f"{'/'.join(str(c[2].get('name') or c[1]) for c in cands[:6])}）")
            return
        room = CONFIRM_MAX_PER_DAY - _today_confirm_count()
        quota = 0 if (warmup or room <= 0) else min(CONFIRM_MAX_PER_TICK, room)
        if quota <= 0:
            print(f"[intel] 命中 {len(cands)} 只但不出单："
                  f"{'开盘观察期' if warmup else '今日额度已满'} "
                  f"（今日已出 {CONFIRM_MAX_PER_DAY - room}/{CONFIRM_MAX_PER_DAY}，"
                  f"命中 {'/'.join(c[2].get('name') or c[1] for c in cands[:8])}）")
            return

        new_signals = []
        for score, code, w, r, pct, px, vr, sp1, chg5, why in cands[:quota]:
            items, err = build_confirm_items(
                code=code, name=w.get("name") or r.get("name") or "", price=px,
                theme=w.get("theme") or "", why=why, source="情报哨兵")
            if err:
                print(f"[intel] 生成确认单失败 {code}: {err}")
                continue
            fired[f"{today}:{code}"] = now.strftime("%H:%M")
            new_signals.append({
                "time": now.strftime("%H:%M:%S"),
                "code": code, "name": w.get("name") or r.get("name") or "",
                "theme": w.get("theme") or "", "price": px, "pct": pct,
                "chg5": chg5, "vol_ratio": vr, "speed_1m": sp1, "score": round(score, 1),
                "why": why, "confirm": items,
                "voice": f"{(w.get('name') or '')} 加速 {('%.1f' % pct)}个点，"
                         f"{(w.get('theme') or '')}，已生成确认单",
            })
        if len(cands) > quota:
            print(f"[intel] 命中 {len(cands)} 只，只出前 {quota} 单，其余按住："
                  + "、".join(c[2].get("name") or c[1] for c in cands[quota:quota + 12]))
        if new_signals:
            with self._lock:
                self._signals.extend(new_signals)
                self._fired = fired
                for s in new_signals:
                    for w in self._watch:
                        if w["code"] == s["code"]:
                            w["state"] = "triggered"
            self._save()
            print(f"[intel] 加速信号 {len(new_signals)} 条: "
                  + ", ".join(f"{s['name']}({s['why']})" for s in new_signals))

    # ---------------- 竞价一字 / 封板 → 排队单 + 替代观察 ----------------
    def sealed_tick(self, md, force=False):
        """封板票单独一条通道（2026-12-14 用户口径）。

        为什么不靠 tick()：pick_candidates 有 `pct >= 9.7: continue`，一字票 09:25 就 +9.9%，
        永远进不了关注池；能进池的只剩"还没封的次强票"，于是系统专挑烂板
        （五洲新春 8.15% 高开冲板、10:05 炸板）。这里补两条：
          ① 已封板（涨幅≥9.5% 且现价=涨停价）→ 按封单厚度排序取前 3
             → 出「涨停价排队」确认单（is_limit_up=True，用户要挂涨停价排队打）
          ② 每只封板票 → 窄概念题材里挑今天最热的 → 同题材还没封的票进关注池
             state="sub"（池首展示、标「替代」），它加速后由 tick() 正常出单
        每天只跑一次；结果落 data/sealed_YYYYMMDD.json，事后可复盘"当时还有哪些替身"。
        force=True 为手动补跑：幂等重建（清旧封板信号/替代 + 重置今日排队单）。
        """
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        hm = now.hour * 60 + now.minute
        # 2026-12-16 重构：原来是「一天只跑一次 + 09:25–09:45 窗口」，
        # 09:25:15 那一轮把 3 张额度全给了竞价一字（其中两只换手/量比全 0 是脏快照），
        # 09:30–09:52 真正封板的 7 只（含当天唯一 2 板龙头）全天没有第二次机会。
        # 现在 09:30–14:30 每 30s 滚一轮，谁新封就出谁的排队单。
        if not force and not (SEAL_WINDOW[0] <= hm <= SEAL_WINDOW[1]):
            return
        if md is None:
            return
        with self._lock:
            already = dict(self._sealed_codes)
        rows = {}
        try:
            with md.lock:
                for r in list(getattr(md, "full_rows", []) or []):
                    rows[r["code"]] = r
        except Exception as e:
            print(f"[intel] 封板扫描失败: {type(e).__name__}: {e}")
            return
        if not rows:
            return
        if force:
            self._reset_sealed_today()
        sealed, stale = [], 0
        for r in rows.values():
            zt = float(r.get("zt_price") or 0)
            px = float(r.get("price") or 0)
            pct = float(r.get("pct") or 0)
            if zt <= 0 or px <= 0 or pct < SEAL_PCT or px < zt - 0.005:
                continue
            to = float(r.get("turnover") or 0)
            vr = float(r.get("vol_ratio") or 0)
            # 2026-12-15：09:25:13 抢跑扫描，快照还没回填，换手/量比全 0，
            # 结果把「数据刚好刷到涨停价的普通票」当封板票出了单（神州信息/华新精科 09:30 全炸），
            # 真一字（华电辽能/浙大网新/中恒电气）那一刻价格还没刷到涨停价，被滤掉了。
            # 换手和量比同时为 0 = 快照未回填，本轮不采信。
            if to == 0 and vr == 0:
                stale += 1
                continue
            op = float(r.get("open") or 0)
            one_word = bool(op) and abs(op - zt) < 0.011
            seal_vol = float(r.get("bid1_vol") or 0)
            mv = float(r.get("mv_yi") or 0)
            # 封单厚度：买一挂单金额 / 流通市值（%）——越大越难被砸开
            thick = (seal_vol * 100 * px / 1e8) / mv * 100 if mv > 0 else 0.0
            sealed.append({"code": r["code"], "name": r.get("name") or "",
                           "px": px, "zt": zt, "pct": pct, "one_word": one_word,
                           "thick": round(thick, 2),
                           "turnover": to, "vr": vr})
        # 竞价台（auction_live，同源东财、每 15s 刷新）已确认顶一字的，扫描器不许漏 —— 并集补齐。
        # thick 借用 auction_live 的 seal_pct（昨日封单占流通%），量纲与实时厚度不同，只参与排序，
        # 一字票本来就在排序第一档，不影响结论。
        ap_rows = {}
        try:
            _ap = DATA_DIR / "auction_live.json"
            if _ap.exists():
                _ad = json.loads(_ap.read_text(encoding="utf-8"))
                if str(_ad.get("date")) == today:
                    ap_rows = {str(_r.get("code")): _r for _r in (_ad.get("rows") or [])}
                    _have = {z["code"] for z in sealed}
                    for _row in (_ad.get("rows") or []):
                        _c = str(_row.get("code") or "")
                        if not _row.get("at_limit") or not _c or _c in _have:
                            continue
                        sealed.append({"code": _c, "name": _row.get("name") or "",
                                       "px": float(_row.get("price") or 0),
                                       "zt": float(_row.get("limit") or 0),
                                       "pct": float(_row.get("pct") or 0),
                                       "one_word": True,
                                       "thick": float(_row.get("seal_pct") or 0),
                                       "turnover": 0.0,
                                       "vr": float(_row.get("ratio") or 0)})
        except Exception as e:
            print(f"[intel] 竞价台并集失败: {type(e).__name__}: {e}")
        # 指令台结论（app.api_pulse 每 30s 落盘）：封板通道出单前必须看它一眼，
        # 否则会出现「确认台让买、指令台说放弃」这种自相矛盾。
        pv_map = {}
        try:
            _pf = DATA_DIR / f"pulse_verdicts_{today}.json"
            if _pf.exists():
                pv_map = json.loads(_pf.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"[intel] 指令台结论读取失败: {type(e).__name__}: {e}")
        if not sealed:
            if stale:
                # 快照未回填的这轮什么也不记，下一轮拿到真数据再判（别把空壳当结论）
                print(f"[intel] 封板扫描：{stale} 只封板但换手/量比全 0（快照未回填），本轮不出单，下一轮再扫")
            return
        # 2026-12-15 用户口径：所有策略的落盘点都是确认台 —— 昨日复盘选出的封单 TOP10，
        # 今早若判「强晋级/可晋级/有分歧」，在排队单里必须压过当日随机封板的票。
        def _review_rank(z):
            r = ap_rows.get(z["code"]) or {}
            return {"strong": 3, "good": 2, "mid": 1}.get(str(r.get("level") or ""), 0)

        sealed.sort(key=lambda x: (-_review_rank(x), not x["one_word"], -x["thick"]))
        # 额度和去重都在这里收口：每票每天只出一张，竞价一字与盘中封板分开算额度
        n_auc = sum(1 for v in already.values() if v.get("one_word"))
        n_intra = len(already) - n_auc
        room = {"auction": max(0, SEAL_AUCTION_MAX - n_auc),
                "intra": max(0, SEAL_MAX_PER_DAY - n_intra)}
        top, thin_skip = [], []
        for z in sealed:
            if z["code"] in already:
                continue
            if z["thick"] and z["thick"] < SEAL_MIN_THICK:
                thin_skip.append(f"{z['name']}{z['thick']}%")
                continue
            key = "auction" if z["one_word"] else "intra"
            if room[key] <= 0:
                continue
            room[key] -= 1
            top.append(z)
            if room["auction"] <= 0 and room["intra"] <= 0:
                break
        if thin_skip:
            print(f"[intel] 封板扫描：封单偏薄不出排队单 "
                  f"{SEAL_MIN_THICK}% → " + "、".join(thin_skip[:8]))
        if not top:
            return
        ti = theme_index.instance()
        with self._lock:
            have = {w["code"] for w in self._watch}
        subs, new_watch, new_signals, pend = [], [], [], []
        top_codes = {z["code"] for z in top}
        for x in top:
            # 替代：窄概念 + 今天最热（谁在被资金做就替谁）
            cand_th = pick_seal_themes(ti, x["code"], cap=6)
            scored = []
            for th in cand_th:
                n5, avg, n = theme_strength(ti, rows, th)
                scored.append((n5, avg, th))
            scored.sort(key=lambda t: (-t[0], -t[1]))
            themes = [t for n5, avg, t in scored[:2] if n5 >= SUB_THEME_N5]
            theme = themes[0] if themes else ""
            got = []
            for th in themes:
                for c, nm, px, pct, w_why in pick_candidates(th, rows, ti, limit=6):
                    if c in have or c in top_codes:
                        continue
                    r = rows.get(c) or {}
                    if float(r.get("amount_yi") or 0) < SUB_MIN_AMT:
                        continue
                    if float(r.get("vol_ratio") or 0) < SUB_MIN_VR or pct <= 0:
                        continue      # 绿盘的不叫替代，叫补跌
                    new_watch.append({
                        "code": c, "name": nm, "theme": f"{th}·{x['name']}替代",
                        "level": 3, "clue_count": 1, "direction": "pos", "clues": [],
                        "added_at": now.strftime("%Y-%m-%d %H:%M"),
                        "base_price": px, "base_pct": pct,
                        "why": f"{x['name']}已封板 → {th} 替代：{w_why}",
                        "state": "sub",
                    })
                    have.add(c)
                    got.append(nm)
                    subs.append({"code": c, "name": nm, "theme": th, "for": x["code"]})
                    if len(got) >= SUB_PER_SEAL:
                        break
                if len(got) >= SUB_PER_SEAL:
                    break
            tag = "竞价一字" if x["one_word"] else "盘中封板"
            _rv = ap_rows.get(x["code"]) or {}
            _rv_tag = (f"【复盘TOP10·{_rv.get('verdict')}{_rv.get('score')}】"
                       if _rv.get("level") in ("strong", "good", "mid") else "")
            _pv = pv_map.get(str(x["code"])) or {}
            _pvd = str(_pv.get("verdict") or "")
            _no_buy = _pvd in ("放弃", "等回封", "高位不追")
            if _pvd:
                _pv_tag = (f"【指令台·{_pvd}{_pv.get('score')}·默认0手】" if _no_buy
                           else f"【指令台·{_pvd}{_pv.get('score')}】")
            else:
                _pv_tag = ""
            # 复盘闸门（D 项）：封板排队单不读仓位闸门（那是"已开仓怎么管"的事），
            # 但退潮段 + hard_block 必须降级成"提示 + 手动确认"，不再默认给手数。
            _gate = load_gate()
            _gate_block = bool(_gate.get("hard_block"))
            # 2026-12-17：闸门命中就是"禁止开仓"，不是"建议你别买"这么含糊。
            # 0 手 = 只登记不给仓位（用户要强买自己填手数），标签必须写清原因。
            _gate_tag = (f"【闸门·{_gate.get('stage')}·禁止开仓】" if _gate_block else "")
            why = (f"{_gate_tag}{_rv_tag}{_pv_tag}{tag}·涨停价排队"
                   f"·封单{x['thick']}%·换手{x['turnover']}%")
            if got:
                why += f"·打不进则买替代：{'/'.join(got)}"
            items, err = build_confirm_items(
                code=x["code"], name=x["name"], price=x["zt"], theme=theme,
                why=why, source=tag, limit_up=True,
                lots=(0 if (_no_buy or _gate_block) else None))
            if err:
                print(f"[intel] 排队单失败 {x['code']}: {err}")
            else:
                pend.append(items)
                print(f"[intel] 排队单 {x['name']} {x['code']} @涨停 {x['zt']} ({why})")
            new_signals.append({
                "time": now.strftime("%H:%M:%S"), "code": x["code"], "name": x["name"],
                "theme": theme, "price": x["zt"], "pct": x["pct"], "chg5": None,
                "vol_ratio": x["vr"], "speed_1m": 0.0, "score": x["thick"],
                "why": why, "confirm": items, "kind": "seal",
                "voice": (f"{x['name']}{tag}，涨停价排队"
                          + (f"；打不进买{'、'.join(got)}" if got else "；同题材暂无替代")),
            })
        with self._lock:
            # 替代票插到池首：关注池常年 60 只满额，追加到尾部会被 WATCH_MAX 直接截掉。
            # 用「当前池」重新合并（而非上面的快照），避免与刷新线程 _update_watch 竞态丢项。
            cur = list(self._watch)
            cur_codes = {w["code"] for w in cur}
            add = [w for w in new_watch if w["code"] not in cur_codes]
            self._watch = (add + cur)[:WATCH_MAX]
            self._signals.extend(new_signals)
        with self._lock:
            for x in top:
                self._sealed_codes[x["code"]] = {
                    "ts": now.strftime("%H:%M:%S"), "one_word": bool(x["one_word"])}
        self._save()
        try:
            out = DATA_DIR / f"sealed_{now.strftime('%Y%m%d')}.json"
            out.write_text(json.dumps({"date": today, "at": now.strftime("%H:%M:%S"),
                                       "sealed": top, "subs": subs,
                                       "pending": pend}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        except Exception as e:
            print(f"[intel] 封板账本写入失败: {type(e).__name__}: {e}")
        print(f"[intel] 封板通道：{len(top)} 只出排队单，派生 {len(subs)} 只替代观察")

    def _reset_sealed_today(self):
        """手动补跑前清理：今日旧封板信号、旧替代项、今日排队单条目（普通加速单不动）。"""
        with self._lock:
            self._signals = [x for x in self._signals if x.get("kind") != "seal"]
            self._watch = [w for w in self._watch if w.get("state") != "sub"]
        today = datetime.now().strftime("%Y-%m-%d")
        for p in list(REPORTS_DIR.glob(f"pending_buy_confirm_*{today}*.json")):
            if p.name.endswith(".confirmed.json"):
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"[intel] 重置排队单读取失败 {p.name}: {type(e).__name__}: {e}")
                continue
            items = list(d.get("items") or [])
            keep = [i for i in items if not i.get("is_limit_up")]
            if len(keep) == len(items):
                continue
            d["items"] = keep
            if not keep:
                # 不留空单（前端会弹"待确认 0 项"），但保留文件作账，改状态即可
                d["status"] = "expired"
                d["note"] = "当日排队单已被手动补跑重置"
            p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 查询 ----------------
    def snapshot(self, md=None):
        with self._lock:
            watch = []
            rows = {}
            if md is not None:
                try:
                    with md.lock:
                        for r in list(getattr(md, "full_rows", []) or []):
                            rows[r["code"]] = r
                except Exception:
                    rows = {}
            for w in self._watch:
                r = rows.get(w["code"]) or {}
                watch.append({
                    **w,
                    "price": r.get("price"), "pct": r.get("pct"),
                    "vol_ratio": r.get("vol_ratio"),
                    "amount_yi": r.get("amount_yi"),
                })
            return {
                "updated_at": datetime.now().strftime("%H:%M:%S"),
                "items": self._items[:40],
                "clues": self._clues[:12],
                "watch": watch,
                "signals": self._signals[-12:],
                "sources": list(self._src_state.values()),
                "stats": {
                    "items": len(self._items),
                    "clues": len(self._clues),
                    "watch": len(self._watch),
                    "signals": len(self._signals),
                    "L3": sum(1 for x in self._items if x["level"] >= 3),
                },
                "theme_index": theme_index.instance().snapshot(),
            }

    def watch_add(self, code, name="", theme="", md=None):
        with self._lock:
            if any(w["code"] == code for w in self._watch):
                return False, "已在关注池"
            px = 0.0
        try:
            if md is not None:
                with md.lock:
                    for r in list(getattr(md, "full_rows", []) or []):
                        if r["code"] == code:
                            px = float(r.get("price") or 0)
                            name = name or r.get("name") or ""
                            break
        except Exception as e:
            print(f"[intel] 关注池补名称失败 {code}: {type(e).__name__}: {e}")
        if not name:
            name = theme_index.instance().name_of(code) or code
        with self._lock:
            self._watch.insert(0, {
                "code": code, "name": name, "theme": theme, "level": 3,
                "clue_count": 0, "clues": [],
                "added_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "base_price": px, "base_pct": 0, "why": "手动加入",
                "state": "watching",
            })
            self._watch = self._watch[:WATCH_MAX]
        self._save()
        return True, "已加入关注"

    def watch_remove(self, code):
        with self._lock:
            n = len(self._watch)
            self._watch = [w for w in self._watch if w["code"] != code]
            changed = len(self._watch) != n
        if changed:
            self._save()
        return changed

    # ---------------- 线程 ----------------
    def start(self, md=None):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, args=(md,), name="intel-sentinel",
                                        daemon=True)
        self._thread.start()
        print("[intel] 情报哨兵线程已启动")

    def _loop(self, md):
        last_fetch = 0.0
        while not self._stop.wait(TICK_SEC if last_fetch else 1):
            try:
                if time.time() - last_fetch >= REFETCH_SEC:
                    self.refresh(md)
                    last_fetch = time.time()
                if in_session():
                    self.sealed_tick(md)
                # 短线精灵事件流（2026-12-15）：每 30s 扫一轮涨停池状态机，
                # 首封/炸板/回封各上报一次确认台评审。只记账不出单，出单仍走 sealed_tick。
                try:
                    import zt_events
                    if in_session():
                        zt_events.step(md)
                    # 分时反查（2026-12-16 E 项）：每 5 分钟给「今天封过、事件流零炸板」的票
                    # 拉一次分时，把采样漏掉的破板段补进事件流（每轮最多 6 只，滚着查完）
                    _hm2 = datetime.now().hour * 100 + datetime.now().minute
                    if (930 <= _hm2 <= 1455 and _hm2 % 5 == 0
                            and time.time() - getattr(self, "_recon_at", 0.0)
                            >= zt_events.RECONCILE_EVERY):
                        self._recon_at = time.time()
                        zt_events.reconcile(md)
                except Exception as e:
                    print(f"[zt] 事件流异常: {type(e).__name__}: {e}")
                # 影子账本（2026-12-15）：确认台弹过的单一律记账，按 50 万虚拟成交。
                # 只在交易时段采，收盘 15:05 后做一次合账 + 结算前一日 + 出打分报告。
                try:
                    import shadow_book as _sb
                    _now = datetime.now()
                    _hm = _now.hour * 100 + _now.minute
                    if 915 <= _hm <= 1505:
                        _sb.collect()
                        _sb.sync()
                        # 次日 09:32 把影子持仓的卖点推到确认台（开盘跳空分档给动作）
                        if 932 <= _hm <= 940 and not self._shadow_sell_done:
                            self._shadow_sell_done = True
                            _sb.plan_sell()
                    elif _hm >= 1505 and not self._shadow_done:
                        self._shadow_done = True
                        _sb.daily()
                        print("[shadow] 收盘合账完成")
                except Exception as e:
                    print(f"[shadow] 记账异常: {type(e).__name__}: {e}")
                if in_session():
                    self.tick(md)
            except Exception as e:
                print(f"[intel] 线程异常: {type(e).__name__}: {e}")


# ==================== 纯函数（可单测） ====================
def chase_guard(chg5, price, high):
    """追高保护：5 分钟已经涨很多、又刚从当日高点掉下来 → 不出单。

    2026-12-16 复盘：09:36–09:43 弹出的 8 只里 6 只当天转跌（双杰电气 7.86→7.48、
    长盈精密 29.17→27.73），两只出单价距当日最高只差 0.2%–0.3%——系统专挑
    "刚冲完那一下"出单，成交后只剩回落。加速信号本来就是瞬时斜率，必须补这道闸。
    """
    try:
        chg5 = float(chg5 or 0)
        price = float(price or 0)
        high = float(high or 0)
    except (TypeError, ValueError):
        return True, ""
    if price <= 0 or high <= 0:
        return True, ""
    giveback = (high - price) / high * 100
    if chg5 >= CHASE_CHG5 and giveback >= CHASE_GIVEBACK:
        return False, f"追高回落：5 分钟 +{chg5:.1f}%，距当日高点 -{giveback:.1f}%"
    return True, ""


def theme_rank_gate(code, rows, ti, min_zt=THEME_MIN_ZT, top_n=THEME_TOP_N):
    """题材地位闸：只在「题材今日涨停 ≥3 家」且「本票在题材内涨幅前 3」时放行。

    为什么必须加：7 只涨停里 7 只都不在关注池，池子靠"消息线索→题材→个股"派生，
    而加速通道专收没涨起来的票——低位票 + 资金脉冲 = 出单即顶。涨停断链的根在这里。
    """
    try:
        themes = [t for t in (ti.themes_for(code) or []) if ti.kind_of(t) != "行业"]
    except Exception as e:
        return False, f"题材索引不可用（{type(e).__name__}）", 0, 0
    if not themes:
        return False, "无概念题材归属", 0, 0
    best = (False, f"题材不强（无 ≥{min_zt} 家涨停的题材）", 0, 0)
    for t in themes:
        members = []
        for c, _nm in (ti.codes_for(t) or []):
            r = rows.get(c)
            if r:
                members.append((float(r.get("pct") or 0), c))
        n_zt = sum(1 for p, _ in members if p >= SEAL_PCT)
        if n_zt < min_zt:
            continue
        members.sort(key=lambda x: -x[0])
        rank = next((i + 1 for i, (_p, c) in enumerate(members) if c == code), 99)
        if rank <= top_n:
            return True, f"{t} {n_zt} 家涨停·题材内第 {rank}", n_zt, rank
        best = (False, f"{t} 虽 {n_zt} 家涨停，但本票题材内第 {rank}", n_zt, rank)
    return best


def load_gate(path=None):
    """读昨日复盘闸门（reports/trade_gate_current.json）。

    返回 {} 表示"没有闸门/读不到"——一律按放行处理，绝不因为文件缺失停掉整条通道。
    2026-12-16 的断链是：闸门只挂在 market_scheduler 的候选定稿点，
    intel 的加速单和封板排队单完全不经过它，于是确认台上半截写"禁止开新仓"、
    下半截照弹 8 张买入单。
    """
    p = Path(path or GATE_FILE)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    sig = d.get("stage_signals") or {}
    return {
        "stage": d.get("stage") or "",
        "hard_block": bool(d.get("hard_block")),
        "mode": d.get("mode") or "",
        "max_board_days": int(d.get("max_board_days") or 0),
        "position_cap_pct": d.get("position_cap_pct"),
        "review_date": d.get("source_review_date") or "",
        "signals": sig,
        "generated_at": d.get("generated_at") or "",
    }


def pick_candidates(theme, rows, ti, limit=5):
    """题材 + 全A快照 → [(code, name, price, pct, why)]。无快照时退化为索引前 N 只。"""
    codes = ti.codes_for(theme)
    if not codes:
        return []
    if not rows:
        return [(c, n, 0.0, 0.0, "索引命中（无实时快照）") for c, n in codes[:limit]]
    cand = []
    for code, iname in codes:
        r = rows.get(code)
        if not r:
            continue
        name = r.get("name") or iname
        if "ST" in str(name).upper() or "退" in str(name):
            continue
        px = float(r.get("price") or 0)
        pct = float(r.get("pct") or 0)
        amt = float(r.get("amount_yi") or 0)
        mv = float(r.get("mv_yi") or 0)
        vr = float(r.get("vol_ratio") or 0)
        if px < 2 or amt < 0.3:
            continue
        if mv and not (15 <= mv <= 2000):
            continue
        if pct >= 9.7 or pct <= -5:      # 已封板 / 大跌都不进关注
            continue
        score = pct * 0.6 + min(amt, 30) * 0.8 + min(vr, 5) * 1.2
        why = f"{theme}·{pct:+.1f}%·成交{amt:.1f}亿·量比{vr:.1f}"
        cand.append((score, code, name, px, pct, why))
    cand.sort(key=lambda x: -x[0])
    out = []
    for _, code, name, px, pct, why in cand[:limit]:
        out.append((code, name, px, pct, why))
    return out


def pick_seal_themes(ti, code, cap=2, lo=5, hi=400):
    """封板票 → 做替代用的概念题材（纯函数，可单测）。

    两条筛选：①丢掉「行业」（计算机/电力设备 这种几百只的粗归类，替代出来的票跟它没关系）
    ②丢掉资金/财报/指数类伪题材（SUB_THEME_NOISE）
    排序按成分数升序：成分越少 = 越专属这只票的炒作理由（中恒电气→高压快充 59，
    而不是数据要素 199）。成分数未知的排在最后且不进结果。
    """
    out = []
    try:
        names = list(ti.themes_for(code) or [])
    except Exception:
        return []
    for t in names:
        try:
            if ti.kind_of(t) == "行业":
                continue
        except Exception as e:
            print(f"[intel] 题材类型读取失败 {t}: {type(e).__name__}: {e}")
        if any(n in str(t) for n in SUB_THEME_NOISE):
            continue
        try:
            n = int(ti.meta(t) or 0)
        except Exception as e:
            print(f"[intel] 题材成分数读取失败 {t}: {type(e).__name__}: {e}")
            n = 0
        if n <= 0:
            continue
        out.append((n, t))
    out.sort()
    return [t for n, t in out if lo <= n <= hi][:cap]


def theme_strength(ti, rows, theme):
    """题材今日强度 → (涨幅≥5% 的家数, 成分平均涨幅, 有效家数)。

    替代标的不能只看"题材成分数少"：西安饮食最窄的是「地摊经济」30 只，
    但今天真正在动的是「旅游酒店」41 只 —— 按成分数选会替到赛力斯/宗申动力这种
    八竿子打不着的票。改成看"这个题材今天有多少只票在涨"，谁在被资金做就替谁。
    """
    try:
        codes = ti.codes_for(theme) or []
    except Exception as e:
        print(f"[intel] 题材成分读取失败 {theme}: {type(e).__name__}: {e}")
        return 0, -99.0, 0
    n5 = 0
    tot = 0.0
    n = 0
    for code, _ in codes:
        r = rows.get(code)
        if not r:
            continue
        pct = float(r.get("pct") or 0)
        n += 1
        tot += pct
        if pct >= 5:
            n5 += 1
    return n5, (tot / n if n else -99.0), n


def _today_confirm_count():
    """今日已生成的待确认买入单条数（用于单日上限，防刷单）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    n = 0
    try:
        for p in REPORTS_DIR.glob(f"pending_buy_confirm_*{today}*.json"):
            if p.name.endswith(".confirmed.json"):
                continue
            d = json.loads(p.read_text(encoding="utf-8"))
            # 一字/封板排队单（is_limit_up=True）走另一条漏斗，不占加速单的 8 单额度
            n += sum(1 for i in (d.get("items") or []) if not i.get("is_limit_up"))
    except Exception as e:
        print(f"[intel] 统计今日待确认单失败: {type(e).__name__}: {e}")
    return n


def accel_signal(pct, chg5, vol_ratio, speed_1m, mkt_pct=0.0, price=None, open_px=None):
    """加速判据。返回 (bool, 理由)。

    【2026-12-14 修】加「相对强度」：只看绝对涨幅，在普涨日（或开盘前几分钟）
    全市场都在涨，等于没筛。要求当日涨幅跑赢上证 mkt_pct 至少 ACCEL_REL_EDGE 个点。
    四川长虹 600839 就是典型：09:30 冲 +2.0%、量比 5.6 命中旧规则出了单，随后大跌。
    """
    pct = float(pct or 0)
    chg5 = float(chg5 or 0)
    vr = float(vol_ratio or 0)
    sp1 = float(speed_1m or 0)
    rel = pct - float(mkt_pct or 0)
    if pct >= 9.7:
        return False, ""
    # 【2026-12-14 追加】不破竞价开盘价：抢筹成功的票开盘后不会跌破竞价价。
    # 五洲新春 603667：竞价高开 +8.15% 到 60.01，10:05 出单时已回落到 59.53（破了开盘价），
    # 之后炸板 —— 这类"开盘即巅峰"的加速是诱多，必须挡掉。
    if price and open_px and float(open_px) > 0 and float(price) < float(open_px) * 0.995:
        return False, ""
    if chg5 >= ACCEL_CHG5_STRONG and sp1 > 0 and rel >= ACCEL_REL_EDGE:
        return True, f"5分钟+{chg5:.1f}%·强于大盘{rel:.1f}"
    if chg5 >= ACCEL_CHG5 and vr >= ACCEL_VOL_RATIO and sp1 >= 0 and rel >= ACCEL_REL_EDGE:
        return True, f"5分钟+{chg5:.1f}%·量比{vr:.1f}·强于大盘{rel:.1f}"
    if pct >= ACCEL_NEAR_ZT and vr >= 2.0 and sp1 >= ACCEL_SPEED_1M:
        return True, f"临近涨停{pct:.1f}%·量比{vr:.1f}"
    return False, ""


def build_confirm_items(code, name, price, theme="", why="", source="情报哨兵",
                        session="盘中", cash=None, lots=None, limit_up=False,
                        scale=1.0):
    """生成待确认买入单条目并落盘。返回 (item, err)。

    写单规则与 market_scheduler.write_pending_buy_confirm 完全一致：
    文件名 pending_buy_confirm_<session>_<YYYY-MM-DD>.json，status=pending，
    item 带 actual_lots/actual_shares=0 等确认台所需字段。
    追加策略：当天已有 pending 单则追加（避免遮住 09:25/13:40 的单），否则新建。
    """
    try:
        px = float(price or 0)
        if px <= 0:
            return None, "价格无效"
        lot = 200 if str(code).startswith("688") else 100
        # 2026-12-15：显式传 lots=0 要保留成 0 手（指令台判「放弃」的单只登记、默认不可买），
        # 不能被 max(1, ...) 兜底成 1 手。lots=None 才按现金自动算。
        zero_lots = lots is not None and int(lots or 0) <= 0
        if lots is None:
            if cash is None:
                cash = _load_cash()
            # scale：闸门只要求"减仓"（不是禁止）时按比例折仓；禁止开仓走 lots=0，
            # 绝不把"禁止"悄悄折成半仓（用户口径 2026-12-16：max_picks=0 保持禁止开仓）。
            budget = max(float(cash or 0) * CONFIRM_CASH_PCT *
                         max(0.0, min(float(scale or 1.0), 1.0)), 0)
            lots = int(budget / (px * lot)) if px * lot > 0 else 0
        lots = 0 if zero_lots else max(1, min(int(lots or 0), CONFIRM_MAX_LOTS))
        shares = lots * lot
        item = {
            "name": name, "symbol": code, "session": session,
            "suggest_price": round(px, 3), "suggest_lots": lots, "suggest_shares": shares,
            "actual_lots": 0, "actual_shares": 0, "actual_price": 0,
            "is_limit_up": bool(limit_up),
            "note": f"{source}｜{theme}｜{why}｜{datetime.now().strftime('%H:%M')}",
        }
        path = _append_or_create(item, session)
        print(f"[intel] 已生成待确认买入单 {name}({code}) -> {path}")
        # 影子账本同步记一笔（不等 30s 轮询，防止 pending 被重置清空前没采到）
        try:
            import shadow_book
            shadow_book.record(code, name, px, lots,
                               note=str(item.get("note") or "")[:120], source="confirm")
        except Exception as e:  # noqa: BLE001
            # 账本写失败不能连带把已有确认单弄丢，但必须留痕，否则账本会静默缺笔
            print(f"[intel] 影子账本记失败 {code} {name}: {type(e).__name__}: {e}")
        return item, ""
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"


def _today():
    return datetime.now().strftime("%Y-%m-%d")


def _pending_path(session):
    return REPORTS_DIR / f"pending_buy_confirm_{str(session).replace(':', '')}_{_today()}.json"


def _append_or_create(item, session):
    """优先追加到今天最新的未写库买入单，避免新文件把旧单挤出确认台。"""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    cands = sorted(REPORTS_DIR.glob(f"pending_buy_confirm_*_{_today()}*.json"), reverse=True)
    cands = [p for p in cands if not p.name.endswith(".confirmed.json")]
    for p in cands:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("status") != "pending":
            continue
        if any(i.get("symbol") == item["symbol"] for i in d.get("items", [])):
            return p          # 同票已在单里，幂等
        d.setdefault("items", []).append(item)
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        return p
    path = _pending_path(session)
    data = {
        "date": _today(), "session": session, "deadline": "15:00", "status": "pending",
        "instruction": ("情报哨兵/指令台生成的盘中待确认买入单：请在 15:00 前把实际买入的手数"
                        "填入 actual_lots（未买入保持 0）；确认台点「买入」会立即写库。"),
        "items": [item],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _load_cash():
    """读 50 万模拟盘可用现金（reports/backtest_database.json）；失败返回 0。"""
    try:
        db = json.loads((REPORTS_DIR / "backtest_database.json").read_text(encoding="utf-8"))
        return float(db.get("available_cash") or 0)
    except Exception:
        return 0.0


_INSTANCE = None
_INST_LOCK = threading.Lock()


def instance():
    global _INSTANCE
    with _INST_LOCK:
        if _INSTANCE is None:
            _INSTANCE = IntelSentinel()
        return _INSTANCE


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        assert classify("国务院印发《全国统一大市场建设指引》")[0] == 3
        assert classify("美国商务部将多家中国芯片企业列入实体清单")[0] >= 2
        assert classify("某地发生地震")[0] == 1
        print("[1] 分级 PASS")
        th = extract_themes("华为徐直军透露2026年昇腾发货量突破百万，国产AI算力竞争加剧")
        print("[2] 题材:", th)
        assert th, "应命中题材"
        assert accel_signal(5.2, 2.0, 2.5, 0.4)[0] is True
        assert accel_signal(5.2, 3.2, 0.8, 0.4)[0] is True      # 强加速不看量比
        assert accel_signal(5.2, 2.0, 1.0, 0.4)[0] is False     # 涨幅够但没放量
        assert accel_signal(9.9, 5.0, 5.0, 1.0)[0] is False   # 已涨停不追
        assert accel_signal(3.0, 0.5, 1.0, 0.1)[0] is False
        print("[3] 加速判据 PASS")
        print("[selftest] PASS")
    elif "--warm" in sys.argv:
        s = instance()
        s.refresh(None)
        print(json.dumps(s.snapshot(None)["stats"], ensure_ascii=False))
    else:
        print(__doc__)
