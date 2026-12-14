"""港股 / 美股分开看的取数用例（2026-12-12）。

两者语境不同，不能当成「一条外盘行情」：
- 美股：A 股开盘时已收盘，看「隔夜板块定调 → A 股映射题材」，不依赖东财全市场
- 港股：与 A 股同开，只盯「A 股买不到 + 今天在动」的独立标的

不依赖外网：把 `_qt_text` 换成假报文，只验解析、排序、映射与异动筛选。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import overseas_fetcher as of


def _line(prefix, code, name, price, pct, amount_yuan=1e9, ts="2026-12-11 16:00:00"):
    """拼一条腾讯 qt 报文行：字段位与真实布局对齐（见 overseas_fetcher 模块 docstring）。"""
    f = [""] * 60
    prev = price / (1 + pct / 100.0)
    f[0] = "1"
    f[1] = name
    f[2] = code
    f[3] = str(price)
    f[4] = str(prev)
    f[5] = str(price)
    f[30] = ts
    f[31] = str(round(price - prev, 4))
    f[32] = str(pct)
    f[33] = str(price)
    f[34] = str(price)
    f[36] = "1000"
    f[37] = str(amount_yuan)
    return 'v_%s%s="%s";' % (prefix, code, "~".join(f))


def test_us_overnight_maps_sector_to_a_share(monkeypatch):
    """板块按涨幅排序，且每个板块带着它的 A 股映射——这是隔夜美股唯一的落点。"""
    text = "".join([
        _line("us", "SMH", "半导体ETF", 427.0, 3.9),
        _line("us", "SOXX", "芯片ETF", 300.0, 3.8),
        _line("us", "XLE", "能源ETF", 58.8, -4.8),
        _line("us", "IXIC", "纳斯达克", 21000.0, 1.1),
        _line("us", "AVGO", "博通", 400.0, 8.7, 5e9),
        _line("us", "NVDA", "英伟达", 180.0, 5.0, 8e9),
    ])
    monkeypatch.setattr(of, "_qt_text", lambda syms: text)
    d = of.us_overnight()

    assert d["ok"] is True
    assert d["top"][0]["name"] == "半导体", "涨幅最高的是半导体 ETF"
    assert d["top"][0]["a_map"], "每个板块必须带 A 股映射，否则这张卡没有落地价值"
    assert "能源" in [x["name"] for x in d["bottom"]], "跌的板块要能看见（避险信号）"
    assert [x["name"] for x in d["leaders"]][:2] == ["博通", "英伟达"], "龙头按涨幅降序"
    assert any(i["name"] == "纳斯达克" for i in d["indices"])
    assert d["asof"] == "2026-12-11 16:00"


def test_us_overnight_empty_when_source_dead(monkeypatch):
    monkeypatch.setattr(of, "_qt_text", lambda syms: "")
    d = of.us_overnight()
    assert d["ok"] is False and d["top"] == []


def test_hk_solo_hot_needs_both_pct_and_volume(monkeypatch):
    """异动要「涨得够多 + 有量」：只有涨幅没成交额的票是拉不动的，不该进 hot。"""
    text = "".join([
        _line("hk", "00100", "MINIMAX-W", 227.6, 22.1, 1.1e10),
        _line("hk", "02513", "智谱", 417.4, 5.3, 6.4e9),      # 涨幅不够 6%
        _line("hk", "00325", "布鲁可", 30.0, 9.0, 1e7),        # 涨幅够但只有 0.1 亿，无量
        _line("hk", "09988", "阿里巴巴-W", 84.4, -1.06, 5.1e9),
    ])
    monkeypatch.setattr(of, "_qt_text", lambda syms: text)
    d = of.hk_solo()

    assert d["ok"] is True
    assert [x["code"] for x in d["hot"]] == ["00100"], "只有 MiniMax 同时满足涨幅与成交额"
    assert d["rows"][0]["code"] == "00100", "列表按涨幅降序"
    by_code = {x["code"]: x for x in d["rows"]}
    assert by_code["00100"]["logic"], "每个标的都要有一句「为什么值得看」"
    assert by_code["00100"]["connect"] is True


def test_hk_solo_logic_table_covers_all_configured():
    """config 里每只票都要有逻辑与「是否港股通」标记，缺了界面上就是一行裸数字。"""
    for code, name, logic, conn in config.HK_SOLO:
        assert len(code) == 5 and code.isdigit(), f"港股代码必须是 5 位数字：{code}"
        assert logic, f"{name} 缺一句话逻辑"
        assert isinstance(conn, bool)


def test_us_overnight_theme_needs_two_stocks(monkeypatch):
    """主题传导：至少两只成分有数据才算「这个主题在动」，否则单票暴涨会伪造方向。"""
    text = "".join([
        _line("us", "IONQ", "IonQ", 40.0, 9.0),      # 量子只回来一只
        _line("us", "COIN", "Coinbase", 200.0, -7.0),
        _line("us", "MSTR", "MicroStrategy", 150.0, -6.0),
    ])
    monkeypatch.setattr(of, "_qt_text", lambda syms: text)
    d = of.us_overnight()
    names = [t["name"] for t in d["themes"]]
    assert "量子科技" not in names, "只有一只不算主题"
    assert "虚拟货币" in names
    coin = [t for t in d["themes"] if t["name"] == "虚拟货币"][0]
    assert coin["pct"] < 0 and coin["a_map"] == "数字货币"


def test_hk_core_state_labels(monkeypatch):
    """性价比标签：先看回撤深浅，再看站不站 20 日线——这是「值不值得布局」的全部依据。"""
    assert of._hk_core_state(0.45, 0.02)[1] == "深跌转强"
    assert of._hk_core_state(0.45, -0.02)[1] == "深跌未稳"
    assert of._hk_core_state(0.05, 0.03)[1] == "高位强势"
    assert of._hk_core_state(0.05, -0.03)[1] == "高位回落"
    assert of._hk_core_state(0.20, 0.0)[1] == "中位震荡"
    assert of._hk_core_state(None, None) == ("", ""), "没算出位置时不能编标签"


def test_hk_core_keeps_config_order(monkeypatch):
    """核心资产按 config 顺序返回：腾讯/阿里不能因为当天跌了就掉出视野。"""
    text = "".join([
        _line("hk", "00700", "腾讯", 347.2, -0.63),
        _line("hk", "09988", "阿里巴巴", 84.4, -1.06),
        _line("hk", "03690", "美团", 96.5, 6.13),
    ])
    monkeypatch.setattr(of, "_qt_text", lambda syms: text)
    monkeypatch.setattr(of, "hk_core_pos_load", lambda: {})
    d = of.hk_core()
    assert [r["name"] for r in d["rows"]] == ["腾讯", "阿里巴巴", "美团"]
    assert d["has_pos"] is False and all(r["state"] == "" for r in d["rows"])
