"""Cloudflare R2 客户端（boto3 / S3 兼容，path-style）。

从 analyz_shpan 上传的产物桶中下载当天收评分析 txt / 事件 docx 与 B 站 Cookie。
"""
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import config


def get_client():
    return boto3.client(
        "s3",
        endpoint_url=config.R2_ENDPOINT_URL,
        aws_access_key_id=config.R2_ACCESS_KEY_ID,
        aws_secret_access_key=config.R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(signature_version="s3v4", retries={"max_attempts": 3}),
    )


def download_file(key: str, local_path: str) -> None:
    """从 R2 下载 key 到本地。"""
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    client = get_client()
    client.download_file(config.R2_BUCKET_NAME, key, local_path)
    print(f"[R2] 下载成功: {key} -> {local_path}")


def list_files() -> list:
    """列举 R2 上所有产物 txt 文件的 key（按日期升序）。

    匹配 `shpan/<YYYYMMDD>_analyz_shpan.txt`，返回排序后的 key 列表。
    """
    client = get_client()
    keys = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=config.R2_BUCKET_NAME, Prefix=config.R2_PREFIX):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(config.FILENAME_PATTERN):
                keys.append(key)
    # 按文件名中的日期排序（YYYYMMDD 在文件名开头，字典序即日期序）
    keys.sort()
    return keys


def get_today_key() -> str:
    """返回今天（北京时间）的产物 R2 key。

    形如 `shpan/<YYYYMMDD>_analyz_shpan.txt`。
    """
    tz = ZoneInfo("Asia/Shanghai")
    today = datetime.now(tz).strftime("%Y%m%d")
    return f"{config.R2_PREFIX}{today}{config.FILENAME_PATTERN}"


def get_today_events_key() -> str:
    """返回今天（北京时间）的事件 docx R2 key。

    形如 `events/<YYYYMMDD>_events.docx`。
    """
    tz = ZoneInfo("Asia/Shanghai")
    today = datetime.now(tz).strftime("%Y%m%d")
    return f"{config.EVENTS_R2_PREFIX}{config.EVENTS_FILENAME_TMPL.format(date8=today)}"


def file_exists(key: str) -> bool:
    """判断 R2 上是否存在指定 key。"""
    client = get_client()
    try:
        client.head_object(Bucket=config.R2_BUCKET_NAME, Key=key)
        return True
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def wait_for_file(
    local_path: str,
    key: str | None = None,
    timeout: int | None = None,
    interval: int | None = None,
) -> str:
    """等待产物出现后下载，返回其 R2 key。

    默认目标为「今天」的产物（`shpan/<YYYYMMDD>_analyz_shpan.txt`）；
    若尚未上传，则每 `interval` 秒检测一次，直到出现或超过 `timeout` 秒后抛出异常。

    参数：
        key:      目标 R2 key；为空则用今天日期的 key。
        timeout:  最长等待秒数（默认 config.WAIT_TIMEOUT）。
        interval: 轮询间隔秒数（默认 config.POLL_INTERVAL）。
    """
    timeout = timeout if timeout is not None else config.WAIT_TIMEOUT
    interval = interval if interval is not None else config.POLL_INTERVAL
    key = key or get_today_key()

    print(f"📥 目标产物: {key}")
    start = time.time()
    attempt = 0
    while True:
        attempt += 1
        if file_exists(key):
            elapsed = time.time() - start
            if attempt > 1:
                print(f"  ✅ 第 {attempt} 次检测发现目标文档（已等待 {int(elapsed)}s）: {key}")
            download_file(key, local_path)
            return key

        elapsed = time.time() - start
        remaining = timeout - elapsed
        if remaining <= 0:
            raise RuntimeError(
                f"等待产物超时：{timeout}s 内未检测到 {key}，终止运行"
            )
        if attempt == 1:
            print(f"  ⏳ 尚未检测到 {key}，每 {interval}s 检测一次，最长等待 {timeout}s ...")
        else:
            print(f"  ⏳ 第 {attempt} 次检测仍无 {key}（已等待 {int(elapsed)}s，剩余 {int(remaining)}s）")
        time.sleep(min(interval, remaining))
