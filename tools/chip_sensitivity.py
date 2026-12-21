#!/usr/bin/env python3
"""筹码分布参数敏感性检验

对两个指数分别用「换手率代理 k = 1% / 2% / 3%」×「窗口 250 / 500」
重算末日快照，输出获利盘、加权平均成本、主峰。用来判断哪些结论
对参数不敏感、可以写进文案；敏感的就只能当参考或标注区间。

用法：python tools/chip_sensitivity.py
"""
from __future__ import annotations

import pathlib
import sys

import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pipeline"))
import chipdist  # noqa: E402

KS = (0.01, 0.02, 0.03)
WINDOWS = (250, 500)
IDX = [("sh000001", "上证指数", "index_sh.parquet"),
       ("sh000300", "沪深300", "index_hs300.parquet")]


def main():
    for code, name, fn in IDX:
        fp = ROOT / "web" / "data" / fn
        if not fp.exists():
            print(f"! 缺少 {fn}，跳过 {name}")
            continue
        df = pd.read_parquet(fp).copy().reset_index(drop=True)
        df["high"] = pd.to_numeric(df["high"], errors="coerce")
        df["low"] = pd.to_numeric(df["low"], errors="coerce")
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df["_atr"] = chipdist._atr(df)
        n = len(df)
        print(f"\n== {name} {code}  末日 {str(df['date'].iloc[-1])[:10]} 收盘 {float(df['close'].iat[-1]):.2f} ==")
        print(f"{'口径':<22}{'获利盘%':>9}{'加权平均成本':>12}{'主峰':>10}{'90%区间':>22}")
        for k in KS:
            tr, mode, _ = chipdist._tr_series(df.drop(columns=["turnover"]), code, k)
            for wd in WINDOWS:
                sv = chipdist._snapshot(df, tr, code, wd, start_override=max(0, n - 1 - wd))
                mm = sv["metrics"]
                st = sv["states"][n - 1]
                pk = chipdist._peaks(st["w"], sv["centers"], st["close"], st["atr"])
                tag = f"代理 k={k*100:.0f}% 窗口 {wd}"
                print(f"{tag:<22}{mm['profit_ratio']:>9.1f}{mm['avg_cost']:>12.1f}"
                      f"{(pk[0]['price'] if pk else float('nan')):>10.0f}"
                      f"{mm['lo90']:>10.0f}~{mm['hi90']:<10.0f}")
        # 参考：真实换手率口径（若数据带 turnover）
        if "turnover" in df.columns:
            tr, mode, _ = chipdist._tr_series(df, code)
            for wd in WINDOWS:
                sv = chipdist._snapshot(df, tr, code, wd, start_override=max(0, n - 1 - wd))
                mm = sv["metrics"]
                st = sv["states"][n - 1]
                pk = chipdist._peaks(st["w"], sv["centers"], st["close"], st["atr"])
                tag = f"实际 turnover 窗口 {wd}"
                print(f"{tag:<22}{mm['profit_ratio']:>9.1f}{mm['avg_cost']:>12.1f}"
                      f"{(pk[0]['price'] if pk else float('nan')):>10.0f}"
                      f"{mm['lo90']:>10.0f}~{mm['hi90']:<10.0f}")


if __name__ == "__main__":
    main()
