#!/usr/bin/env python3
"""炒股工作台 · 数据管道入口

用法:
    python pipeline/main.py --stage warmup   # 盘前预热：历史K线 / 映射表 / 宏观原始数据 / 新闻
    python pipeline/main.py --stage score    # 盘中评分：快照 -> 12维 -> 发布
    python pipeline/main.py --stage close    # 收盘复核：补当日收盘K线、重算并归档
    python pipeline/main.py --stage score --force      # 忽略交易日判断
    python pipeline/main.py --stage warmup --rebuild-map  # 强制重建个股-板块映射

每日节奏（北京时间，见 .github/workflows/daily.yml）：
    09:10 warmup（一天一次）→ 09:35~15:05 每 30 分钟 score（其中 09:45 / 13:25 两档
    是为「09:50 / 13:30 开始操作」专门加的）→ 15:35 close（当天唯一一次写整份归档）。

产物统一写入 web/data/，随 GitHub Pages 一起发布。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import chips                 # noqa: E402
import clock                 # noqa: E402
import events as EV          # noqa: E402
import factors as F          # noqa: E402
import flow                  # noqa: E402
import levels                # noqa: E402
import macro as M            # noqa: E402
import national_team as NT   # noqa: E402
import score as S            # noqa: E402
import sources               # noqa: E402
import swing                 # noqa: E402
import valuation as VAL      # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
CFG = pathlib.Path(__file__).resolve().parent / "config"
DATA = ROOT / "web" / "data"
CACHE = DATA / "cache"

# 板块宇宙扩到二级细分（127 个）后，K 线与成分股请求量翻 4 倍。
# 实测这两个通道（腾讯 K 线 / 东财 clist）都能承受 6 路并发；
# 再高收益递减且容易触发对端限流。
HIST_WORKERS = 6
CONS_WORKERS = 6


# --------------------------------------------------------------------- utils
def load_cfg() -> tuple[dict, dict]:
    w = yaml.safe_load((CFG / "weights.yaml").read_text(encoding="utf-8"))
    meta_fp = CFG / "sector_meta.json"
    if not meta_fp.exists():
        # 首次运行（含 CI 首次构建）自动生成，免去「必须先手动跑一次」的前置步骤
        print(f"[init] 未找到 {meta_fp.name}，自动拉取行业板块清单 …")
        try:
            import sync_boards                    # 同目录模块
            meta_fp = sync_boards.ensure_sector_meta()
        except Exception as e:                    # noqa: BLE001
            raise SystemExit(
                f"[error] 自动生成 {meta_fp.name} 失败：{e}\n"
                "        请检查网络后重试，或手动运行: python pipeline/sync_boards.py"
            )
    meta = json.loads(meta_fp.read_text(encoding="utf-8"))
    return w, meta


def _dump(fp: pathlib.Path, obj) -> None:
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _read_parquet(name: str, required: bool = False) -> pd.DataFrame:
    fp = DATA / name
    if not fp.exists():
        if required:
            print(f"[warn] 缺少 {fp}，建议先运行 --stage warmup")
        return pd.DataFrame()
    try:
        return pd.read_parquet(fp)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] read {name}: {e}")
        return pd.DataFrame()


def _write_parquet(name: str, df: pd.DataFrame) -> None:
    if df is None or df.empty:
        return
    fp = DATA / name
    fp.parent.mkdir(parents=True, exist_ok=True)
    try:
        df.to_parquet(fp, index=False)
        print(f"[warmup] {name}: {len(df)} 行")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] write {name}: {e}")


# ---------------------------------------------------------------- warmup
def _hist_one(b: dict, start: str, end: str) -> str:
    """单个板块的日 K 线增量更新。返回 ok / skip / fail / nosrc。"""
    fp = CACHE / f"{b['code']}.parquet"
    try:
        if fp.exists():
            old = pd.read_parquet(fp)
            last = pd.to_datetime(old["date"]).max()
            beg = (last + pd.Timedelta(days=1)).strftime("%Y%m%d")
            if beg > end:
                return "skip"                     # 已是最新
            new = sources.board_hist(b["name"], beg, end, b["code"], b.get("sw_code"))
            df = pd.concat([old, new], ignore_index=True).drop_duplicates("date")
        else:
            df = sources.board_hist(b["name"], start, end, b["code"], b.get("sw_code"))
        if df is None or df.empty:
            print(f"[warn] hist {b['name']}: 无 K 线数据源")
            return "nosrc"
        df.to_parquet(fp, index=False)
        return "ok"
    except Exception as e:  # noqa: BLE001
        print(f"[warn] hist {b['name']}: {str(e)[:110]}")
        return "fail"


def stage_warmup(w: dict, meta: dict, rebuild_map: bool = False) -> None:
    """预热：抓历史 K 线（增量）、板块映射、宏观原始数据、新闻、解禁/减持"""
    CACHE.mkdir(parents=True, exist_ok=True)
    end = clock.today().strftime("%Y%m%d")
    start = (clock.today() - dt.timedelta(days=560)).strftime("%Y%m%d")

    # ---- 板块历史 K 线（增量，并发）
    boards = meta["boards"]
    t0 = time.time()
    tally = {"ok": 0, "skip": 0, "fail": 0, "nosrc": 0}
    with ThreadPoolExecutor(max_workers=HIST_WORKERS) as ex:
        for r in ex.map(lambda b: _hist_one(b, start, end), boards):
            tally[r] += 1
    print(f"[warmup] boards ok={tally['ok']} skip={tally['skip']} "
          f"fail={tally['fail']} nosrc={tally['nosrc']} / {len(boards)}"
          f"（{time.time() - t0:.1f}s）")

    # ---- 新闻
    _write_parquet("news.parquet", sources.fetch_news())

    # ---- 筹码原始数据
    _write_parquet("release.parquet", sources.release_calendar(
        end, (clock.today() + dt.timedelta(days=180)).strftime("%Y%m%d")))
    _write_parquet("share_change.parquet", sources.share_change())

    # ---- 宏观原始数据
    _write_parquet("margin.parquet", sources.margin_balance())
    _write_parquet("lpr.parquet", sources.lpr())
    _write_parquet("sf.parquet", sources.social_financing())

    # ---- 财经日历（真实事件表：美联储议息 / 非农 / CPI / LPR / 政策会议 …）
    # 多取到未来 200 天（> 产物 horizon 的 120 天）：留出富余，这样即使某天
    # warmup 失败，score 用旧日历也还能覆盖住整个展示窗口。
    try:
        _write_parquet("events_raw.parquet", sources.econ_calendar(
            (clock.today() - dt.timedelta(days=10)).strftime("%Y-%m-%d"),
            (clock.today() + dt.timedelta(days=200)).strftime("%Y-%m-%d")))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] econ calendar: {str(e)[:120]}")

    # ---- 基准指数（沪深300 / 上证，用于量价与情绪）
    try:
        idx = sources.index_daily("sh000300")
        _write_parquet("index_hs300.parquet", idx)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] hs300: {e}")
    try:
        sh = sources.index_daily("sh000001")
        _write_parquet("index_sh.parquet", sh)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] sh000001: {e}")

    # ---- 主力资金流历史（尽力而为，一天试一次）
    # 海外 runner 上东财的历史资金流接口基本拿不到（push2his 连不上、其余只回当天 1 条，
    # 2026-09-22 探针实测），所以趋势主要靠 score 阶段**逐日累积**。
    # 这里每天仍试一次：成本只是几个快速失败的连接，而万一哪个域名哪天放开了，
    # 就能一次补回几十天历史。
    try:
        fh = flow.refresh_daily(_read_parquet("flow_hist.parquet"))
        _write_parquet("flow_hist.parquet", fh)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] flow hist: {str(e)[:110]}")

    # ---- 个股 → 板块 映射（筹码归属基础）
    chips.build_map(meta["boards"], force=rebuild_map)

    # ---- 国家队季度持仓（一天试一次：报告期季更，抓取要翻 datacenter 报表）
    try:
        NT.refresh_holders()
    except Exception as e:  # noqa: BLE001
        print(f"[warn] national team holders: {str(e)[:110]}")

    # ---- 交易日历
    M.trade_calendar(refresh=True)


# ----------------------------------------------------------------- score
def _load_macro_inputs() -> dict:
    return {
        "margin": _read_parquet("margin.parquet"),
        "lpr": _read_parquet("lpr.parquet"),
        "sf": _read_parquet("sf.parquet"),
        "idx": _read_parquet("index_hs300.parquet"),
        "news": _read_parquet("news.parquet"),
    }


def _prefetch_cons(boards: list[dict]) -> dict[str, pd.DataFrame]:
    """并发预取全部板块成分股（共振因子要用）。

    成分股只能逐个板块请求（clist 的 `secids` 多标的查询在板块上不可用），
    127 个板块串行是一分钟量级的开销，并发后降到十秒级。
    单个板块失败只影响它自己的共振因子（退化为中性 0.5），不阻断整体评分。
    """
    def one(b: dict):
        try:
            return str(b["code"]), sources.board_cons(b["name"], b["code"])
        except Exception as e:  # noqa: BLE001
            print(f"[warn] cons {b['name']}: {str(e)[:90]}")
            return str(b["code"]), pd.DataFrame()

    out: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=CONS_WORKERS) as ex:
        for code, df in ex.map(one, boards):
            out[code] = df
    return out


def stage_score(w: dict, meta: dict, full_archive: bool = False,
                val_full: bool = False) -> None:
    # 北京时间（绝不能用 dt.datetime.now()：CI runner 是 UTC，会把 15:43 写成 07:43，
    # 并让下面的盘中判定恒为真 —— 见 clock.py）
    now = clock.now()
    intraday = bool(w.get("intraday", {}).get("mark", True)) and clock.is_intraday(now.time())

    try:
        snap = sources.board_snapshot()
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"[error] 板块快照获取失败，保留上一版产物: {e}")
    sidx = {str(r["code"]): r for _, r in snap.iterrows()}
    mktcap = {str(r["code"]): r.get("mktcap") for _, r in snap.iterrows()}

    t_con = time.time()
    cons_map = _prefetch_cons(meta["boards"])
    ok_cons = sum(1 for v in cons_map.values() if v is not None and not v.empty)
    print(f"[score] 成分股就绪 {ok_cons}/{len(meta['boards'])}（{time.time() - t_con:.1f}s）")

    mi = _load_macro_inputs()
    news = mi["news"]
    rel = _read_parquet("release.parquet")
    shr = _read_parquet("share_change.parquet")
    bmap = chips.load_map()

    # ---- 基准：沪深300 近 20 日
    bench_r20 = None
    try:
        idx = mi["idx"] if not mi["idx"].empty else sources.index_daily("sh000300")
        bench_r20 = float(idx["close"].iloc[-1] / idx["close"].iloc[-21] - 1)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] benchmark: {e}")
        idx = pd.DataFrame()

    # ---- 筹码压力（按板块预聚合一次）
    rel_raw = chips.release_pressure(rel, bmap, w["penalty"].get("horizon_days", 30))
    red_cnt = chips.reduction_counts(shr, bmap, days=30)

    policy_words = [x for v in meta.get("policy_signals", {}).values() for x in v]
    price_words = meta.get("price_signals", [])
    blacklist = meta.get("blacklist", [])
    blk_cap = float(w.get("blacklist", {}).get("cap", 45.0))
    blk_on = bool(w.get("blacklist", {}).get("enabled", True))
    pen_cfg = w["penalty"]

    # ---- 市场广度
    up = float(pd.to_numeric(snap.get("up"), errors="coerce").fillna(0).sum()) \
        if "up" in snap.columns else 0.0
    dn = float(pd.to_numeric(snap.get("down"), errors="coerce").fillna(0).sum()) \
        if "down" in snap.columns else 0.0
    breadth = 0.5 if up + dn == 0 else up / (up + dn)

    scored: list[dict] = []
    for b in meta["boards"]:
        fp = CACHE / f"{b['code']}.parquet"
        if not fp.exists():
            print(f"[skip] {b['name']}: 无缓存K线，请先跑 warmup")
            continue
        df = pd.read_parquet(fp)
        if len(df) < 61:
            print(f"[skip] {b['name']}: K线不足 61 根")
            continue

        row = sidx.get(str(b["code"]), {})
        news_norm, news_hits = F.board_news(news, b.get("keywords", []), now)
        val_score, val_src = F.valuation(df)

        # 区间位置（从高点回撤 / 从低点反弹）。纯展示用途，不影响评分，
        # 所以失败只降级为空，绝不让它拖垮整块评分。
        try:
            sw = swing.swing_stats(df)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] swing {b['name']}: {str(e)[:90]}")
            sw = {}

        f = {
            "momentum": F.momentum(df, bench_r20),
            "trend": F.trend(df),
            "volume_price": F.volume_price(df),
            "turnover": F.turnover(df),
            "fund_flow": F.fund_flow(row.get("main_inflow_pct")),
            "valuation": val_score,
            "cycle": F.cycle(df, F.count_hits(news, price_words)),
            "clearing": F.clearing(b.get("clearing_score", 0.5)),
            "policy": F.policy(F.count_hits(news, policy_words)),
            "news": news_norm,
            "resonance": F.resonance(cons_map.get(str(b["code"]))),
        }

        base = S.combine(f, w["weights"])

        # ---- 第 12 维：筹码供给罚分（精确归属）
        # release_ratio 返回原始比例（如 2.5% = 0.025），归一化在 chip_supply 内完成
        rr, rel_detail = chips.release_ratio(b["code"], mktcap.get(str(b["code"])), rel_raw)
        rcnt = int(red_cnt.get(str(b["code"]), 0))
        penalty = F.chip_supply(rr, rcnt,
                                pen_cfg["release_weight"],
                                pen_cfg["reduction_weight"],
                                pen_cfg["chip_supply_max"],
                                pen_cfg.get("release_threshold", 0.05),
                                pen_cfg.get("reduction_threshold", 5.0))

        # blacklisted 由 sync_boards 在生成 sector_meta 时算好：二级板块要按
        # 上级一级行业继承（"普钢"命中 blacklist 里的"钢铁"，但字面不含该词）。
        # 缺字段时回退到旧的字面匹配逻辑。
        black = b.get("blacklisted")
        if black is None:
            black = any((k in b["name"]) or (k in b.get("keywords", [])) for k in blacklist)
        final = S.finalize(base, penalty, black, blk_cap, blk_on)
        label, hint = S.grade(final, w["grade"])

        rec = {
            "code": b["code"],
            "name": b["name"],
            "parent": b.get("parent", ""),
            "score": final,
            "base": round(base, 1),
            "label": label,
            "action_hint": hint,
            "blacklisted": black,
            "clearing_stage": b.get("clearing_stage", "未出清"),
            "factors": {k: round(v, 3) for k, v in f.items()},
            "penalty": round(penalty, 2),
            "penalty_detail": {"release_ratio": rel_detail.get("ratio"),
                               "release_mv_yi": rel_detail.get("release_mv_yi"),
                               "reduction_cnt": rcnt},
            "valuation_source": val_src,
            "swing": sw,
            "intraday": intraday,
            "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
            "news": news_hits[:20],
        }
        scored.append(rec)
        _dump(DATA / "sectors" / f"{b['code']}.json", rec)

    # 板块宇宙变更时（例如 申万一级 -> 申万二级），旧板块的 JSON 既不会被覆盖
    # 也永不删除，会让已发布的 web/data/sectors/ 长期堆积无效文件。
    # 以 meta["boards"]（当前宇宙）而非 scored（本轮成功项）为基准判断：
    # 偶发失败的板块只是本轮不刷新，文件保留、下轮重写，不会被误删。
    keep = {str(b["code"]) for b in meta["boards"]}
    sdir = DATA / "sectors"
    if sdir.exists():
        stale = [p for p in sdir.glob("*.json") if p.stem not in keep]
        for p in stale:
            try:
                p.unlink()
            except OSError:
                pass
        if stale:
            print(f"[score] 清理 {len(stale)} 个已移出宇宙的板块 JSON（当前宇宙 {len(keep)} 个）")

    if not scored:
        raise SystemExit("[error] 无任何板块完成评分，保留上一版产物")

    # ---- 宏观分四要素
    liq, liq_d = M.liquidity(mi["margin"], mi["lpr"], mi["sf"])
    vp, vp_d = M.volume_price(idx, breadth)
    pol, pol_d = M.policy_strength(news, meta.get("policy_signals", {}))
    zt = dtz = None
    try:
        zt, dtz = sources.limit_up_pool(M.last_trading_day().strftime("%Y%m%d"))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] limit pool: {e}")
    sent, sent_d = M.sentiment(idx, zt, dtz, mi["margin"])

    mw = w["macro"]["weights"]
    m = S.macro_score(liq, vp, pol, sent, mw, w["macro"]["sentiment_inverse"])
    ga, gn = w["macro"]["gate_attack"], w["macro"]["gate_neutral"]

    _dump(DATA / "meta.json", {
        "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
        "intraday": intraday,
        "macro_score": m,
        "macro_zone": S.macro_zone(m, ga, gn),
        "count": len(scored),
        "level": meta.get("level", ""),
        "bench_r20": None if bench_r20 is None else round(bench_r20, 4),
        "macro_detail": {
            "liquidity": {"score": round(liq, 3), **liq_d},
            "volume_price": {"score": round(vp, 3), **vp_d},
            "policy": {"score": round(pol, 3), **pol_d},
            "sentiment": {"score": round(sent, 3), **sent_d,
                          "inverted": bool(w["macro"]["sentiment_inverse"])},
        },
    })

    scored.sort(key=lambda x: -x["score"])
    _dump(DATA / "index.json", [{
        "code": r["code"], "name": r["name"], "score": r["score"],
        "label": r["label"],
        "action_hint": S.action_matrix(r["score"], m, ga, gn),
        "parent": r.get("parent", ""),
        # 区间位置精简版（默认 250 日窗口）：供前端列表排序与展示，
        # 分窗口明细在各板块自己的 JSON 里，避免 index 膨胀
        "swing": swing.brief(r.get("swing") or {}),
    } for r in scored])

    # ---- 大盘关键位（周线 / 月线 / 年线支撑压力）
    # 优先用 warmup 缓存的指数日线；缓存缺失才回源，避免评分阶段额外外呼
    try:
        def _idx_daily(sym: str) -> pd.DataFrame:
            fp = DATA / ("index_sh.parquet" if sym == "sh000001" else "index_hs300.parquet")
            if fp.exists():
                return pd.read_parquet(fp)
            return sources.index_daily(sym)

        lv = levels.build(_idx_daily)
        _dump(DATA / "levels.json", lv)
        head = (lv["indices"][0].get("summary") or {}).get("text", "")
        print(f"[score] 大盘关键位：{head}")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] levels: {str(e)[:140]}")

    # ---- 事件日历（未来可能引起较大波动的事件：美联储议息 / 非农 / CPI / 政策会议 / 解禁…）
    # 原始日历由 warmup 落盘；缺失时 events.build 会回源，单跑 score 也能出这份产物
    try:
        ev_cfg = EV.load_rules()
        raw_ev = _read_parquet("events_raw.parquet")
        if raw_ev.empty:
            print("[warn] 缺 events_raw.parquet，回源拉取财经日历")
            raw_ev = EV.load_calendar()
        rep = EV.build(raw_ev, ev_cfg, clock.today(), rel)
        _dump(DATA / "events.json", rep)
        nh = rep.get("next_high") or {}
        print(f"[score] 事件日历 {rep['count']} 条（高 {rep['counts']['high']} / "
              f"中 {rep['counts']['mid']} / 低 {rep['counts']['low']}）"
              f"｜最近高优先 {nh.get('date', '')} {nh.get('name', '')}")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] events: {str(e)[:140]}")

    # ---- 主力资金流（大盘沪深两市 + 板块排行）
    # 复用本轮**已经拿到的 snap**：clist 是最容易触发对端限流的通道，能省一次是一次。
    # 分时走 push2delay（海外 runner 上唯一可用的域名，见 sources.py 的实测表）。
    # 整块失败只让这个视图空着，绝不阻断评分主流程。
    try:
        fl, fh = flow.build(snap, {str(b["code"]) for b in meta["boards"]},
                            _read_parquet("flow_hist.parquet"), intraday=intraday)
        _dump(DATA / "flow.json", fl)
        _write_parquet("flow_hist.parquet", fh)
        mk = fl["market"]
        print(f"[score] 主力资金流 两市 {mk['total'].get('main_yi')} 亿"
              f"（沪 {mk['sh'].get('main_yi')} / 深 {mk['sz'].get('main_yi')}）"
              f"｜板块 净流入 {fl['stats']['inflow_n']}/{fl['stats']['board_count']}"
              f"｜分时 {len(fl['curve']['t'])} 点｜历史 {fl['history']['days']} 天")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] flow: {str(e)[:140]}")

    # ---- 国家队动向（ETF 份额日频代理 + 季度持仓底牌）
    # 份额是逐日累积的快照差：盘中每次 score 覆盖当天那份，收盘那次即最终值。
    # 整块失败只让这个视图空着，绝不阻断评分主流程（与 flow/events 同款降级）。
    try:
        NT.refresh_etf_hist()
        team = NT.build(refresh=False)
        _dump(DATA / "team.json", team)
        print(f"[score] 国家队 ETF {len(team['etf']['items'])} 只 / "
              f"{team['etf']['days']} 天历史 / 异动 {len(team['etf']['alerts'])} 条"
              f"｜持仓 {team['holders']['report_date']} "
              f"{len(team['holders']['items'])} 家")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] national team: {str(e)[:140]}")

    # ---- 估值与情绪（valuation.py）
    # 分两档：盘中只刷情绪（成交额/升贴水/波动率都是盘中量，10~20 秒）；
    # 行业与宽基 PE 是 T 日盘后才有，放在 close 与盘后 val 档，避免每 30 分钟白跑 90 秒。
    try:
        v = VAL.build(full=val_full)
        print(f"[score] 估值情绪 {v['mode']} 档｜宽基 {len(v['wide'])} 行业 "
              f"{len(v['industries'])} 情绪 {len(v['sentiment']['items'])} "
              f"合成 {v['sentiment']['fg_latest']}")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] valuation: {str(e)[:140]}")

    # ---- 归档策略（weights.yaml 的 archive 段）
    # 为什么默认「只在 close 阶段归档」：整份快照约 200 KB/次，而盘中已改成每 30 分钟
    # 跑一次 —— 每次都归档的话一年要往 git 里堆约 640 MB。但 backtest.load_snapshots
    # 是**按日期去重**的，且同一天里「整份快照」优先于 summary，所以盘中多写的那几份
    # 对 IC 没有任何增量，纯粹撑仓库。改成 close 一天一份：样本数仍为 1 天 1 份，
    # 与「跨日积累样本」的需求完全一致，仓容却降到约 58 MB/年。
    arc_cfg = w.get("archive", {}) or {}
    mode = str(arc_cfg.get("mode", "on_close")).lower()
    want_archive = (mode == "always") or (mode == "on_close" and full_archive)
    arc = DATA / "archive" / now.strftime("%Y/%m")

    if not want_archive:
        print(f"[score] 非收盘阶段：跳过归档（archive.mode={mode}），"
              f"只刷新发布数据，避免仓库膨胀")
    else:
        _dump(arc / f"{now.strftime('%Y%m%d_%H%M')}.json", {
            "updated": now.isoformat(timespec="seconds"),
            "intraday": intraday,
            "macro_score": m,
            "macro_detail": {"liquidity": round(liq, 3), "volume_price": round(vp, 3),
                             "policy": round(pol, 3), "sentiment": round(sent, 3)},
            "boards": scored,
            # 真实数据显式标记，与 make_demo.py 的 demo=true 对应；
            # backtest.load_snapshots 据此剔除合成快照
            "demo": False,
        })

        # ---- 轻量「分数矩阵」快照（跨日 IC 评估用；开关见 weights.yaml 的 archive 段）
        # 为什么非写不可：整份归档容易都挤在**同一天**，backtest 按日期去重后样本数
        # 恒为 1，「样本不足」是结构性的（见 docs/backtest_report_hist.md §6.5.0）。
        # 这份 summary 只有 code/name/score(+factors)，几十 KB，让跨日样本真正积累。
        # 文件名带 _summary 后缀，backtest.load_snapshots 认得它，且**同一天以整份快照优先**。
        # 必须同样带 demo 标记：与整份归档同款约定，否则合成数据会污染 IC。
        if arc_cfg.get("summary", True):
            with_f = bool(arc_cfg.get("summary_factors", True))
            brief = []
            for r in scored:
                item = {"code": r["code"], "name": r["name"], "score": round(r["score"], 2)}
                if with_f:
                    item["factors"] = {k: round(v, 2) for k, v in r["factors"].items()}
                    item["penalty"] = round(r["penalty"], 2)
                brief.append(item)
            s_fp = arc / f"{now.strftime('%Y%m%d_%H%M')}_summary.json"
            _dump(s_fp, {
                "kind": "score_summary",
                "updated": now.strftime("%Y-%m-%d %H:%M:%S"),
                "intraday": intraday,
                "macro_score": m,
                "count": len(brief),
                "boards": brief,
                "demo": False,
            })
            print(f"[score] 分数矩阵 summary {len(brief)} 条（含因子={with_f}）"
                  f"-> {s_fp.name}")
    print(f"[score] {len(scored)} boards | macro={m} ({S.macro_zone(m, ga, gn)}) "
          f"| 流动性{liq:.2f} 量价{vp:.2f} 政策{pol:.2f} 情绪{sent:.2f} "
          f"| intraday={intraday} | {now:%Y-%m-%d %H:%M} 北京时间")


# ----------------------------------------------------------------- close
def stage_close(w: dict, meta: dict, rebuild_map: bool = False) -> None:
    """收盘复核：先补齐当日收盘 K 线，再用收盘价重算并归档

    `full_archive=True` 是今天的**唯一一次**归档（权重见 weights.yaml 的
    `archive.mode`）：盘中 30 分钟一跑都只刷新发布数据，不再写整份快照。
    """
    stage_warmup(w, meta, rebuild_map=rebuild_map)
    stage_score(w, meta, full_archive=True, val_full=True)


# ------------------------------------------------------------------- 盘后估值
def stage_val(w: dict | None = None, meta: dict | None = None) -> None:
    """17:10 盘后估值补档：只刷估值，不重跑评分、不归档。

    为什么单独一档：中证/申万/乐咕的 T 日 PE 与交易所两融都在盘后 16:00 之后才发布，
    15:35 的 close 档往往只能拿到 T-1 —— 这正是「估值数据总是差一天」的根因。
    盘后再跑一次 full 档把当日补齐，成本约 30 秒（增量），比等次日划算得多。
    """
    try:
        v = VAL.build(full=True)
        print(f"[val] 盘后估值 {v['updated']}｜10Y={v['bond10_latest']}"
              f"｜行业 {len(v['industries'])}｜情绪 {len(v['sentiment']['items'])}"
              f"｜合成 {v['sentiment']['fg_latest']}")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 盘后估值: {str(e)[:140]}")


# --------------------------------------------------------------- 盘中情绪快刷
def stage_sent(w: dict | None = None, meta: dict | None = None) -> None:
    """盘中情绪轻档：只刷情绪指标，不碰板块快照。

    为什么不直接加密 score：score 要先拉 120 个板块快照（东财 push2），那是
    限流重灾区 —— 每 15 分钟一跑必被封（12-08 就撞到一次 502）。情绪指标走
    腾讯 / 新浪 / 上交所，几秒就回来，所以单独拆一档加密到 15 分钟，
    让恐惧贪婪指数跟着盘中实时走，而评分维持 30 分钟一档。
    """
    try:
        v = VAL.build(full=False)
        print(f"[sent] 情绪快刷 {v['updated']}｜{v['mode']} 档"
              f"｜情绪 {len(v['sentiment']['items'])}｜合成 {v['sentiment']['fg_latest']}")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 情绪快刷: {str(e)[:140]}")


# ------------------------------------------------------------------ main
STAGES = {"warmup": stage_warmup, "score": stage_score, "close": stage_close,
          "val": stage_val, "sent": stage_sent}


def main() -> int:
    ap = argparse.ArgumentParser(description="炒股工作台数据管道")
    ap.add_argument("--stage", required=True, choices=list(STAGES))
    ap.add_argument("--force", action="store_true", help="忽略交易日判断")
    ap.add_argument("--rebuild-map", action="store_true",
                    help="强制重建个股-板块映射表")
    args = ap.parse_args()

    if not args.force and not M.is_trading_day():
        print("非交易日（依据交易日历），跳过")
        return 0

    w, meta = load_cfg()
    if args.stage in ("warmup", "close"):
        STAGES[args.stage](w, meta, rebuild_map=args.rebuild_map)
    else:
        STAGES[args.stage](w, meta)
    return 0


if __name__ == "__main__":
    sys.exit(main())
