"""大盘筹码分布（模型估算）—— 成本分布峰值 / 获利盘 / 集中度

与 `chips.py`（解禁 + 减持压力）无关，这里是**二级市场持仓成本分布**。

模型
--------------------------------------------------------------------------
每日把当日成交量摊到 [最低, 最高] 的价格区间上（三角分布，峰在当日均价），
旧筹码按换手率衰减，凸组合递推：

    w_t(p) = (1 − tr_t) · w_{t−1}(p) + tr_t · Tri_t(p)

- 用**成交量**（股数）加权，不是成交额 —— 要的是「每股平均持仓成本」，
  成交额加权会被高价高成交额的日子抬高均值，语义不同。
- Tri_t(p) 严格归一（积分 = 1），故 Σw ≡ 1，tr_t 就是「今天有多大比例的
  筹码被成本为今天的新筹码替换」。
- 换手率：缓存日线里若带 `turnover`（东财口径，单位 %）就用**真实换手率**；
  缺失时退回**换手率代理** tr_t = 1 − exp(−k_idx · 量_t / 60日均量)：
  平滑映射、不截断（下界不会被强行抬成 0.6%，上界也不会「粘住」），
  k_idx 按指数标定（上证 1.5% / 沪深300 0.9%），但只是相对活动度，不是
  真实绝对水平 —— 界面上必须写明。
- 有效记忆：日换手 1%~1.5% 时半衰期约 46~69 个交易日、平均寿命约 1/tr
  个交易日（约 1~3 个月）。500 日窗口只是**截断**，不是「近两年成本」。
  递推从 n−1−(750+120) 开始，前 120 日丢弃（零初始化 warm-up），
  之后每日快照构成近 750 个交易日（约 3 年）的自身历史，用于分位校准。

解读层的硬约束（避免把概率当信号、把均值当中位数、把描述当预测）
--------------------------------------------------------------------------
- 所有阈值都用**自身滚动分位**（近 750 个交易日），不用 90%/10% 之类绝对值。
- 「多数筹码浮亏」只在 close < 加权平均成本 **且** 获利盘 < 50% 时才说。
- 90% 成本区间只描述收敛/分散；集中度低 = 蓄势特征之一，**方向未知**。
- 峰值不是无条件支撑/压力，统一叫「模型估算的潜在需求区 / 供给区」。
- 「真空区」不用：改报「现价与上方峰之间累计筹码权重 x%」。
- 峰检测参数固定：分箱宽 = ATR20/10，高斯平滑 σ = 1 个分箱，
  两峰最小间距 = max(1×ATR20, 2%)，取占比 top 3。
- 近 20 日迁移只给两个数：平均成本变化 ÷ ATR、主峰匹配后的位移
  （匹配窗口 1×ATR，匹配不上就是「主峰已切换」不做位移解读），
  并同时给出价格、成交额、获利盘的变化，不单独下结论。
- 参数敏感性：换手率缩放 ×0.67/×1.0/×1.33（约等价 k=1%/1.5%/2%）
  × 窗口 250/500，给出获利盘 / 平均成本 / 主峰的取值区段。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

ATR_WIN = 20
BINS_PER_ATR = 10          # 分箱宽度 = ATR20 / 10
PCTL_BARS = 750            # 自身历史分位窗口（约 3 年）
WARMUP_BARS = 120          # 零初始化丢弃段
SNAP_WINDOW = 500          # 常规快照的窗口上限（敏感性另测 250）
MIN_PEAK_SEP_ATR = 1.0     # 两峰最小间距（同时不低于 2% 现价）
MIN_PEAK_SEP_PCT = 0.02
SIGMA_BINS = 1.0           # 高斯平滑 σ（单位：分箱）
TOP_PEAKS = 3
MIG_WIN = 20

# 缺 turnover 字段时的换手率代理基准（日换手率）
K_PROXY = {"sh000001": 0.015, "sh000300": 0.009}

# 敏感性：统一用「换手率代理 k=1%/2%/3%」×「窗口 250/500」检验
# （即使主线用了真实 turnover，也要用代理跑一遍，验证结论对参数是否稳健）
SENS_KS = (0.01, 0.02, 0.03)
SENS_WINDOWS = (250, 500)


# ---------------------------------------------------------------- 基础序列
def _atr(df: pd.DataFrame, win: int = ATR_WIN) -> pd.Series:
    h = df["high"].astype(float)
    l = df["low"].astype(float)
    pc = df["close"].astype(float).shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(win, min_periods=win).mean()


def _tr_series(df: pd.DataFrame, code: str, k: float | None = None):
    """返回 (tr 数组, 模式, 代理 k)。真实换手率优先；缺失才用代理。"""
    n = len(df)
    if "turnover" in df.columns:
        t = pd.to_numeric(df["turnover"], errors="coerce").to_numpy(dtype=float) / 100.0
        ok = np.isfinite(t) & (t > 0) & (t < 0.4)
        if ok.sum() >= max(60, int(n * 0.8)):
            # 稀疏缺口用前值补
            s = pd.Series(np.where(ok, t, np.nan)).ffill().bfill().to_numpy(dtype=float)
            return np.clip(s, 0.0005, 0.35), "actual", None
    base = "volume" if "volume" in df.columns else "amount"
    v = pd.to_numeric(df[base], errors="coerce").astype(float)
    ratio = (v / v.rolling(60, min_periods=20).mean()).fillna(1.0).to_numpy(dtype=float)
    kk = float(k if k is not None else K_PROXY.get(code, 0.012))
    tr = 1.0 - np.exp(-kk * np.clip(ratio, 0.0, 20.0))
    return np.clip(tr, 0.0005, 0.35), f"proxy:k={kk:.3f}", kk


def _grid(df: pd.DataFrame, window: int, atr_last: float):
    seg = df.tail(window)
    lo_raw = float(seg["low"].min())
    hi_raw = float(seg["high"].max())
    bw = max(atr_last / BINS_PER_ATR, 1e-6)
    lo = np.floor(lo_raw / bw) * bw - bw
    hi = np.ceil(hi_raw / bw) * bw + bw
    n = int(min(600, max(8, round((hi - lo) / bw))))
    edges = np.linspace(lo, hi, n + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    return edges, centers, float(edges[1] - edges[0])


def _tri(edges: np.ndarray, l: float, h: float, c: float) -> np.ndarray:
    """三角分布在每个分箱上的质量（CDF 差分，保证总质量 = 1）。"""
    n = len(edges) - 1
    if not np.isfinite(l) or not np.isfinite(h) or h <= l + 1e-9:
        # 一字板 / 数据异常：全部落在包含 c 的箱
        j = int(np.clip(np.searchsorted(edges, c) - 1, 0, n - 1))
        out = np.zeros(n)
        out[j] = 1.0
        return out
    m = (h + l + c) / 3.0
    m = min(max(m, l + 1e-9), h - 1e-9)

    def cdf(x: np.ndarray) -> np.ndarray:
        x = np.clip(x, l, h)
        left = (x - l) ** 2 / ((h - l) * (m - l))
        right = 1.0 - (h - x) ** 2 / ((h - l) * (h - m))
        return np.where(x <= m, left, right)

    w = cdf(edges[1:]) - cdf(edges[:-1])
    w = np.clip(w, 0.0, None)
    s = w.sum()
    return w / s if s > 0 else np.full(n, 1.0 / n)


# ---------------------------------------------------------------- 快照指标
def _cdf_at(centers: np.ndarray, w: np.ndarray, cum: np.ndarray, x: float) -> float:
    if x <= centers[0]:
        return 0.0
    if x >= centers[-1]:
        return 1.0
    j = int(np.searchsorted(centers, x))
    d = centers[j] - centers[j - 1]
    frac = 0.0 if d <= 0 else (x - centers[j - 1]) / d
    return float(cum[j - 1] + frac * w[j])


def _q_at(centers: np.ndarray, w: np.ndarray, cum: np.ndarray, q: float) -> float:
    """CDF 分位 q 对应的价格（箱内线性插值）"""
    q = min(max(q, 0.0), 1.0)
    j = int(np.searchsorted(cum, q, side="left"))
    j = min(max(j, 0), len(centers) - 1)
    prev = cum[j - 1] if j > 0 else 0.0
    wj = w[j]
    if wj <= 0 or j == 0:
        return float(centers[j])
    frac = min(max((q - prev) / wj, 0.0), 1.0)
    return float(centers[j - 1] + frac * (centers[j] - centers[j - 1]))


def _metrics(w: np.ndarray, centers: np.ndarray, close: float, atr: float) -> dict:
    cum = np.cumsum(w)
    avg = float(np.dot(centers, w))
    med = _q_at(centers, w, cum, 0.5)
    lo90 = _q_at(centers, w, cum, 0.05)
    hi90 = _q_at(centers, w, cum, 0.95)
    profit = _cdf_at(centers, w, cum, close) * 100.0
    width_rel = 0.0 if (hi90 + lo90) <= 0 else (hi90 - lo90) / (hi90 + lo90) * 100.0
    gap_atr = 0.0 if atr <= 0 else (close - avg) / atr
    gap_pct = 0.0 if avg <= 0 else (close / avg - 1.0) * 100.0
    return {
        "avg_cost": avg, "median_cost": med, "profit_ratio": profit,
        "lo90": lo90, "hi90": hi90, "width_rel": width_rel,
        "gap_atr": gap_atr, "gap_pct": gap_pct,
    }


def _peaks(w: np.ndarray, centers: np.ndarray, close: float, atr: float):
    """固定参数找峰：高斯平滑 σ=1 箱 → 局部极大 → 按密度贪心取、间距 ≥ max(1×ATR, 2%)"""
    sigma = SIGMA_BINS
    r = int(np.ceil(3 * sigma))
    xs = np.arange(-r, r + 1)
    ker = np.exp(-0.5 * (xs / sigma) ** 2)
    ker /= ker.sum()
    sm = np.convolve(w, ker, mode="same")
    bw = float(centers[1] - centers[0])
    min_sep = max(MIN_PEAK_SEP_ATR * atr, MIN_PEAK_SEP_PCT * close, bw)
    cand = [i for i in range(1, len(sm) - 1)
            if sm[i] > sm[i - 1] and sm[i] >= sm[i + 1] and sm[i] > 0]
    if not cand:
        return []
    cand.sort(key=lambda i: -sm[i])
    acc: list[int] = []
    for i in cand:
        p = centers[i]
        if all(abs(p - centers[j]) >= min_sep for j in acc):
            acc.append(i)
        if len(acc) >= TOP_PEAKS:
            break
    half = min_sep / 2.0
    out = []
    for i in acc:
        p = float(centers[i])
        share = float(w[np.abs(centers - p) <= half].sum() * 100.0)
        d_atr = (p - close) / atr if atr > 0 else 0.0
        if abs(d_atr) < 0.5:
            side = "at"            # 距现价不足 0.5×ATR：归为「现价附近」，不算上方压力/下方支撑
        elif d_atr > 0:
            side = "above"
        else:
            side = "below"
        out.append({
            "price": round(p, 2),
            "share": round(share, 1),
            "side": side,
            "dist_pct": round((p / close - 1.0) * 100.0, 2),
            "dist_atr": round(d_atr, 2),
        })
    out.sort(key=lambda x: -x["share"])
    return out


# ---------------------------------------------------------------- 递推核心
def _simulate(df: pd.DataFrame, tr: np.ndarray, edges: np.ndarray, centers: np.ndarray,
              start: int, rec_from: int, peak_from: int, cols: dict):
    """从 start 递推到末根；rec_from 起记每日标量指标，peak_from 起另存峰与权重。"""
    n = len(df)
    w = np.zeros(len(centers))
    recs = []
    states = {}
    low = df[cols["low"]].to_numpy(dtype=float)
    high = df[cols["high"]].to_numpy(dtype=float)
    close = df[cols["close"]].to_numpy(dtype=float)
    atr = df["_atr"].to_numpy(dtype=float)
    for i in range(start, n):
        tri = _tri(edges, low[i], high[i], close[i])
        t = float(tr[i])
        if i == start:
            w = tri.copy()
        else:
            w = (1.0 - t) * w + t * tri
        s = w.sum()
        if s > 0:
            w /= s
        if i >= rec_from:
            m = _metrics(w, centers, float(close[i]), float(atr[i]))
            recs.append((i, m))
        if i >= peak_from:
            states[i] = {"w": w.copy(), "close": float(close[i]), "atr": float(atr[i])}
    return recs, states


def _pctl(hist: list[float], value: float) -> float:
    arr = np.asarray([x for x in hist if x == x], dtype=float)
    if len(arr) < 30:
        return None
    return round(float((arr < value).mean() * 100.0), 0)


def _snapshot(df: pd.DataFrame, tr: np.ndarray, code: str, window: int,
              start_override: int | None = None):
    """跑一条递推，返回 (末日快照, 历史记录, 滚动状态)。"""
    n = len(df)
    atr_last = float(df["_atr"].iat[-1])
    edges, centers, bw = _grid(df, window, atr_last)
    if start_override is None:
        start = max(0, n - 1 - (PCTL_BARS + WARMUP_BARS))
        rec_from = min(n - 1, start + WARMUP_BARS)
        peak_from = max(rec_from, n - 1 - MIG_WIN)
    else:
        start = start_override
        rec_from = n
        peak_from = max(start, n - 1 - MIG_WIN)
    cols = {"low": "low", "high": "high", "close": "close"}
    recs, states = _simulate(df, tr, edges, centers, start, rec_from, peak_from, cols)
    if not recs and n - 1 in states:
        # 只需要末日的场景（敏感性）：_simulate 里 rec_from=n 时不记 recs，
        # 但 states 里有末日权重，单独算指标
        st = states[n - 1]
        m = _metrics(st["w"], centers, st["close"], st["atr"])
    else:
        m = recs[-1][1]
    return {
        "metrics": m, "recs": recs, "states": states,
        "edges": edges, "centers": centers, "bw": bw,
        "start": start,
    }


def build(df: pd.DataFrame, code: str = "sh000001", k_proxy: float | None = None) -> dict | None:
    """入口：df 需含 date/open/high/low/close + volume 或 amount（turnover 可选）"""
    if df is None or len(df) < WARMUP_BARS + MIG_WIN + ATR_WIN + 10:
        return None
    df = df.copy().reset_index(drop=True)
    for c in ("high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["high", "low", "close"]).reset_index(drop=True)
    df["_atr"] = _atr(df)
    if df["_atr"].isna().iloc[-1]:
        return None
    n = len(df)
    atr_last = float(df["_atr"].iat[-1])
    close_last = float(df["close"].iat[-1])

    tr, tr_mode, k_used = _tr_series(df, code, k_proxy)
    sim = _snapshot(df, tr, code, SNAP_WINDOW)
    m = sim["metrics"]
    st = sim["states"][n - 1]
    w_last = st["w"]

    # ---- 历史分位（近 750 个交易日）
    recs = sim["recs"]
    hist_profit = [r[1]["profit_ratio"] for r in recs]
    hist_gap_atr = [r[1]["gap_atr"] for r in recs]
    hist_width = [r[1]["width_rel"] for r in recs]
    hist_abs_gap = [abs(r[1]["gap_atr"]) for r in recs]
    hist = {i: mm for i, mm in recs}

    # ---- 峰会 / 峰
    peaks_now = _peaks(w_last, sim["centers"], close_last, atr_last)
    main = peaks_now[0] if peaks_now else None

    # 紧邻上方 / 下方峰（按价格距离）
    above_p = sorted([p for p in peaks_now if p["side"] == "above"], key=lambda p: p["price"])
    below_p = sorted([p for p in peaks_now if p["side"] == "below"], key=lambda p: -p["price"])
    near_above = above_p[0] if above_p else None
    near_below = below_p[0] if below_p else None

    gap_w = None
    gap_range = None
    if near_above:
        lo, hi = close_last, near_above["price"]
        mask = (sim["centers"] > lo) & (sim["centers"] < hi)
        gap_w = round(float(w_last[mask].sum() * 100.0), 1)
        gap_range = [round(lo, 2), round(hi, 2)]

    # ---- 近 20 日迁移
    i20 = n - 1 - MIG_WIN
    mig = None
    if i20 in hist and i20 in sim["states"]:
        m20 = hist[i20]
        s20 = sim["states"][i20]
        p20 = _peaks(s20["w"], sim["centers"], s20["close"], s20["atr"])
        main20 = p20[0] if p20 else None
        avg_chg_atr = (m["avg_cost"] - m20["avg_cost"]) / atr_last if atr_last > 0 else None
        matched = False
        peak_shift = None
        if main and main20:
            tol = max(MIN_PEAK_SEP_ATR * atr_last, 1e-9)
            cand = min(p20, key=lambda p: abs(p["price"] - main["price"]))
            if abs(cand["price"] - main["price"]) <= tol:
                matched = True
                peak_shift = round((main["price"] - cand["price"]) / atr_last, 2)
        liq_col = "amount" if "amount" in df.columns else ("volume" if "volume" in df.columns else None)
        liq_chg = None
        if liq_col:
            lv = pd.to_numeric(df[liq_col], errors="coerce").astype(float)
            a_now = float(lv.iloc[-20:].mean())
            a_then = float(lv.iloc[max(0, i20 - 19):i20 + 1].mean())
            if a_then > 0:
                liq_chg = round((a_now / a_then - 1.0) * 100.0, 1)
        close20 = float(df["close"].iat[i20])
        mig = {
            "avg_cost_chg_atr": round(avg_chg_atr, 2),
            "main_peak_shift_atr": peak_shift,
            "main_peak_matched": matched,
            "main_peak_prev": round(main20["price"], 2) if main20 else None,
            "price_chg_pct": round((close_last / close20 - 1.0) * 100.0, 2),
            "liq_chg_pct": liq_chg,
            "liq_col": liq_col,
            "profit_chg_pp": round(m["profit_ratio"] - m20["profit_ratio"], 1),
        }
        _ = p20

    # ---- 参数敏感性：换手率代理 k=1%/2%/3% × 窗口 250/500
    df_no_turn = df.drop(columns=["turnover"]) if "turnover" in df.columns else df
    sens_runs = []
    for kk in SENS_KS:
        tr_v, _, _ = _tr_series(df_no_turn, code, kk)
        for wd in SENS_WINDOWS:
            try:
                sv = _snapshot(df, tr_v, code, wd, start_override=max(0, n - 1 - wd))
                mm = sv["metrics"]
                stv = sv["states"][n - 1]
                pk = _peaks(stv["w"], sv["centers"], stv["close"], stv["atr"])
                sens_runs.append({
                    "k": kk, "window": wd,
                    "profit": round(mm["profit_ratio"], 1),
                    "avg_cost": round(mm["avg_cost"], 1),
                    "main_peak": round(pk[0]["price"], 1) if pk else None,
                })
            except Exception:  # noqa: BLE001
                continue
    sens = None
    if sens_runs:
        prof = [x["profit"] for x in sens_runs]
        avg = [x["avg_cost"] for x in sens_runs]
        pks = sorted({x["main_peak"] for x in sens_runs if x["main_peak"] is not None})
        sens = {
            "ks": list(SENS_KS), "windows": list(SENS_WINDOWS),
            "profit_range": [min(prof), max(prof)],
            "avg_cost_range": [min(avg), max(avg)],
            "main_peak_values": pks,
            "profit_span_pp": round(max(prof) - min(prof), 1),
            "main_peak_span_pct": (
                round((max(pks) / min(pks) - 1.0) * 100.0, 2) if len(pks) > 1 and min(pks) > 0 else 0.0
            ),
        }

    # ---- 分箱输出（给前端画图，统一压到 ≤ 56 档，保留总质量）
    edges, centers_g, bw = sim["edges"], sim["centers"], sim["bw"]
    nbin = len(centers_g)
    max_rows = 56
    step = max(1, int(np.ceil(nbin / max_rows)))
    w_disp = []
    for j in range(0, nbin, step):
        w_disp.append(float(w_last[j:j + step].sum()))
    n_d = len(w_disp)
    bw_d = bw * step
    lo_d = float(edges[0])
    # 每档中心 = 该聚合组覆盖区间的中心
    centers_d = lo_d + bw_d * (np.arange(n_d) + 0.5)

    out = {
        "asof": str(df["date"].iloc[-1])[:10],
        "close": round(close_last, 2),
        "atr20": round(atr_last, 2),
        "tr_mode": tr_mode,
        "tr_last_pct": round(float(tr[-1]) * 100.0, 2),
        "window": SNAP_WINDOW,
        "warmup_bars": WARMUP_BARS,
        "pctl_bars": min(len(recs), PCTL_BARS),
        "profit_ratio": round(m["profit_ratio"], 1),
        "median_cost": round(m["median_cost"], 2),
        "avg_cost": round(m["avg_cost"], 2),
        "avg_gap_pct": round(m["gap_pct"], 2),
        "avg_gap_atr": round(m["gap_atr"], 2),
        "band90": [round(m["lo90"], 2), round(m["hi90"], 2)],
        "width_rel": round(m["width_rel"], 1),
        "profit_pctl": _pctl(hist_profit, m["profit_ratio"]),
        "avg_gap_pct_pctl": _pctl(hist_abs_gap, abs(m["gap_atr"])),
        "conc_pctl": _pctl(hist_width, m["width_rel"]),
        "profit_hist_n": len(hist_profit),
        "peaks": peaks_now,
        "main_peak": main,
        "near_above_peak": near_above,
        "near_below_peak": near_below,
        "gap_weight_to_above_pct": gap_w,
        "gap_weight_range": gap_range,
        "migration": mig,
        "sens": sens,
        "dist": {
            "lo": round(lo_d, 2), "bw": round(bw_d, 3),
            "w": [round(x, 5) for x in w_disp],
            "close": round(close_last, 2),
            "avg": round(m["avg_cost"], 2),
            "main_peak": main["price"] if main else None,
        },
        "peak_params": {
            "bin": "ATR20/10", "sigma_bins": SIGMA_BINS,
            "min_sep": f"max({MIN_PEAK_SEP_ATR:g}×ATR20, {MIN_PEAK_SEP_PCT*100:g}%)",
        },
    }
    out["text"] = _explain(out)
    return out


def _fmt_num(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".") if isinstance(x, float) else str(x)


def _explain(c: dict) -> str:
    """条件化文案：只写数据与条件结论，不写绝对信号 / 预测。"""
    bits: list[str] = []
    pr, pp = c["profit_ratio"], c["profit_pctl"]
    pp_s = f"近3年 {pp:.0f} 分位" if pp is not None else "自身历史样本不足"
    bits.append(f"获利盘 {pr:.1f}%（{pp_s}）")

    ga = c["avg_gap_atr"]
    gp = c["avg_gap_pct"]
    ap = c["avg_gap_pct_pctl"]
    bits.append(
        f"现价较加权平均成本 {_fmt_num(c['avg_cost'])} 偏离 {gp:+.2f}%"
        f"（{ga:+.2f}×ATR，近3年 {ap:.0f} 分位）" if ap is not None else
        f"现价较加权平均成本 {_fmt_num(c['avg_cost'])} 偏离 {gp:+.2f}%（{ga:+.2f}×ATR）"
    )
    if c["close"] < c["avg_cost"] and pr < 50.0:
        bits.append("现价低于加权平均成本且获利盘不足 50%，多数筹码处于浮亏")

    lo, hi = c["band90"]
    cp = c["conc_pctl"]
    cs = f"；相对带宽 {c['width_rel']:.1f}%，处近3年 {cp:.0f} 分位（越低越集中）" if cp is not None else ""
    conc_txt = f"90% 成本区间 {lo:.2f}–{hi:.2f}{cs}"
    if cp is not None:
        if cp <= 20:
            conc_txt += "；筹码相对收敛，属蓄势特征之一，方向需结合结构边界判断"
        elif cp >= 80:
            conc_txt += "；筹码分布相对分散"
    bits.append(conc_txt)

    main = c.get("main_peak")
    if main:
        if main.get("side") == "at":
            bits.append(f"主峰 {main['price']:.0f} 位于现价附近"
                        f"（峰区筹码占比 {main['share']:.0f}%）")
        else:
            bits.append(f"主峰 {main['price']:.0f}（峰区筹码占比 {main['share']:.0f}%，"
                        f"距现价 {main['dist_atr']:+.2f}×ATR）")
    ab = c.get("near_above_peak")
    if ab:
        gw = c.get("gap_weight_to_above_pct")
        s = f"上方最近显著峰 {ab['price']:.0f} 为模型估算的潜在供给区"
        if gw is not None:
            s += f"；现价与上方峰之间累计筹码权重 {gw:.1f}%"
        bits.append(s)
    bl = c.get("near_below_peak")
    if bl:
        bits.append(f"下方最近显著峰 {bl['price']:.0f} 为模型估算的潜在需求区"
                    "（需价格回落至该区域且该批筹码未转为集中获利了结）")

    mig = c.get("migration")
    if mig:
        if mig["main_peak_matched"] and mig["main_peak_shift_atr"] is not None:
            pk_txt = f"主峰匹配后位移 {mig['main_peak_shift_atr']:+.2f}×ATR"
        elif mig["main_peak_matched"]:
            pk_txt = "主峰匹配"
        else:
            pk_txt = "主峰 20 日内发生切换，不做位移解读"
        liq = mig.get("liq_chg_pct")
        liq_word = "成交额" if mig.get("liq_col") == "amount" else "成交量"
        liq_txt = f"，{liq_word}均值较 20 日前 {liq:+.1f}%" if liq is not None else ""
        m_txt = (f"近 20 个交易日：加权平均成本变化 {mig['avg_cost_chg_atr']:+.2f}×ATR，"
                 f"{pk_txt}；同期价格 {mig['price_chg_pct']:+.2f}%{liq_txt}，"
                 f"获利盘 {mig['profit_chg_pp']:+.1f}pp")
        # 与价格方向 / 量能 / 获利盘一起给条件解读，不单独下结论
        chg, pc = mig["avg_cost_chg_atr"], mig["price_chg_pct"]
        lc = liq if liq is not None else 0.0
        if pc > 0 and chg > 0.1 and lc > 3:
            m_txt += "；成本上移伴随放量上行，属高位换手，是否派发需结合关键位与后续量价确认"
        elif pc > 0 and chg > 0.1 and lc < -3:
            m_txt += "；成本上移但量能收缩，换手不充分，需结合关键位判断"
        elif pc < 0 and chg < -0.1:
            m_txt += "；价格与成本同步下移，可能是低位换手也可能是下跌中的成本下移，需结合量能确认"
        else:
            m_txt += "；需结合结构边界判断，不做单一结论"
        bits.append(m_txt)

    sens = c.get("sens")
    if sens:
        pkv = sens.get("main_peak_values") or []
        pk_txt = f"{' / '.join(str(int(x)) for x in pkv)}" if pkv else "—"
        sens_txt = (f"参数敏感性（换手率代理 k=1%/2%/3%、窗口 250/500）：获利盘 "
                    f"{sens['profit_range'][0]:.1f}%~{sens['profit_range'][1]:.1f}%，"
                    f"加权平均成本 {sens['avg_cost_range'][0]:.1f}~{sens['avg_cost_range'][1]:.1f}，"
                    f"主峰 {pk_txt}")
        if sens.get("profit_span_pp", 0) >= 10 or sens.get("main_peak_span_pct", 0) >= 5:
            sens_txt += (f"；参数敏感性偏高（主峰取值跨度 {sens.get('main_peak_span_pct', 0):.1f}%），"
                         "峰位与分位仅作参考，不构成信号")
        bits.append(sens_txt)
    return "；".join(bits) + "。"


if __name__ == "__main__":
    import json
    import pathlib
    import sys

    ROOT = pathlib.Path(__file__).resolve().parents[1]
    fp = ROOT / "web" / "data" / "index_sh.parquet"
    df = pd.read_parquet(fp)
    rep = build(df, "sh000001")
    print(json.dumps({k: (v if k != "dist" else {"n": len(v["w"])}) for k, v in rep.items()},
                     ensure_ascii=False, indent=1)[:4000])
    _ = sys
