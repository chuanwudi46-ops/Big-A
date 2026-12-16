#!/usr/bin/env python3
"""估值与情绪模块（真实公开数据）。

产物：`web/data/valuation.json`，前端「估值情绪」tab 消费。

四类数据，各有各的更新节奏，**所以本模块分两档刷新**：

| 数据 | 源 | 更新节奏 | 本模块处理 |
|---|---|---|---|
| 宽基 PE / 股息率 | 中证指数官方 `index_value_csindex` | T 日盘后 | full 档 |
| 宽基 PE 历史 | 乐咕乐股 `stock_index_pe_lg` | T 日 | full 档 |
| 申万一级行业 PE/PB | 申万宏源 `index_analysis_daily_sw` | T 日 | full 档（增量补最近一段） |
| 10Y 国债收益率 | 中债 `bond_china_yield` | T 日 | full 档 |
| 六大情绪指标 | 腾讯指数 / 东财 / 新浪 / 交易所两融 / 上交所期权风险指标 | 盘中实时 | **sent 档（每 30 分钟）** |

为什么分档：行业 + 宽基 + 国债一轮要 40~90 秒，盘中每 30 分钟跑一次不值；
而情绪指标一轮只要 10~20 秒，盘中刷新才有意义（成交额、升贴水、波动率都是盘中量）。
于是 `score` 阶段只跑 sent 档，`close` 与新增的盘后 `val` 阶段跑 full 档。

缓存（`web/data/cache/`，与 K 线缓存一起被 Actions Cache 复用）：
- val_bond.parquet      10Y 国债日度（2005 起，只补最近 2 年）
- val_index_pe.parquet  宽基 PE 日度
- val_industry.parquet  申万一级行业 PE/PB/股息率日度
- val_margin.parquet    两市融资买入额日度（交易所官方，T+1）
- val_iv.json           上交所官方 30 天 ATM 隐含波动率（QVIX 停更后的接续序列）

口径声明（前端也会展示，避免误读）：
- 恐惧贪婪指数是**本地合成**：5 项指标近一年分位等权平均，不含杠杆水平，
  与原 App 的专有算法不同，数值不可直接对比。
- 波动率自 2026-11-19 起改用上交所官方期权风险指标合成（第三方 QVIX 源于 11/18 停更）。
- 杠杆水平改用交易所官方两融；沪市单位是「元」、深市官方是「亿元」，必须换算后再相加。
"""
from __future__ import annotations

import bisect
import calendar
import datetime as dt
import json
import math
import pathlib
import warnings

import akshare as ak
import pandas as pd

import clock

warnings.filterwarnings("ignore")

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "web" / "data"
CACHE = DATA / "cache"
CACHE.mkdir(parents=True, exist_ok=True)

BOND_FP = CACHE / "val_bond.parquet"
PE_FP = CACHE / "val_index_pe.parquet"
IND_FP = CACHE / "val_industry.parquet"
MARGIN_FP = CACHE / "val_margin.parquet"
IV_FP = CACHE / "val_iv.json"
OUT_FP = DATA / "valuation.json"

# 宽基：中证官方代码 -> 展示名；LG_NAME 是乐咕历史接口认的名字（中证全指没有）
WIDE = {
    "沪深300": ("000300", "沪深300"),
    "中证500": ("000905", "中证500"),
    "中证800": ("000906", "中证800"),
    "上证50": ("000016", "上证50"),
    "中证1000": ("000852", "中证1000"),
    "中证全指": ("000985", None),
}
LG_NAME = {k: v[1] for k, v in WIDE.items() if v[1]}
# 新浪指数日线（与乐咕的指数点位同日完全一致，可用来把月度 PE 展开成日频）
IDX_SINA = {"沪深300": "sh000300", "中证500": "sh000905", "中证800": "sh000906",
            "上证50": "sh000016", "中证1000": "sh000852"}

# 回补窗口：多留几天，覆盖长假与数据商补录
BOND_BACKFILL_DAYS = 40
IND_BACKFILL_DAYS = 45
IND_FULL_YEARS = 3
# 国债只保留 FED 用得到的区间：FED 分位是「近 10 年」，多留 1 年防窗口边界。
# 为什么要卡住：`bond_china_yield` 只能按年抓，从 2005 起要 22 次请求（CI 首次要 3~5 分钟），
# 而 2015 起只需 12 次，估值仍然是同一套口径。
BOND_START_YEAR = 2015


# --------------------------------------------------------------------- utils
def _today() -> dt.date:
    """北京时间当天（CI runner 是 UTC，不能直接用 date.today）。"""
    return clock.today()


def ds(x) -> str:
    try:
        return pd.to_datetime(x).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return str(x)[:10]


TENCENT_KLINE = ("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get")


def index_kline(symbol: str, count: int = 420) -> pd.DataFrame:
    """腾讯指数日线，**含当日未收盘那一根**（date / close / amount 亿元）。

    为什么不用 akshare 的 index_zh_daily_tx：它把未收盘的当日 bar 过滤掉了，
    盘中拿到的永远是昨收 —— 那样即使每 15 分钟跑一次，情绪指标也一动不动。
    腾讯这根 bar 的成交额是当日累计值，单位万元，这里换算成元。
    """
    import time as _t
    import requests
    last = None
    for _ in range(3):
        try:
            r = requests.get(TENCENT_KLINE, params={"param": f"{symbol},day,,,{count},qfq"},
                             timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            rows = ((r.json().get("data") or {}).get(symbol) or {}).get("day") or []
            if not rows:
                raise RuntimeError("空数据")
            out = pd.DataFrame(
                [[x[0], float(x[2]), float(x[5] or 0), float(x[8] or 0) * 1e4] for x in rows],
                columns=["date", "close", "volume", "amount"])
            out["date"] = out["date"].map(ds)
            return out.drop_duplicates("date", keep="last").sort_values("date")
        except Exception as e:  # noqa: BLE001
            last = e
            _t.sleep(1.5)
    raise RuntimeError(f"腾讯指数K线失败({symbol}): {str(last)[:60]}")


def session_frac(t: dt.time | None = None) -> float:
    """当日连续竞价的时间进度 0~1（09:30-11:30 + 13:00-15:00，共 240 分钟）。

    只有一个用途：把盘中「累计成交额」折算成预估全天量。不做这步的话，
    上午 10 点直接拿 1 小时的成交额去比 20 日全天均量，会永远判成极度缩量。
    """
    t = t or clock.now().time()
    def mins(a, b):
        return a.hour * 60 + a.minute - (b.hour * 60 + b.minute)
    am0, am1 = dt.time(9, 30), dt.time(11, 30)
    pm0, pm1 = dt.time(13, 0), dt.time(15, 0)
    if t <= am0:
        return 1 / 240
    if t <= am1:
        return max(1, mins(t, am0)) / 240
    if t <= pm0:
        return 120 / 240
    if t <= pm1:
        return (120 + max(1, mins(t, pm0))) / 240
    return 1.0


def fnum(x, d=4):
    try:
        v = float(x)
        if pd.isna(v):
            return None
        return round(v, d)
    except Exception:  # noqa: BLE001
        return None


def _read(fp: pathlib.Path, keys: list[str]) -> pd.DataFrame:
    if fp.exists():
        try:
            return pd.read_parquet(fp)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 读缓存失败 {fp.name}: {str(e)[:60]}")
    return pd.DataFrame(columns=keys)


def _write(fp: pathlib.Path, df: pd.DataFrame) -> None:
    if df is None or df.empty:
        return
    try:
        df.to_parquet(fp, index=False)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 写缓存失败 {fp.name}: {str(e)[:60]}")


def rank(vals, v):
    """当前值在序列中的分位（越小越便宜 / 越低）。"""
    s = [x for x in vals if x is not None and not pd.isna(x)]
    if not s or v is None or pd.isna(v):
        return None
    return round(sum(1 for x in s if x <= v) / len(s) * 100, 1)


def rollrank(s, win=252, minp=60):
    return s.rolling(win, min_periods=minp).apply(lambda a: (a <= a.iloc[-1]).mean() * 100)


def level(p, inverse=False):
    if p is None or pd.isna(p):
        return "数据不足"
    q = 100 - p if inverse else p
    if q < 20:
        return "近一年极低"
    if q < 40:
        return "近一年较低"
    if q < 60:
        return "近一年中立"
    if q < 80:
        return "近一年较高"
    return "近一年极高"


def series(rows: pd.DataFrame, valcol: str, refcol: str | None = None) -> list:
    out = []
    for _, r in rows.iterrows():
        v = fnum(r[valcol], 3)
        if v is None:
            continue
        out.append([ds(r["date"]), v, fnum(r[refcol], 3) if refcol else None])
    return out


def bond_map(df: pd.DataFrame) -> dict:
    if df is None or df.empty:
        return {}
    return dict(zip(df["date"], df["y10"]))


def bond_on_or_before(bond: dict, d: str):
    """取 <= d 的最近一个交易日（返回 (日期, 收益率)）。"""
    if not bond:
        return None, None
    if d in bond:
        return d, bond[d]
    ks = [x for x in bond if x <= d]
    return (max(ks), bond[max(ks)]) if ks else (None, None)


def bond_at(bond: dict, d: str):
    """取某日 10Y 收益率；缺失回退到最近的前一个交易日（FED 需要「当日无值也有值」）。"""
    return bond_on_or_before(bond, d)[1]


# ----------------------------------------------------------------- 10Y 国债
def refresh_bond(full: bool = False) -> pd.DataFrame:
    """中债国债收益率曲线。接口按年返回稳定，跨年长区间会返回空，故按年抓。"""
    df = _read(BOND_FP, ["date", "y10"])
    if full or df.empty:
        years = list(range(BOND_START_YEAR, _today().year + 1))
    else:
        years = [d[:4] for d in (str(_today().year - 1), str(_today().year))]
        years = sorted({int(y) for y in years})
    frames = [df[["date", "y10"]]] if not df.empty else []
    for y in years:
        try:
            b = ak.bond_china_yield(start_date=f"{y}0101", end_date=f"{y}1231")
            if b is None or len(b) == 0:
                continue
            g = b[b["曲线名称"] == "中债国债收益率曲线"]
            frames.append(pd.DataFrame({"date": g["日期"].map(ds),
                                        "y10": g["10年"].map(lambda x: fnum(x, 4))}))
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 国债 {y}: {str(e)[:60]}")
    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["date", "y10"])
    out = out.dropna(subset=["y10"]).drop_duplicates("date", keep="last").sort_values("date")
    _write(BOND_FP, out)
    last = out["date"].iloc[-1] if len(out) else "-"
    print(f"[val] 10Y国债 点数={len(out)} 最新={last}")
    return out


# ----------------------------------------------------------------- 宽基 PE
def _daily_pe(monthly: pd.DataFrame, closes: dict) -> pd.DataFrame:
    """把月度 PE 展开成日频 PE。

    为什么必须这么做：`stock_index_pe_lg` 返回的是**月度**序列（2005 起约 260 条），
    直接画出来就是「一个月一个点」，看起来像数据没更新 —— 这是估值曲线观感差的真正原因，
    不是接口慢。

    做法：某个交易日的 PE = 当日收盘 / 最近一期每股盈利，而每股盈利由月度 PE 反推
    （EPS = 收盘 / PE）。这等价于「盈利按最近一期保持、价格逐日变动」，
    和真实日频 PE 的口径一致（真实 PE 的盈利本来也是季度才更新一次）。
    每个月的第一条用当月 PE 反推 EPS，再用日线收盘逐日展开。
    """
    if monthly.empty or not closes:
        return pd.DataFrame(columns=["date", "pe"])
    dates = sorted(closes)
    m_dates, m_eps = [], []
    for _, r in monthly.iterrows():
        d = r["date"]
        # 该月 PE 对应的交易日：取 <= 月度日期 的最近一个交易日
        pos = bisect.bisect_right(dates, d) - 1
        if pos < 0 or not r["pe"]:
            continue
        m_dates.append(dates[pos])
        m_eps.append(closes[dates[pos]] / float(r["pe"]))
    if not m_dates:
        return pd.DataFrame(columns=["date", "pe"])
    out = []
    j = -1
    for d in dates:
        while j + 1 < len(m_dates) and m_dates[j + 1] <= d:
            j += 1
        if j < 0:
            continue
        pe = closes[d] / m_eps[j] if m_eps[j] else None
        if pe and 0 < pe < 1000:
            out.append({"date": d, "pe": round(pe, 2)})
    return pd.DataFrame(out)


def refresh_index_pe(bond: dict) -> pd.DataFrame:
    """宽基 PE：乐咕月度 PE × 新浪日线 -> 日频 PE，写缓存。

    这一步把「月更」变成「日更」，是估值曲线能跟住行情的前提。
    日线拿不到时退回月度序列（宁可稀疏，也不空着）。
    """
    frames = []
    for label, lg in LG_NAME.items():
        try:
            raw = ak.stock_index_pe_lg(symbol=lg)
            monthly = pd.DataFrame({"date": raw["日期"].map(ds),
                                    "pe": raw["滚动市盈率"].map(lambda x: fnum(x, 2))})
            monthly = monthly.dropna(subset=["pe"]).sort_values("date")
            closes = {}
            try:
                daily = ak.index_zh_daily_sina(symbol=IDX_SINA[label])
                closes = {ds(d): float(c) for d, c in zip(daily["date"], daily["close"])}
            except Exception as e:  # noqa: BLE001
                print(f"[warn] {label} 日线: {str(e)[:60]}")
            f = _daily_pe(monthly, closes)
            if f.empty:
                f = monthly
                print(f"[warn] {label} 日线缺失，退回月度 PE {len(f)} 点")
            else:
                print(f"[val] {label} 月度{len(monthly)} -> 日频{len(f)} 点")
            f["label"] = label
            frames.append(f[["date", "label", "pe"]])
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {label} PE: {str(e)[:70]}")
    if not frames:
        return _read(PE_FP, ["date", "label", "pe"])
    out = pd.concat(frames, ignore_index=True).dropna(subset=["pe"])
    out = out.drop_duplicates(["date", "label"], keep="last").sort_values(["label", "date"])
    _write(PE_FP, out)
    return out


def refresh_wide(bond: dict) -> list[dict]:
    """中证官方当前一期 PE / 股息率。拿不到时前端仍有历史 FED 可看，不阻断。"""
    got = {}
    for label, (code, _) in WIDE.items():
        try:
            df = ak.index_value_csindex(symbol=code)
            r = df.iloc[0]
            got[label] = {"code": code, "date": str(r["日期"]), "pe": fnum(r["市盈率1"], 2),
                          "dv": fnum(r["股息率1"], 2)}
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {label} 官方估值: {str(e)[:60]}")
    return got


# ------------------------------------------------------------- 申万一级行业
def _months(start: dt.date, end: dt.date) -> list[tuple[int, int]]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def refresh_industry(full: bool = False) -> pd.DataFrame:
    """申万一级行业日度 PE/PB/股息率。

    接口按「起止日期」返回区间内的日度数据，单次跨度不宜过长，故按月分段。
    full 首次拉近 3 年（36 个月）；之后只补最近 2 个月 —— 这是把刷新成本
    从 90 秒压到 5 秒的关键，否则盘中根本跑不起 full 档。
    """
    df = _read(IND_FP, ["date", "name", "code", "pe", "pb", "dv"])
    today = _today()
    if df.empty:
        full = True
    if full:
        start = dt.date(today.year - IND_FULL_YEARS, today.month, 1)
    else:
        last = pd.to_datetime(df["date"]).max().date()
        start = last - dt.timedelta(days=IND_BACKFILL_DAYS)
    frames = [df] if not df.empty else []
    for y, m in _months(start, today):
        s = f"{y}{m:02d}01"
        e = min(dt.date(y, m, calendar.monthrange(y, m)[1]), today).strftime("%Y%m%d")
        try:
            raw = ak.index_analysis_daily_sw("一级行业", s, e)
            if raw is None or not len(raw):
                continue
            frames.append(pd.DataFrame({
                "date": raw["发布日期"].map(ds),
                "name": raw["指数名称"].astype(str),
                "code": raw["指数代码"].astype(str),
                "pe": raw["市盈率"].map(lambda x: fnum(x, 2)),
                "pb": raw["市净率"].map(lambda x: fnum(x, 2)),
                "dv": raw["股息率"].map(lambda x: fnum(x, 2)),
            }))
            print(f"[val] 申万 {s[:6]} {len(raw)} 行")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 申万 {s[:6]}: {str(e)[:60]}")
    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(
        columns=["date", "name", "code", "pe", "pb", "dv"])
    out = out.drop_duplicates(["date", "name"], keep="last").sort_values(["name", "date"])
    _write(IND_FP, out)
    print(f"[val] 申万行业累计 {out['name'].nunique()} 个 / {len(out)} 行")
    return out


# ------------------------------------------------------------------ 两融
def _merge_col(base: pd.DataFrame, part: pd.DataFrame, col: str) -> pd.DataFrame:
    """把 part 的某一列按日期并进 base：base 已有的值优先，只补空缺。

    为什么不用 `concat + drop_duplicates(keep="last")`：沪市与深市是**两次独立返回**，
    各带一个列。拼起来再去重会把「深市那行」保留、把沪市值变成空 —— 结果是杠杆率
    被算成只剩沪市的 4.76%（真实值 8.95%）。必须按列合并，不能按行覆盖。
    """
    if part is None or part.empty or col not in part.columns:
        if col not in base.columns:
            base[col] = None
        return base
    p = part[["date", col]].rename(columns={col: col + "_new"})
    base = base.merge(p, on="date", how="left")
    if col in base.columns:
        base[col] = base[col].where(base[col].notna(), base[col + "_new"])
    else:
        base[col] = base[col + "_new"]
    return base.drop(columns=[col + "_new"])


def refresh_margin(sh_dates: list[str]) -> pd.DataFrame:
    """交易所官方两融（T+1）。沪市一次拉区间；深市只能按日，故按缓存增量补。

    单位坑：沪市「融资买入额」是**元**，深市官方是**亿元**，第三方镜像是**元**。
    三者换算到亿元后再相加，否则杠杆率会被低估一半。
    """
    df = _read(MARGIN_FP, ["date", "sh", "sz"])
    today = _today()
    start = (today - dt.timedelta(days=BOND_BACKFILL_DAYS)).strftime("%Y%m%d")
    try:
        sa = ak.stock_margin_sse(start, today.strftime("%Y%m%d"))
        sh = pd.DataFrame({"date": pd.to_datetime(sa["信用交易日期"].astype(str),
                                                  format="%Y%m%d").dt.strftime("%Y-%m-%d"),
                           "sh": sa["融资买入额"].astype(float) / 1e8})
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 沪市两融: {str(e)[:70]}")
        sh = pd.DataFrame(columns=["date", "sh"])

    base = pd.DataFrame({"date": sorted(set(sh_dates) | set(df["date"]))}) if len(df) else \
        pd.DataFrame({"date": sorted(set(sh_dates) | set(sh["date"]))})
    base = _merge_col(base, df, "sh")
    base = _merge_col(base, df, "sz")
    base = _merge_col(base, sh, "sh")
    base["date"] = base["date"].map(ds)

    # 深市历史兜底：第三方镜像更新慢（约滞后 1 个月），只用来填早期空缺
    if base["sz"].isna().any():
        try:
            old = ak.stock_margin_szse_js()
            old = pd.DataFrame({"date": old["日期"].map(ds),
                                "sz": old["融资买入额"].astype(float) / 1e8})
            base = _merge_col(base, old, "sz")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 深市镜像: {str(e)[:60]}")

    # 深市近期：官方逐日补，只抓「最近 25 个交易日里仍缺」的日期（每次 1 个请求）
    todo = [d for d in sorted(base["date"])[-25:]
            if base.loc[base["date"] == d, "sz"].isna().any()]
    added = 0
    for d in todo:
        try:
            z = ak.stock_margin_szse(d.replace("-", ""))
            v = float(z["融资买入额"].iloc[0])
            base.loc[base["date"] == d, "sz"] = v
            added += 1
        except Exception:  # noqa: BLE001
            pass
    base = base.dropna(subset=["date"]).drop_duplicates("date", keep="last").sort_values("date")
    _write(MARGIN_FP, base)
    print(f"[val] 两融 日期={len(base)} 深市补抓={added} "
          f"最新={(base.dropna(subset=['sh', 'sz'])['date'].max())}")
    return base


# ------------------------------------------- 上交所官方 30 天 ATM 隐含波动率
def fourth_wed(y: int, m: int) -> dt.date:
    """当月第四个周三：ETF 期权标准到期日。"""
    d = dt.date(y, m, 1)
    weds = [d.replace(day=x) for x in range(1, calendar.monthrange(y, m)[1] + 1)
            if d.replace(day=x).weekday() == 2]
    return weds[3]


def official_iv_for(date: dt.date, spot: dict):
    """按 30 天恒定到期、ATM 口径合成隐含波动率（QVIX 同口径近似）。

    做法：取当月/次月两档 ATM 认购+认沽的隐含波动率均值，对总方差 σ²T 线性插值到
    30/365 —— 直接插值 σ 会偏离，插值方差才是标准做法。
    """
    df = ak.option_risk_indicator_sse(date.strftime("%Y%m%d"))
    df = df[df["合约交易代码"].astype(str).str.startswith("510050")].copy()
    df = df[df["隐含波动率"] > 0]
    if not len(df):
        return None
    df["cp"] = df["合约交易代码"].str[6]
    df["ym"] = df["合约交易代码"].str[7:11]
    # 合约代码末尾 5 位是行权价（元 ×1000），兼容 A/M 两种分隔符
    df["K"] = df["合约交易代码"].str[-5:].astype(float) / 1000
    S = spot.get(date)
    if S is None:
        return None
    out = []
    for ym, g in df.groupby("ym"):
        try:
            T = (fourth_wed(2000 + int(ym[:2]), int(ym[2:])) - date).days / 365
        except Exception:  # noqa: BLE001
            continue
        if T <= 0:
            continue
        K = min(g["K"].dropna().unique(), key=lambda k: abs(k - S))
        gg = g[abs(g["K"] - K) < 1e-9]
        ivs = [float(gg[gg["cp"] == cp]["隐含波动率"].iloc[0])
               for cp in ("C", "P") if len(gg[gg["cp"] == cp])]
        if ivs:
            out.append((T, sum(ivs) / len(ivs)))
    if not out:
        return None
    out.sort()
    t30 = 30 / 365
    lo = [x for x in out if x[0] <= t30]
    hi = [x for x in out if x[0] >= t30]
    if lo and hi:
        t1, s1 = lo[-1]
        t2, s2 = hi[0]
        if t2 == t1:
            sig = s1
        else:
            w1, w2 = s1 * s1 * t1, s2 * s2 * t2
            sig = math.sqrt(max(w1 + (w2 - w1) * (t30 - t1) / (t2 - t1), 0) / t30)
    else:
        sig = min(out, key=lambda x: abs(x[0] - t30))[1]
    return round(sig * 100, 2)


def fill_iv(dates: list[str], spot: dict) -> dict:
    cache = {}
    if IV_FP.exists():
        try:
            cache = json.loads(IV_FP.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cache = {}
    added = 0
    for d in dates:
        if d in cache:
            continue
        try:
            v = official_iv_for(dt.date.fromisoformat(d), spot)
            if v is not None:
                cache[d] = v
                added += 1
        except Exception as e:  # noqa: BLE001
            print(f"[warn] IV {d}: {str(e)[:50]}")
    if added:
        IV_FP.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    print(f"[val] 官方ATM IV 新增={added} 缓存={len(cache)}")
    return cache


# --------------------------------------------------------------- 情绪指标
_LEG = {
    "vol": "50ETF期权波动率",
    "volume": "两市成交量",
    "strength": "创新高个股占比",
    "basis": "沪深300股指期货升贴水率",
    "safe": "股债回报差",
    "leverage": "融资买入占比",
}
_ZONES = ("极低", "较低", "中立", "较高", "极高")


def _zone(s1) -> str:
    """「近一年极低」->「极低」；用于拼解读句子，避免「近一年近一年极低」。"""
    z = (s1 or "").replace("近一年", "")
    return z if z in _ZONES else "中立"


def _explain(it: dict) -> str:
    """把每项指标解释成一段人话（参考原 App 口吻）：定义 + 当前值 + 区间 + 含义。

    为什么不放在前端拼：区间词（极低/较低/…）和数值都来自后端，句子里的
    「负偏离」「看空」还要看数值正负，放后端算一次、前端纯展示最不容易漂。
    """
    k, z, s1 = it.get("key"), _zone(it.get("s1")), it.get("s1") or "—"
    v = it.get("value")
    if v is None:
        return ""
    sv = f"{float(v):.2f}".rstrip("0").rstrip(".")   # 14017.0 -> 14017，避免解读里带多余 .0
    if k == "vol":
        tail = {"极低": "投资者认为未来市场波动不会很大",
                "较低": "投资者认为未来市场波动不会很大",
                "中立": "市场对未来波动的预期处于常态",
                "较高": "投资者对未来波动预期有所升温",
                "极高": "投资者对未来波动预期明显升温"}[z]
        return ("指数波动率：50ETF期权波动率（原中国波指 iVIX，也称作恐慌指数）"
                f"反映市场参与者对于未来波动程度的预期，处于{s1}区间，说明{tail}。")
    if k == "volume":
        ref = it.get("ref")
        sign = "正" if (ref and v >= ref) else "负"
        tail = {"极低": "成交显著萎缩，投资者十分谨慎",
                "较低": "成交偏清淡，投资者较为谨慎",
                "中立": "成交处于常态水平",
                "较高": "成交较为活跃，投资者情绪偏积极",
                "极高": "成交显著放大，投资者情绪高涨"}[z]
        return ("两市成交量：反映各大机构、游资、广大散户对 A 股看法，"
                "正偏离于均线代表总成交量升高。"
                f"目前总成交量为 {sv} 亿元，与 20 日均线{sign}偏离度{z}，说明{tail}。")
    if k == "strength":
        tail = {"极低": "当前市场极度弱势", "较低": "当前市场偏弱", "中立": "当前市场中性",
                "较高": "当前市场偏强", "极高": "当前市场非常强势"}[z]
        return ("股价强度：创近一年新高的个股数量占比越高，说明 A 股市场越强势，反之亦然。"
                f"目前创新高个股数量占比为 {sv}%，处于{s1}区间，说明{tail}。")
    if k == "basis":
        tail = {"极低": "投资者极度谨慎，明显看空市场",
                "较低": "投资者较为谨慎，较为看空市场",
                "中立": "期货投资者多空看法相对均衡",
                "较高": "投资者较为乐观，较为看多市场",
                "极高": "投资者极度乐观，明显看多市场"}[z]
        return ("升贴水率：股指期货升贴水率，反映了期货市场投资者对于市场的看法，"
                "贴水（负值）代表谨慎和看空，升水（正值）代表高涨和看多。"
                f"目前沪深 300 指数股指期货（10 日均、年化）升贴水率为 {sv}%，"
                f"处于{s1}区间，说明{tail}。")
    if k == "safe":
        if z in ("极低", "较低"):
            tail = "资金偏向避险，投资者较为谨慎"
        elif z == "中立":
            tail = "投资者认为当前可能正处在股债平衡位置"
        else:
            tail = "股票相对占优，投资者风险偏好较高"
        return ("避险天堂：避险天堂指标反映过去一段时间股债回报率之差。"
                f"在过去 20 个交易日中，沪深 300 回报率 − 国债 ETF 回报率 = {sv}%，"
                f"该差值处在{s1}区间，说明{tail}。")
    if k == "leverage":
        lvl, mood = {"极低": ("很低", "趋于冰点"), "较低": ("偏低", "较为谨慎"),
                     "中立": ("中性", "中性"), "较高": ("偏高", "偏热"),
                     "极高": ("很高", "高涨")}[z]
        return ("杠杆水平：融资买入占两市总成交之比，反映了场内投资者借钱炒股的热情和市场杠杆水平。"
                f"目前融资买入总额占比为 {sv}%，处于{s1}区间，"
                f"说明投资者场内杠杆水平{lvl}，情绪{mood}。")
    return ""


def fetch_sentiment(bond: dict) -> dict:
    """六大情绪指标 + 本地合成恐惧贪婪指数。

    这里每个指标都可能单独失败（东财/新浪/交易所轮番抖动），任一失败只让该卡片
    空着，不让整个视图挂掉 —— 与 flow / national_team 同样的降级策略。
    """
    items, fg = [], {}
    today = _today()
    d1 = (today - dt.timedelta(days=400)).strftime("%Y%m%d")
    d0 = today.strftime("%Y%m%d")
    s1 = (today - dt.timedelta(days=400)).strftime("%Y-%m-%d")

    # 行情底座：上证 / 深综 / 沪深300（腾讯日线，400 天足够算 250 日分位）
    # 必须用「含当日未收盘那根」的通道：akshare 的 index_zh_daily_tx 会丢掉
    # 今日 bar，盘中取到的永远是昨收，情绪指标就永远不跟着盘中走。
    sh = sz = hs = None
    try:
        sh = index_kline("sh000001")
        sz = index_kline("sz399106")
        hs = index_kline("sh000300")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 指数行情: {str(e)[:70]}")

    # ① 波动率：QVIX 停更后接上交所官方期权风险指标
    # QVIX 走第三方源，随时可能整段失败；一旦它挂了不能连官方 IV 一起丢，
    # 所以「下载 QVIX」和「合成序列」分成两个 try。
    qall = pd.DataFrame(columns=["date", "close"])
    try:
        qall = ak.index_option_50etf_qvix().dropna(subset=["close"]).copy()
        qall["date"] = qall["date"].map(ds)
        qall = qall.sort_values("date")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] QVIX 下载: {str(e)[:70]}")
    try:
        q = qall[qall["date"] >= s1] if len(qall) else qall
        p5 = (qall[qall["date"] >= f"{today.year - 5}-{today.month:02d}-{today.day:02d}"]
              ["close"].astype(float)) if len(qall) else pd.Series(dtype=float)
        last_q = q["date"].iloc[-1] if len(q) else "2000-01-01"
        etf50 = ak.fund_etf_hist_sina("sh510050").copy()
        etf50["date"] = etf50["date"].map(ds)
        spot = {dt.date.fromisoformat(d): float(c)
                for d, c in zip(etf50["date"], etf50["close"])}
        iv = fill_iv([d for d in etf50["date"] if d > last_q], spot)
        iv_rows = pd.DataFrame([[d, v] for d, v in sorted(iv.items())
                                if d > last_q and v is not None], columns=["date", "close"])
        pieces = [x for x in (q[["date", "close"]] if len(q) else None, iv_rows) if x is not None]
        if not pieces:
            raise RuntimeError("QVIX 与官方 IV 均无数据")
        comb = pd.concat(pieces, ignore_index=True)
        comb = comb.drop_duplicates("date", keep="last").sort_values("date")
        p = comb["close"].astype(float)
        uses_iv = len(iv_rows) > 0
        items.append({
            "key": "vol", "name": "指数波动率",
            "sub": "50ETF期权 30天ATM隐含波动率（QVIX同口径）" if uses_iv else "50ETF期权波动率 QVIX",
            "value": fnum(p.iloc[-1], 2), "unit": "%", "asof": comb["date"].iloc[-1],
            "s1": level(rank(p, p.iloc[-1])),
            "s5": level(rank(p5, p.iloc[-1])) if len(p5) else "—",
            "hist": series(comb, "close"),
            "desc": ("第三方 QVIX 源于 2026-11-18 停更，之后改用上交所官方期权风险指标，"
                     "按 30 天恒定到期 ATM 隐含波动率合成，重叠日偏差约 0.5 个点；"
                     "数值越低说明市场预期波动越小。") if uses_iv else
                    "50ETF 期权隐含波动率，反映市场对未来波动的预期；数值越低说明预期波动越小。",
        })
        fg["vol"] = pd.Series((100 - rollrank(p)).values, index=comb["date"].values)
        print(f"[val] 波动率 QVIX至{last_q} 官方IV至{comb['date'].iloc[-1]}")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 波动率: {str(e)[:70]}")

    # ② 两市成交量（相对 20 日均线偏离）
    amt_df = None
    if sh is not None and sz is not None:
        try:
            m = sh[["date", "amount"]].merge(sz[["date", "amount"]], on="date",
                                             suffixes=("_sh", "_sz")).sort_values("date")
            m["amount"] = (m["amount_sh"] + m["amount_sz"]) / 1e8
            # 两融要的是「完整交易日」的成交额，先留一份未折算的
            amt_raw = m[["date", "amount"]].copy()
            # 盘中最后一根是当日累计成交额：按时段进度折算成预估全天量，
            # 否则上午十点永远被判成极度缩量（1 小时 vs 全天均量）
            frac = session_frac()
            live = m["date"].iloc[-1] == today.strftime("%Y-%m-%d") and frac < 0.995
            if live:
                m.loc[m.index[-1], "amount"] = m["amount"].iloc[-1] / frac
            m["ma20"] = m["amount"].rolling(20).mean()
            m = m.dropna(subset=["ma20"])
            dev = m["amount"] / m["ma20"] - 1
            items.append({"key": "volume", "name": "两市成交量",
                          "sub": "沪市+深市成交额" + ("（盘中为按进度折算的预估全天）" if live else ""),
                          "value": fnum(m["amount"].iloc[-1], 0), "ref": fnum(m["ma20"].iloc[-1], 0),
                          "unit": "亿元", "asof": m["date"].iloc[-1],
                          "s1": level(rank(dev, dev.iloc[-1])), "s5": "—",
                          "hist": series(m, "amount", "ma20"),
                          "desc": "两市成交额相对 20 日均线的偏离：正偏离代表放量，负偏离代表缩量。"
                                  "盘中那一点是按已交易时间线性折算的预估全天量。"})
            fg["volume"] = pd.Series(rollrank(dev).values, index=m["date"].values)
            amt_df = amt_raw
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 成交额: {str(e)[:70]}")

    # ③ 股价强度：创 120 日新高个股占比
    try:
        hl = ak.stock_a_high_low_statistics("all").copy()
        hl["date"] = hl["date"].map(ds)
        try:
            total = len(ak.stock_info_a_code_name())
        except Exception:  # noqa: BLE001
            total = 5400
        hl["strength"] = hl["high120"].astype(float) / total * 100
        p = hl["strength"]
        items.append({"key": "strength", "name": "股价强度",
                      "sub": f"创120日新高个股占比（全A {total} 只）",
                      "value": fnum(p.iloc[-1], 2), "unit": "%", "asof": hl["date"].iloc[-1],
                      "s1": level(rank(p, p.iloc[-1])), "s5": "—",
                      "hist": series(hl, "strength"),
                      "desc": "创 120 日新高的个股数量占全 A 比例，越高说明市场越强。"})
        fg["strength"] = pd.Series(rollrank(p, win=250, minp=60).values, index=hl["date"].values)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 创新高: {str(e)[:70]}")

    # ④ 升贴水率：IF 主力连续 / 沪深300
    if hs is not None:
        try:
            f = ak.futures_zh_daily_sina("IF0")[["date", "close"]].copy()
            f["date"] = f["date"].map(ds)
            m = hs[["date", "close"]].merge(f, on="date", suffixes=("_spot", "_fut")).sort_values("date")
            m["basis"] = (m["close_fut"] / m["close_spot"] - 1) * 1200  # 1 个月年化
            m["basis10"] = m["basis"].rolling(10).mean()
            m = m.dropna(subset=["basis10"])
            items.append({"key": "basis", "name": "升贴水率", "sub": "IF主力连续 / 沪深300（10日均、年化）",
                          "value": fnum(m["basis10"].iloc[-1], 2), "unit": "%", "asof": m["date"].iloc[-1],
                          "s1": level(rank(m["basis10"], m["basis10"].iloc[-1])), "s5": "—",
                          "hist": series(m, "basis10"),
                          "desc": "股指期货相对现货的升贴水（正值升水、负值贴水），代表期货投资者态度。"})
            fg["basis"] = pd.Series(rollrank(m["basis10"]).values, index=m["date"].values)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 升贴水: {str(e)[:70]}")

    # ⑤ 避险天堂：沪深300 与国债 ETF 的 20 日回报差
    if hs is not None:
        try:
            etf = ak.fund_etf_hist_sina("sh511010")[["date", "close"]].copy()
            etf["date"] = etf["date"].map(ds)
            m = hs[["date", "close"]].merge(etf, on="date", suffixes=("_hs", "_bond")).sort_values("date")
            m["spread"] = (m["close_hs"].pct_change(20) - m["close_bond"].pct_change(20)) * 100
            m = m.dropna(subset=["spread"])
            items.append({"key": "safe", "name": "避险天堂", "sub": "沪深300 - 国债ETF 20日回报差",
                          "value": fnum(m["spread"].iloc[-1], 2), "unit": "%", "asof": m["date"].iloc[-1],
                          "s1": level(rank(m["spread"], m["spread"].iloc[-1])), "s5": "—",
                          "hist": series(m, "spread"),
                          "desc": "过去 20 个交易日股票与国债的回报差；为正代表股票占优，为负代表资金偏向避险。"})
            fg["safe"] = pd.Series(rollrank(m["spread"]).values, index=m["date"].values)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 股债差: {str(e)[:70]}")

    # ⑥ 杠杆水平（按原 App 口径不计入合成指数）
    if amt_df is not None:
        try:
            mg = refresh_margin(list(amt_df["date"]))
            m = mg.merge(amt_df, on="date", how="inner").sort_values("date")
            # 沪深两边都必须有值才计算：只拿一边会把杠杆率砍掉一半（4.76% vs 8.95%）
            m = m.dropna(subset=["sh", "sz"])
            m = m[m["amount"] > 0]
            m["ratio"] = (m["sh"] + m["sz"]) / m["amount"] * 100
            m = m.dropna(subset=["ratio"])
            items.append({"key": "leverage", "name": "杠杆水平", "sub": "两市融资买入额 / 两市成交额",
                          "value": fnum(m["ratio"].iloc[-1], 2), "unit": "%", "asof": m["date"].iloc[-1],
                          "s1": level(rank(m["ratio"], m["ratio"].iloc[-1])), "s5": "—",
                          "hist": series(m, "ratio"),
                          "desc": "融资买入占两市成交之比，反映场内杠杆热度。已改用交易所官方两融（T+1），"
                                  "按原 App 口径不计入恐惧贪婪指数。"})
            print(f"[val] 杠杆 最新{items[-1]['asof']} {items[-1]['value']}%")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 两融: {str(e)[:80]}")

    # 统一的图例短名 + 自然语言解读（前端卡片直接用，不再自己拼句子）
    for it in items:
        it["leg"] = _LEG.get(it.get("key"), it.get("name"))
        it["desc"] = _explain(it)

    # 合成恐惧贪婪指数：以指数交易日为骨架，各指标分位向前填充
    # 对照曲线用上证指数（原 App 同款；参考图里是「上证指数 3627.56」）
    sent = {"items": items, "asof": today.strftime("%Y-%m-%d"), "fg": [], "fg_latest": None,
            "idx_name": "上证指数",
            "note": "本地合成口径：5 项指标的近一年分位等权平均，不含杠杆水平；非原 App 的专有算法，"
                    "数值不可直接对比。"}
    if fg and hs is not None and len(fg) >= 3:
        try:
            base = hs[["date"]].drop_duplicates("date").sort_values("date")
            df = base.set_index("date")
            for k, s in fg.items():
                s = s[~pd.Index(s.index).duplicated(keep="last")]
                df[k] = s.reindex(df.index).ffill()
            df["fg"] = df[list(fg.keys())].mean(axis=1, skipna=True)
            idx_src = sh if (sh is not None and len(sh)) else hs
            df["idx"] = idx_src.set_index(idx_src["date"])["close"].reindex(df.index)
            d = df.dropna(subset=["fg"])
            sent["fg"] = [[i, fnum(r["fg"], 1), fnum(r["idx"], 1)] for i, r in d.iterrows()]
            if len(d):
                sent["fg_latest"] = fnum(d["fg"].iloc[-1], 1)
                sent["fg_asof"] = d.index[-1]
            print(f"[val] 情绪 指标={len(items)} 合成点={len(d)} 最新={sent['fg_latest']}")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 合成指数: {str(e)[:80]}")
    return sent


# ------------------------------------------------------------------- build
def _weekly(rows: list[dict]) -> list[dict]:
    """日度 -> 周度（每周最后一个交易日）。

    为什么抽稀：10 年日度 × 5 个指数约 1.2 万点，JSON 会涨到 1MB 以上，
    而 390px 宽的图上 2500 个点早就是亚像素了；周度（约 520 点/指数）
    既保住形态又让首屏加载不受影响。

    输出用二元数组 `[date, pe]` 而不是对象：这个文件每档都会重写并提交，
    14 档/天 × 一年，字段名的 20 字节会变成几十 MB 的仓库负担。
    前端只画 PE，`fed` 不输出（分位在后端算）。

    `pe` 必须逐个过 fnum：pandas 算出来的 NaN 会被 json.dumps 原样写成
    `NaN`（Python 允许、JSON 不允许），前端 `r.json()` 会直接抛
    "Unexpected token 'N'"，整页变成「暂无估值数据」—— 这个坑踩过一次。
    """
    if not rows:
        return []
    df = pd.DataFrame(rows)
    df["dt"] = pd.to_datetime(df["d"])
    out = df.groupby(df["dt"].dt.to_period("W")).tail(1).sort_values("dt")
    # 只留近 10 年：页面只画 10 年，多存 2005 年起的点纯属浪费提交体积
    if len(out):
        cut = str(int(out["d"].iloc[-1][:4]) - 10) + out["d"].iloc[-1][4:]
        out = out[out["d"] >= cut]
    return [[r["d"], fnum(r["pe"], 2)] for _, r in out.iterrows()]


def _json_safe(o):
    """把 NaN / ±Inf / numpy 标量洗成 JSON 合法值（None 或原生 float）。

    兜底而非主力：源头已尽量用 fnum 过滤，但 rank/sum 之类的 pandas 运算随时会
    吐出 NaN 或 np.float64。写盘前统一过一遍，比事后在前端调试便宜得多。
    """
    if isinstance(o, dict):
        return {k: _json_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_safe(v) for v in o]
    if isinstance(o, bool) or o is None or isinstance(o, str):
        return o
    if isinstance(o, (int, float)):
        v = float(o)
        return None if (math.isnan(v) or math.isinf(v)) else v
    try:  # numpy 标量 / Timestamp 等
        v = float(o)
        return None if (math.isnan(v) or math.isinf(v)) else v
    except Exception:  # noqa: BLE001
        return str(o)


def build(full: bool = True) -> dict:
    """full=True 刷新估值（行业/宽基/国债），False 只刷情绪；两者都会写 valuation.json。"""
    # Actions Cache 是「最近一次命中」语义，首次部署或缓存被清时会没有 parquet：
    # 此时若只跑 sent 档，估值表会整块空着，所以自动升级成 full 把缓存建起来。
    if not full and (not PE_FP.exists() or not IND_FP.exists()):
        print("[val] 估值缓存缺失，本次自动升级为 full")
        full = True
    bond_df = refresh_bond(full=full)
    bond = bond_map(bond_df)

    if full:
        pe_df = refresh_index_pe(bond)
        ind_df = refresh_industry()
    else:
        pe_df = _read(PE_FP, ["date", "label", "pe"])
        ind_df = _read(IND_FP, ["date", "name", "code", "pe", "pb", "dv"])

    today = _today()
    # 注意返回顺序是 (日期, 收益率)，别把日期当利率用
    b10_date, b10 = bond_on_or_before(bond, today.strftime("%Y-%m-%d"))

    # --- 宽基：PE 一律用日频序列的最新值，**不用中证官方值覆盖**
    # 为什么：官方「市盈率1」是整体法静态 PE，乐咕是滚动 TTM，两者差 8% 左右。
    # 若用官方值算当前 FED、却用乐咕历史算分位，当前值就不在同一个分布里 ——
    # 分位会整体偏移；而且 full / sentiment 两档会来回跳（13.8 <-> 12.68）。
    # 官方数据只用来补股息率（乐咕没有这个字段）。
    official = refresh_wide(bond) if full else {}
    if not official and OUT_FP.exists():
        try:  # 非 full 档沿用上一版 JSON 里的股息率，避免隔一档就缺字段
            prev = json.loads(OUT_FP.read_text(encoding="utf-8"))
            official = {w["label"]: {"dv": w.get("dv")} for w in prev.get("wide", [])}
        except Exception:  # noqa: BLE001
            official = {}
    hist_all, wide = {}, []
    for label in WIDE:
        g = pe_df[pe_df["label"] == label] if not pe_df.empty else pd.DataFrame()
        if g.empty:
            continue
        rows = []
        for _, r in g.sort_values("date").iterrows():
            bv = bond_at(bond, r["date"])
            ok_bv = bv is not None and not pd.isna(bv)
            rows.append({"d": r["date"], "pe": fnum(r["pe"], 2),
                         "fed": fnum(1 / r["pe"] * 100 - bv, 4) if r["pe"] and ok_bv else None})
        hist_all[label] = _weekly(rows)
        off = official.get(label, {})
        last = rows[-1]
        pe = last["pe"]
        date = last["d"]
        fed = fnum(1 / pe * 100 - b10, 4) if pe and b10 is not None else None
        vals = [x["fed"] for x in rows
                if x["fed"] is not None and x["d"] >= f"{today.year - 10}-01-01"]
        wide.append({"label": label, "code": WIDE[label][0], "date": date, "pe": pe,
                     "dv": off.get("dv"), "fed": fed, "fed_pct": rank(vals, fed),
                     "fed_avg": round(sum(vals) / len(vals), 4) if vals else None,
                     "fed_n": len(vals)})

    # --- 申万一级行业：当前值 + 近 3 年周度历史算 FED 分位
    industries = []
    if not ind_df.empty:
        for name, g in ind_df.groupby("name"):
            g = g.sort_values("date")
            last = g.iloc[-1]
            pe = fnum(last["pe"], 2)
            bv = bond_at(bond, last["date"])
            ok_bv = bv is not None and not pd.isna(bv)
            fed = fnum(1 / pe * 100 - bv, 4) if pe and ok_bv else None
            wk = g.groupby(pd.to_datetime(g["date"]).dt.to_period("W")).tail(1)
            vals = []
            for _, r in wk.iterrows():
                if r["pe"]:
                    b = bond_at(bond, r["date"])
                    if b:
                        vals.append(1 / r["pe"] * 100 - b)
            industries.append({
                "name": name, "code": str(last["code"]), "date": last["date"],
                "pe": pe, "pb": fnum(last["pb"], 2), "dv": fnum(last["dv"], 2),
                "fed": fed, "fed_pct": rank(vals, fed), "fed_n": len(vals),
                "fed_avg": round(sum(vals) / len(vals), 4) if vals else None,
                "n": len(wk),
            })
        industries.sort(key=lambda x: (x["fed_pct"] if x["fed_pct"] is not None else 999))

    # --- 行业 PE 走势（供前端画每行的迷你曲线）
    # 共享一条日期轴 + 每行业一条数值轴：31 行业 × 156 周如果各自带日期要 31 份
    # 重复的 date 字符串，而这个文件每天要重写二十几遍，故把轴提到外面。
    ind_hist = {"d": [], "s": {}}
    if not ind_df.empty:
        try:
            w = ind_df.copy()
            w["dt"] = pd.to_datetime(w["date"])
            w = w.groupby(["name", w["dt"].dt.to_period("W")]).tail(1)
            pv = w.pivot_table(index="date", columns="name", values="pe",
                               aggfunc="last").sort_index().ffill()
            dates = [str(x) for x in pv.index]
            series = {}
            for name in pv.columns:
                col = pv[name]
                if col.notna().sum() < 8:
                    continue
                series[str(name)] = [fnum(v, 2) for v in col.tolist()]
            ind_hist = {"d": dates, "s": series}
            print(f"[val] 行业走势轴 {len(dates)} 周 × {len(series)} 个行业")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 行业走势: {str(e)[:70]}")

    sent = fetch_sentiment(bond)

    out = {
        "updated": clock.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "full" if full else "sentiment",
        "intraday": clock.is_intraday(),
        "bond10_latest": b10,
        "bond10_date": b10_date,
        "wide": wide,
        "hist": hist_all,
        "industries": industries,
        "ind_hist": ind_hist,
        "sentiment": sent,
        "note": {
            "freq": "情绪指标盘中每档刷新；行业/宽基/国债估值在收盘与 17:10 盘后档刷新",
            "fg": "恐惧贪婪指数为本地合成口径，非原 App 数值",
            "iv": "波动率 2026-11-19 起改用上交所官方期权风险指标合成 30 天 ATM IV",
            "margin": "两融为交易所官方数据（T+1），沪市按元、深市按亿元换算后相加",
            "industry": f"申万一级行业 FED 分位为近 {IND_FULL_YEARS} 年周度口径，与原 App 的 10 年日度不同",
        },
    }
    OUT_FP.parent.mkdir(parents=True, exist_ok=True)
    # allow_nan=False：宁可写盘失败也不产出浏览器无法解析的 JSON
    OUT_FP.write_text(json.dumps(_json_safe(out), ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")), encoding="utf-8")
    size = OUT_FP.stat().st_size
    print(f"[val] 写出 {OUT_FP.name} {size / 1024:.1f} KB｜"
          f"宽基{len(wide)} 行业{len(industries)} 情绪{len(sent['items'])} "
          f"合成点{len(sent['fg'])} 10Y={b10}")
    return out


if __name__ == "__main__":
    import sys
    build(full="--sentiment-only" not in sys.argv)
