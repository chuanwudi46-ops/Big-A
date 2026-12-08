#!/usr/bin/env python3
"""国家队动向 · 数据管道

两层数据，按「快 / 慢」分工：

1. **ETF 份额日频代理（快）**：11 只核心宽基 ETF 的 f38 份额快照，每日落盘做差。
   大跌日份额突增 ≈ 汇金申购托底；上涨日份额快减 ≈ 大资金撤退。
2. **国家队季度底牌（慢）**：东财 datacenter-web 的 `RPT_HOLDERS_BASIC_INFO`，
   按 `HOLDER_TYPE == '国家队'` 筛（东财已替我们分类，含中央汇金投资 / 汇金资管 /
   中国证金），取最近两个报告期对比市值与持股家数。

口径红线（踩过的坑，勿改）：
- **f38 才是 ETF 最新份额；f84 是「小单净流入-净额」** —— 接错会得到正负乱跳的假信号。
- 北向资金日度净流入自 2024-08-19 起**停止披露**（改季度），本项目不接。
- 份额变化只是**代理信号**，不等于国家队实锤；季报才是底牌。两层共振才算有效。
- 单日份额变化 >30% 视为**份额拆分 / 合并**，标记后不参与异动判定。
- 所有时间戳走 clock.now()（naive 北京时间），绝不用 datetime.now()。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys
import urllib.parse
from typing import Any

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import clock  # noqa: E402
import sources  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "web" / "data"
# 份额/持仓 parquet 是可重建的原料，必须放进 cache/：
# 1) .gitignore 已忽略 web/data/cache/，CI 的 git add -A web/data 不会把它提交进 git；
# 2) daily.yml 的 actions/cache 以 web/data/cache 为 path，跨运行持久化 —— ETF 份额
#    历史只有逐日累积才能做差，放 DATA 根目录每次 CI 都是全新环境，净申购永远为空。
CACHE = DATA / "cache"
CACHE.mkdir(parents=True, exist_ok=True)
HIST_FP = CACHE / "team_etf_hist.parquet"
HOLD_FP = CACHE / "team_holders.parquet"

# 核心宽基 ETF：国家队（汇金系）历年增持清单的高频标的。
# secid 格式：1=上交所，0=深交所。name 仅作兜底，实际展示用接口返回的 f14。
ETF_UNIVERSE: tuple[tuple[str, str, str, str], ...] = (
    ("1.510300", "510300", "沪深300ETF华泰柏瑞", "沪深300"),
    ("1.510310", "510310", "沪深300ETF易方达", "沪深300"),
    ("1.510330", "510330", "沪深300ETF华夏", "沪深300"),
    ("0.159919", "159919", "沪深300ETF嘉实", "沪深300"),
    ("1.510050", "510050", "上证50ETF华夏", "上证50"),
    ("1.510500", "510500", "中证500ETF南方", "中证500"),
    ("0.159922", "159922", "中证500ETF嘉实", "中证500"),
    ("1.512100", "512100", "中证1000ETF南方", "中证1000"),
    ("0.159845", "159845", "中证1000ETF华夏", "中证1000"),
    ("0.159915", "159915", "创业板ETF易方达", "创业板"),
    ("1.588000", "588000", "科创50ETF华夏", "科创50"),
)

# 份额异动阈值：|日变化| ≥ 10 亿份 或 |Z| ≥ 2 才告警。
ALERT_MIN_YI = 10.0
ALERT_Z = 2.0
SPLIT_RATIO = 0.30          # 单日变化 >30% 视为拆分 / 合并
MIN_HIST_FOR_Z = 5          # 少于 5 个历史点不算 Z 值

ETF_FIELDS = "f12,f14,f2,f3,f6,f38"

# 媒体/中信建投跟踪国家队的「9 只核心宽基」口径：汇金历年明确重仓、
# 规模流动性足以承接大额申赎。净申购汇总只用这 9 只，与公开报道可比。
# 另 2 只（159922 中证500嘉实 / 159845 中证1000华夏）份额小，留在异动榜但不计入汇总。
CORE9 = ("510300", "510310", "510330", "159919", "510050",
         "510500", "512100", "159915", "588000")


# --------------------------------------------------------------------- utils
def _dump(fp: pathlib.Path, obj: Any) -> None:
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _read_parquet(fp: pathlib.Path) -> pd.DataFrame:
    if not fp.exists():
        return pd.DataFrame()
    try:
        return pd.read_parquet(fp)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] read {fp.name}: {e}")
        return pd.DataFrame()


def _write_parquet(fp: pathlib.Path, df: pd.DataFrame) -> None:
    if df is None or df.empty:
        return
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(fp, index=False)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] write {fp.name}: {e}")


# --------------------------------------------------------- ETF 份额（日频）
def fetch_etf_share() -> pd.DataFrame:
    """从 push2delay 批量拉 ETF 最新份额快照。

    一次 ulist.np 请求拿全部 11 只（clist 那份是行业板块，不是 ETF）。
    单通道失败直接降级为空表 —— 调用方会保留上一版历史，不阻断主流程。
    """
    secids = ",".join(x[0] for x in ETF_UNIVERSE)
    url = ("https://push2delay.eastmoney.com/api/qt/ulist.np/get"
           f"?secids={secids}&fields={ETF_FIELDS}&fltt=2&invt=2&np=1")
    r = sources._get(url, timeout=20)
    r.raise_for_status()
    rows = (r.json().get("data") or {}).get("diff") or []
    if not rows:
        return pd.DataFrame()
    fallback = {x[1]: (x[2], x[3]) for x in ETF_UNIVERSE}
    out = []
    for x in rows:
        code = str(x.get("f12") or "")
        if not code:
            continue
        nm, grp = fallback.get(code, (str(x.get("f14") or code), ""))
        out.append({
            "date": clock.today().isoformat(),
            "code": code,
            "name": str(x.get("f14") or nm),
            "group": grp,
            "share": pd.to_numeric(x.get("f38"), errors="coerce"),
            "price": pd.to_numeric(x.get("f2"), errors="coerce"),
            "pct": pd.to_numeric(x.get("f3"), errors="coerce"),
            "amount": pd.to_numeric(x.get("f6"), errors="coerce"),
        })
    df = pd.DataFrame(out)
    return df.dropna(subset=["share"])


def refresh_etf_hist() -> pd.DataFrame:
    """增量更新份额历史：同一天重跑覆盖（盘中份额会变），按 date+code 去重。"""
    snap = fetch_etf_share()
    if snap.empty:
        print("[team] ETF 份额快照为空，保留上一版历史")
        return _read_parquet(HIST_FP)
    old = _read_parquet(HIST_FP)
    if old.empty:
        hist = snap
    else:
        hist = pd.concat([old[old["date"] != snap["date"].iloc[0]], snap],
                         ignore_index=True)
    hist = hist.drop_duplicates(["date", "code"], keep="last").sort_values(["code", "date"])
    _write_parquet(HIST_FP, hist)
    print(f"[team] ETF 份额历史 {len(hist)} 行 / {hist['date'].nunique()} 天")
    return hist


def _changes(series: pd.Series, lag: int) -> float | None:
    """份额变化（份）；历史不足返回 None。"""
    if len(series) <= lag:
        return None
    a, b = series.iloc[-1], series.iloc[-1 - lag]
    if pd.isna(a) or pd.isna(b):
        return None
    return float(a - b)


def build_etf_view(hist: pd.DataFrame) -> dict[str, Any]:
    """把份额历史折成前端要的榜：份额、日/5日/20日变化、估算金额、Z 值、异动标记。"""
    empty = {"items": [], "groups": [], "alerts": [], "days": 0,
             "note": "份额历史正在逐日累积（今日为第 1 天），明天起可看日变化，约一个月后可看 20 日趋势。"}
    if hist.empty:
        return empty

    days = int(hist["date"].nunique())
    latest_date = str(hist["date"].max())
    items: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []

    for code, g in hist.groupby("code", sort=False):
        g = g.sort_values("date")
        last = g.iloc[-1]
        share = float(last["share"])
        price = float(last["price"]) if pd.notna(last["price"]) else None
        prev_share = float(g["share"].iloc[-2]) if len(g) >= 2 and pd.notna(g["share"].iloc[-2]) else None

        d1 = _changes(g["share"], 1)
        d5 = _changes(g["share"], 5)
        d20 = _changes(g["share"], 20)

        # 份额拆分 / 合并：单日变化超过 30% 不视为资金信号
        split = bool(prev_share and prev_share > 0 and d1 is not None
                     and abs(d1 / prev_share) > SPLIT_RATIO)

        # Z 值：最近 20 个「日变化」序列的均值 / 标准差
        z = None
        diffs = g["share"].diff().dropna()
        if len(diffs) >= MIN_HIST_FOR_Z and d1 is not None:
            base = diffs.iloc[-20:]
            sd = float(base.std(ddof=0))
            if sd > 0:
                z = (d1 - float(base.mean())) / sd

        yi = lambda v: None if v is None else round(v / 1e8, 3)  # noqa: E731
        est_yi = None
        if d1 is not None and price:
            est_yi = round(d1 * price / 1e8, 2)

        flag = ""
        if not split and d1 is not None:
            if est_yi is not None and abs(est_yi) >= ALERT_MIN_YI:
                flag = "大额申购" if d1 > 0 else "大额赎回"
            elif z is not None and abs(z) >= ALERT_Z:
                flag = "异常申购" if d1 > 0 else "异常赎回"

        item = {
            "code": code,
            "name": str(last["name"]),
            "group": str(last.get("group") or ""),
            "share_yi": round(share / 1e8, 2),
            "price": price,
            "pct": float(last["pct"]) if pd.notna(last.get("pct")) else None,
            "amount_yi": round(float(last["amount"]) / 1e8, 2) if pd.notna(last.get("amount")) else None,
            "d1_yi": yi(d1), "d5_yi": yi(d5), "d20_yi": yi(d20),
            "est_yi": est_yi,
            "z": None if z is None else round(z, 2),
            "split": split,
            "flag": flag,
        }
        items.append(item)
        if flag:
            alerts.append({"code": code, "name": item["name"], "flag": flag,
                           "est_yi": est_yi, "z": item["z"]})

    # 按 |估算金额| 排序；首日还没有变化值时退化为按份额规模排，避免顺序看着随机
    items.sort(key=lambda x: (-(abs(x["est_yi"] or 0)) if x["est_yi"] is not None
                              else 0, -x["share_yi"]))
    alerts.sort(key=lambda x: -abs(x["est_yi"] or 0))

    # 按指数分组汇总日变化（沪深300 四只合计最能代表汇金动作）
    groups: list[dict[str, Any]] = []
    for grp, g in pd.DataFrame(items).groupby("group", sort=False) if items else []:
        vals = [x["est_yi"] for x in g.to_dict("records") if x["est_yi"] is not None]
        groups.append({"group": str(grp), "n": len(g),
                       "est_yi": round(sum(vals), 2) if vals else None})
    groups.sort(key=lambda x: -abs(x["est_yi"] or 0))

    return {"items": items, "groups": groups, "alerts": alerts, "days": days,
            "date": latest_date,
            "note": ("份额是本系统逐日记录的快照差值，不是数据源现成序列；"
                     "它是资金流的代理指标，不等于国家队实锤。单日变化 >30% 视为份额拆分，不参与异动判定。")}


# ------------------------------------------------------- 核心9 ETF 净申购（日频）
def build_netflow_view(hist: pd.DataFrame) -> dict[str, Any]:
    """逐日算 9 只核心宽基 ETF 的净申购估算，配上证指数收盘做对照。

    单日净申购 ≈ Σ(Δ份额 × 当日价格) / 1e8（亿元）。只统计 CORE9，与财联社/中信建投
    跟踪口径一致。份额历史是本系统逐日落盘的快照差，首日无差值 → series 为空，
    前端显示「等待累积」。指数取数失败不抛异常，只让 index 字段为空。
    """
    empty = {"series": [], "days": 0, "total_yi": None, "last_yi": None,
             "note": "净申购 = 9 只核心宽基 ETF 的份额日增 × 当日净值之和，"
                     "逐日累积（今日第 1 天无差值），明天起可看日变化。它是资金流代理，不等于国家队实锤。"}
    if hist is None or hist.empty:
        return empty
    h = hist[hist["code"].isin(CORE9)].copy()
    if h.empty:
        return empty
    h["date"] = h["date"].astype(str)
    h = h.sort_values(["code", "date"])

    # 逐只算日增（份），按日期汇总成 Σ(Δ份额 × 价格)
    parts: dict[str, float] = {}
    for code, g in h.groupby("code", sort=False):
        g = g.sort_values("date")
        prev = g["share"].shift(1)
        delta = (g["share"] - prev).where(prev.notna() & (prev > 0))
        split = (delta.abs() / prev) > SPLIT_RATIO
        delta = delta.mask(split)          # 拆分日剔除，不当资金信号
        price = g["price"]
        valid = delta.notna() & price.notna() & (price > 0)
        for d, x in zip(g["date"][valid], (delta * price)[valid] / 1e8):
            parts[d] = parts.get(d, 0.0) + float(x)

    if not parts:
        return empty

    # 上证指数日线按日期对齐（取数失败只留空，不阻断）
    idx_close: dict[str, float] = {}
    try:
        idx = sources.index_daily("sh000001")
        if idx is not None and not idx.empty:
            col = "date" if "date" in idx.columns else idx.columns[0]
            tmp = idx[[col, "close"]].copy()
            tmp[col] = tmp[col].astype(str).str.slice(0, 10)
            idx_close = {str(r[col]): float(r["close"])
                         for _, r in tmp.iterrows() if pd.notna(r["close"])}
    except Exception as e:  # noqa: BLE001
        print(f"[warn] netflow index: {str(e)[:90]}")

    series = []
    for d in sorted(parts):
        yi = round(parts[d], 2)
        series.append({"date": d, "yi": yi,
                       "index": idx_close.get(d)})
    vals = [x["yi"] for x in series]
    return {
        "series": series,
        "days": len(series),
        "total_yi": round(sum(vals), 2),
        "last_yi": vals[-1] if vals else None,
        "note": ("净申购 ≈ 9 只核心宽基 ETF 的份额日增 × 当日净值之和（亿元），"
                 "是本系统逐日落盘算出的资金流代理，<b>不等于国家队实锤</b>；"
                 "保险/理财/私募/做市同样申赎。只有叠加「下跌日逆势大额申购 + 汇金重仓标的」"
                 "才接近托底信号。拆分日已剔除。"),
    }


# ------------------------------------------------------- 国家队持仓（季度）
def _quarter_ends(n: int = 6) -> list[str]:
    """最近 n 个季度末（YYYY-MM-DD），按新到旧。"""
    today = clock.today()
    ends: list[str] = []
    for year in (today.year, today.year - 1, today.year - 2):
        for month, day in ((12, 31), (9, 30), (6, 30), (3, 31)):
            ends.append(f"{year}-{month:02d}-{day:02d}")
    return sorted(set(ends), reverse=True)[:n]


def fetch_holders(report_date: str) -> pd.DataFrame:
    """拉某一报告期的股东聚合表，本地筛出 HOLDER_TYPE == '国家队'。

    服务端不支持 like / 中文等值 filter（实测报 9501），所以按市值排序拉全量再本地筛。
    pageSize 实测上限 500，约 74 页；但国家队按市值排在头部，只拉前 2 页（1000 条）
    已覆盖汇金投资 / 汇金资管 / 证金，避免无谓翻页。
    """
    out = []
    for pn in (1, 2):
        url = (sources.DATACENTER
               + "?reportName=RPT_HOLDERS_BASIC_INFO&columns=ALL&source=WEB&client=WEB"
               + f"&pageNumber={pn}&pageSize=500&sortColumns=HOLDER_MARKET_CAP&sortTypes=-1"
               + f"&filter=" + urllib.parse.quote(f"(END_DATE='{report_date}')", safe="()='"))
        r = sources._get(url, timeout=25)
        r.raise_for_status()
        d = r.json()
        if not d.get("success"):
            break
        rows = ((d.get("result") or {}).get("data")) or []
        out.extend(rows)
        if len(rows) < 500:
            break
    if not out:
        return pd.DataFrame()
    df = pd.DataFrame(out)
    if "HOLDER_TYPE" not in df.columns:
        return pd.DataFrame()
    nt = df[df["HOLDER_TYPE"].astype(str).str.strip() == "国家队"].copy()
    if nt.empty:
        return pd.DataFrame()
    nt["report_date"] = report_date
    return nt


def refresh_holders() -> pd.DataFrame:
    """探测最近**两期**有国家队数据的报告期，落盘累积（供跨期对比）。

    只拉最新一期的话 build_holders_view 没有基期、`chg_*` 全是 null，
    首次部署就要等下个季度才能看到变化 —— 所以这里一次把上一期也抓回来。
    """
    old = _read_parquet(HOLD_FP)
    found: list[pd.DataFrame] = []
    for rd in _quarter_ends():
        try:
            df = fetch_holders(rd)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] holders {rd}: {str(e)[:90]}")
            continue
        if df.empty:
            continue
        print(f"[team] 国家队持仓 {rd}: {len(df)} 家")
        found.append(df)
        if len(found) >= 2:          # 最新 + 上一期，足够做对比
            break
    if not found:
        print("[team] 未找到含国家队的报告期，保留上一版持仓")
        return old
    new = pd.concat(found, ignore_index=True)
    hist = pd.concat([old, new], ignore_index=True) if not old.empty else new
    hist = hist.drop_duplicates(["report_date", "HOLDER_CODE"], keep="last")
    _write_parquet(HOLD_FP, hist)
    return hist


def _stocks(s: Any, limit: int = 8) -> list[str]:
    """解析 SEAB_JOIN：'601988|中国银行,...' → ['中国银行 601988', ...]。"""
    if not isinstance(s, str) or not s:
        return []
    out = []
    for seg in s.split(",")[:limit]:
        parts = seg.split("|")
        if len(parts) >= 2 and parts[0].isdigit():
            out.append(f"{parts[1]} {parts[0]}")
    return out


def build_holders_view(hist: pd.DataFrame) -> dict[str, Any]:
    if hist.empty:
        return {"report_date": "", "prev_date": "", "items": [],
                "note": "季度持仓数据暂不可用（东财数据中心不可达）。"}
    dates = sorted(hist["report_date"].unique().tolist(), reverse=True)
    cur, prev = dates[0], (dates[1] if len(dates) > 1 else "")
    a = hist[hist["report_date"] == cur]
    b = hist[hist["report_date"] == prev] if prev else pd.DataFrame()

    bmap = {str(r["HOLDER_CODE"]): r for _, r in b.iterrows()}
    items = []
    for _, r in a.iterrows():
        code = str(r.get("HOLDER_CODE") or "")
        p = bmap.get(code)
        cap = pd.to_numeric(r.get("HOLDER_MARKET_CAP"), errors="coerce")
        pcap = pd.to_numeric(p.get("HOLDER_MARKET_CAP"), errors="coerce") if p is not None else None
        num = pd.to_numeric(r.get("HOLDER_NUM"), errors="coerce")
        pnum = pd.to_numeric(p.get("HOLDER_NUM"), errors="coerce") if p is not None else None
        items.append({
            "name": str(r.get("HOLDER_NAME") or ""),
            "code": code,
            "cap_yi": None if pd.isna(cap) else round(float(cap) / 1e8, 1),
            "prev_cap_yi": None if pcap is None or pd.isna(pcap) else round(float(pcap) / 1e8, 1),
            "chg_yi": None if (pcap is None or pd.isna(pcap) or pd.isna(cap))
                      else round((float(cap) - float(pcap)) / 1e8, 1),
            "num": None if pd.isna(num) else int(num),
            "prev_num": None if pnum is None or pd.isna(pnum) else int(pnum),
            "stocks": _stocks(r.get("SEAB_JOIN")),
        })
    items.sort(key=lambda x: -(x["cap_yi"] or 0))
    return {
        "report_date": cur,
        "prev_date": prev,
        "items": items,
        "note": ("季度持仓来自上市公司十大流通股东披露，滞后 1–2 个月；"
                 "「国家队」分类沿用东财 HOLDER_TYPE 字段。"
                 "十大股东与十大流通股东不可相加，多个报告期也不可相加。"),
    }


# ------------------------------------------------------------------  assemble
def build(refresh: bool = True) -> dict[str, Any]:
    """生成 web/data/team.json。任何一路失败只让那一块为空，不抛异常。"""
    now = clock.now()
    if refresh:
        hist = refresh_etf_hist()
    else:
        hist = _read_parquet(HIST_FP)
    holders = _read_parquet(HOLD_FP)

    try:
        etf = build_etf_view(hist)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] etf view: {e}")
        etf = {"items": [], "groups": [], "alerts": [], "days": 0}
    try:
        hold = build_holders_view(holders)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] holders view: {e}")
        hold = {"report_date": "", "prev_date": "", "items": []}
    try:
        netflow = build_netflow_view(hist)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] netflow view: {e}")
        netflow = {"series": [], "days": 0, "total_yi": None, "last_yi": None}

    return {
        "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
        "etf": etf,
        "netflow": netflow,
        "holders": hold,
        "demo": False,
    }


def main() -> int:
    """独立调试入口：python pipeline/national_team.py [--holders-only]"""
    import argparse
    ap = argparse.ArgumentParser(description="国家队数据管道")
    ap.add_argument("--holders-only", action="store_true", help="只刷新季度持仓")
    ap.add_argument("--etf-only", action="store_true", help="只刷新 ETF 份额")
    args = ap.parse_args()

    if not args.holders_only:
        refresh_etf_hist()
    if not args.etf_only:
        refresh_holders()
    rep = build(refresh=False)
    _dump(DATA / "team.json", rep)
    print(f"[team] team.json 写出：ETF {len(rep['etf']['items'])} 只 / "
          f"持仓 {len(rep['holders']['items'])} 家 / {rep['updated']} 北京时间")
    return 0


if __name__ == "__main__":
    sys.exit(main())
