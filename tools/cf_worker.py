#!/usr/bin/env python3
"""用 Cloudflare API 部署/更新 biga-cron Worker（无需打开控制台）。

为什么不用浏览器：Cloudflare 控制台要登录态，API 只要有 Token 就能把
「代码 + Secret + Cron」三件事一次做完，而且每一步都能验证返回值。

用法:
    export CF_TOKEN=...          # Workers Scripts:Edit
    export GH_TOKEN=...          # GitHub fine-grained PAT，仅 Actions:Read and write
    python tools/cf_worker.py                 # 部署 + 设 Secret + 设 Cron + 校验
    python tools/cf_worker.py --check         # 只查询现状，不改动
    python tools/cf_worker.py --no-cron       # 不改 cron（改代码时用）

前置：Cloudflare 账号 ID 已写死在 ACCOUNT，脚本名 biga-cron。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import secrets
import sys
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
CODE = ROOT / "tools" / "cf_worker.mjs"
ACCOUNT = "2db01c15478df21d29db83b0d8d3996f"
SCRIPT = "biga-cron"
CRON = "*/10 1-7 * * 1-5"      # UTC 01:00-07:50 = 北京 09:00-15:50，工作日每 10 分钟
API = "https://api.cloudflare.com/client/v4"

OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(tok: str, method: str, path: str, body: bytes | None = None,
         ctype: str | None = None) -> dict:
    req = urllib.request.Request(API + path, data=body, method=method)
    req.add_header("Authorization", f"Bearer {tok}")
    req.add_header("Accept", "application/json")
    if ctype:
        req.add_header("Content-Type", ctype)
    try:
        with OP.open(req, timeout=120) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:800]
        raise SystemExit(f"[{method} {path}] HTTP {e.code}\n{detail}")


def upload(tok: str) -> None:
    """multipart 上传 ES module Worker：metadata 段 + 代码段。"""
    src = CODE.read_bytes()
    boundary = "----biga" + uuid.uuid4().hex
    meta = json.dumps({
        "main_module": "cf_worker.mjs",
        "compatibility_date": "2026-01-01",
    }).encode()

    def part(name: str, filename: str | None, ctype: str, data: bytes) -> bytes:
        head = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
        if filename:
            head += f'; filename="{filename}"'
        head += f"\r\nContent-Type: {ctype}\r\n\r\n"
        return head.encode() + data + b"\r\n"

    body = (part("metadata", None, "application/json", meta)
            + part("cf_worker.mjs", "cf_worker.mjs",
                   "application/javascript+module", src)
            + f"--{boundary}--\r\n".encode())
    r = call(tok, "PUT", f"/accounts/{ACCOUNT}/workers/scripts/{SCRIPT}", body,
             f"multipart/form-data; boundary={boundary}")
    if not r.get("success"):
        raise SystemExit(f"上传失败: {json.dumps(r, ensure_ascii=False)[:600]}")
    print(f"✓ 代码已上传 ({len(src)} B)")


def put_secret(tok: str, name: str, value: str) -> None:
    body = json.dumps({"name": name, "text": value, "type": "secret_text"}).encode()
    r = call(tok, "PUT",
             f"/accounts/{ACCOUNT}/workers/scripts/{SCRIPT}/secrets", body,
             "application/json")
    if not r.get("success"):
        raise SystemExit(f"Secret 失败: {json.dumps(r, ensure_ascii=False)[:600]}")
    print(f"✓ Secret {name} 已设置")


def put_cron(tok: str) -> None:
    body = json.dumps([{"cron": CRON}]).encode()
    r = call(tok, "PUT",
             f"/accounts/{ACCOUNT}/workers/scripts/{SCRIPT}/schedules", body,
             "application/json")
    if not r.get("success"):
        raise SystemExit(f"Cron 失败: {json.dumps(r, ensure_ascii=False)[:600]}")
    print(f"✓ Cron 已设为 {CRON}")


def check(tok: str) -> None:
    s = call(tok, "GET",
             f"/accounts/{ACCOUNT}/workers/scripts/{SCRIPT}/schedules")
    crons = [x.get("cron") for x in (s.get("result") or {}).get("schedules", [])]
    print(f"  cron: {crons or '（空）'}")
    sec = call(tok, "GET",
               f"/accounts/{ACCOUNT}/workers/scripts/{SCRIPT}/secrets")
    names = [x.get("name") for x in (sec.get("result") or [])]
    print(f"  secrets: {names or '（空）'}")
    sub = call(tok, "GET",
               f"/accounts/{ACCOUNT}/workers/subdomain")
    sd = (sub.get("result") or {}).get("subdomain")
    if sd:
        print(f"  手动触发: https://{SCRIPT}.{sd}.workers.dev/?stage=score")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只查询，不部署")
    ap.add_argument("--no-cron", action="store_true", help="不改 cron")
    args = ap.parse_args()

    tok = os.environ.get("CF_TOKEN", "").strip()
    if not tok:
        raise SystemExit("缺 CF_TOKEN 环境变量")

    if args.check:
        check(tok)
        return 0

    upload(tok)
    gh = os.environ.get("GH_TOKEN", "").strip()
    if gh:
        put_secret(tok, "GH_TOKEN", gh)
    else:
        print("! 未提供 GH_TOKEN，跳过 Secret（Worker 调用 GitHub 会 401）")
    if not args.no_cron:
        put_cron(tok)
    check(tok)
    return 0


if __name__ == "__main__":
    sys.exit(main())
