#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站 本地扫码登录助手

复用 pexel-remotion 项目的登录思路：B 站对机房出口 IP 做风控（返回 412），
且不允许第三方域名跨域调用登录接口，所以二维码只能在你自己的浏览器里生成。

本脚本打开真实浏览器 → 扫码登录 → 导出全部 Cookie（含 httpOnly 的 SESSDATA）
→ 保存为本地 JSON 文件（可选直接上传到 R2，供 GitHub Actions 使用）。

用法（在项目根目录执行）：

    # 交互式登录，导出到 ./cookies.json
    python scripts/bili_login.py

    # 登录后直接上传到 R2（需配置 R2 凭据环境变量或 .env）
    python scripts/bili_login.py --upload-r2

    # 指定输出文件
    python scripts/bili_login.py --output cookies.json

可选参数：
    --output PATH        输出 JSON 路径（默认 cookies.json）
    --upload-r2          登录后把 Cookie 上传到 R2（需 R2 凭据）
    --timeout SECONDS    等待扫码的超时时间，默认 300 秒
    --check              只检查本地 Cookie 文件是否有效
"""

import argparse
import json
import os
import sys
import time

# Windows 控制台默认 GBK，直接输出中文/emoji 会抛 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

BILI_LOGIN_URL = "https://passport.bilibili.com/login"
BILI_HOME_URL = "https://www.bilibili.com/"
BILI_NAV_API = "https://api.bilibili.com/x/web-interface/nav"


# --------------------------------------------------------------------------
# R2 上传（可选）
# --------------------------------------------------------------------------

def upload_cookies_to_r2(cookies_path: str) -> None:
    """把 Cookie JSON 上传到 R2（供 GitHub Actions 下载）。"""
    account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
    access_key_id = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_access_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.environ.get("R2_BUCKET_NAME", "ashare").strip()

    if not all([account_id, access_key_id, secret_access_key]):
        raise SystemExit(
            "❌ 未配置 R2 凭据。请设置环境变量 R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / "
            "R2_SECRET_ACCESS_KEY（R2_BUCKET_NAME 可选，默认 ashare）。\n"
            "   或使用 --no-upload-r2 跳过上传。"
        )

    import boto3
    from botocore.config import Config

    endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )

    # key 与 config.BILI_COOKIES_KEY 保持一致（默认 bili_cookies/cookies.json）
    key = os.environ.get("BILI_COOKIES_KEY", "bili_cookies/cookies.json").strip()
    with open(cookies_path, "r", encoding="utf-8") as f:
        data = f.read()
    client.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/json")
    print(f"✅ Cookie 已上传到 R2: {bucket}/{key}")


# --------------------------------------------------------------------------
# 浏览器扫码
# --------------------------------------------------------------------------

def normalize_cookies(raw_cookies: list) -> list:
    """把 Playwright 的 cookie 结构转成平台/CI 使用的格式。"""
    cookies = []
    for c in raw_cookies:
        domain = c.get("domain") or ""
        if "bilibili" not in domain and "biligame" not in domain:
            continue
        if not c.get("name") or c.get("value") in (None, ""):
            continue

        same_site = c.get("sameSite") or "Lax"
        if same_site not in ("Strict", "Lax", "None"):
            same_site = "Lax"

        item = {
            "name": c["name"],
            "value": c["value"],
            "domain": domain,
            "path": c.get("path") or "/",
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
            "sameSite": same_site,
        }

        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            item["expirationDate"] = int(expires)

        cookies.append(item)
    return cookies


def launch_browser(playwright):
    """优先使用本机 Chrome / Edge，退回 Playwright 自带 Chromium。"""
    errors = []
    for kwargs in (
        {"channel": "chrome", "headless": False},
        {"channel": "msedge", "headless": False},
        {"headless": False},
    ):
        try:
            return playwright.chromium.launch(**kwargs)
        except Exception as exc:
            errors.append(f"{kwargs.get('channel', 'chromium')}: {exc}")

    raise SystemExit(
        "❌ 无法启动浏览器。请确认已安装 Chrome/Edge，或执行：\n"
        "   python -m playwright install chromium\n"
        "   详情：\n   " + "\n   ".join(errors)
    )


def wait_for_login(context, timeout: int) -> list:
    """等待用户扫码，直到出现 SESSDATA + DedeUserID。"""
    deadline = time.time() + timeout
    last_hint = 0.0

    while time.time() < deadline:
        raw = context.cookies()
        names = {c["name"] for c in raw}

        if "SESSDATA" in names and "DedeUserID" in names:
            time.sleep(1.5)
            return context.cookies()

        now = time.time()
        if now - last_hint > 15:
            remaining = int(deadline - now)
            print(f"⏳ 等待扫码…（剩余 {remaining}s）")
            last_hint = now

        time.sleep(1)

    raise SystemExit("⌛ 等待超时，未检测到登录成功。请重新运行脚本后尽快扫码。")


def fetch_bili_profile(page) -> dict:
    """借用已登录的页面读取 B站 用户信息，便于确认登录的是哪个账号。"""
    try:
        data = page.evaluate(
            "async () => {"
            f"  const r = await fetch('{BILI_NAV_API}', {{ credentials: 'include' }});"
            "  return await r.json();"
            "}"
        )
        if isinstance(data, dict) and data.get("code") == 0:
            return data.get("data") or {}
    except Exception:
        pass
    return {}


def run_browser_login(timeout: int) -> list:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit(
            "❌ 未安装 Playwright。请先执行：\n"
            "   pip install playwright\n"
            "   python -m playwright install chromium"
        )

    print("🌐 正在启动浏览器，请稍候…")
    with sync_playwright() as playwright:
        browser = launch_browser(playwright)
        context = browser.new_context(
            viewport={"width": 1280, "height": 860},
            locale="zh-CN",
        )
        page = context.new_page()

        try:
            page.goto(BILI_LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            print("\n📱 请在弹出的浏览器窗口中用 B站 App 扫码，并在手机上点击确认。")
            print("   （登录成功后窗口会自动关闭）\n")

            raw_cookies = wait_for_login(context, timeout)

            profile = fetch_bili_profile(page)
            uname = profile.get("uname")
            if uname:
                print(f"✅ B站 登录成功：{uname}（UID {profile.get('mid')}）")
            else:
                print("✅ B站 登录成功（已获取登录 Cookie）")

            cookies = normalize_cookies(raw_cookies)
            if not any(c["name"] == "SESSDATA" for c in cookies):
                raise SystemExit("❌ 未获取到 SESSDATA，登录可能未完成，请重试。")

            print(f"🍪 已导出 {len(cookies)} 个 B站 Cookie")
            return cookies
        finally:
            context.close()
            browser.close()


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def save_cookies_local(cookies: list, output_path: str) -> None:
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(cookies, f, ensure_ascii=False, indent=2)
    print(f"💾 Cookie 已保存到: {output_path}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="B站 本地扫码登录助手（自动抓取 Cookie 并保存）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--output", default="cookies.json", help="输出 JSON 路径（默认 cookies.json）")
    parser.add_argument("--upload-r2", action="store_true", help="登录后把 Cookie 上传到 R2")
    parser.add_argument("--no-upload-r2", dest="upload_r2", action="store_false", help="跳过 R2 上传")
    parser.add_argument("--timeout", type=int, default=300, help="等待扫码的超时秒数（默认 300）")
    parser.add_argument("--check", action="store_true", help="只检查本地 Cookie 文件是否有效")
    args = parser.parse_args()

    # --check 模式：验证本地 Cookie
    if args.check:
        if not os.path.exists(args.output):
            raise SystemExit(f"❌ Cookie 文件不存在: {args.output}")
        with open(args.output, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        sessdata = any(c["name"] == "SESSDATA" for c in cookies)
        bili_jct = any(c["name"] == "bili_jct" for c in cookies)
        if sessdata and bili_jct:
            print(f"✅ 本地 Cookie 有效（SESSDATA=✓, bili_jct=✓），共 {len(cookies)} 个 Cookie")
        else:
            print(f"⚠️ 本地 Cookie 可能不完整（SESSDATA={sessdata}, bili_jct={bili_jct}），建议重新登录")
        return 0

    # --upload-r2 且本地已有 Cookie：直接上传，不重新扫码
    if args.upload_r2 and os.path.exists(args.output):
        print(f"📥 本地已存在 Cookie 文件: {args.output}，直接上传到 R2（跳过扫码）")
        upload_cookies_to_r2(args.output)
        print("\n🎉 完成！Cookie 已上传到 R2，GitHub Actions 可直接使用。")
        return 0

    # 扫码 + 导出 Cookie
    cookies = run_browser_login(args.timeout)

    # 保存本地
    save_cookies_local(cookies, args.output)

    # 可选上传 R2
    if args.upload_r2:
        upload_cookies_to_r2(args.output)
    else:
        print("\nℹ️ 未指定 --upload-r2，Cookie 仅保存到本地。")
        print("   如需上传到 R2（供 GitHub Actions 使用），加 --upload-r2 重新运行，")
        print("   或手动把 " + args.output + " 上传到 R2 的 bili_cookies/cookies.json。")

    print("\n🎉 完成！")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n⚠️ 已取消。")
        sys.exit(130)
