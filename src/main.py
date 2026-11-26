"""主入口：从 R2 下载当天收评分析 txt / 事件 docx 与 B 站 Cookie，发布到 B 站专栏。

用法：
    python -u src/main.py                      # 发布当天收评分析 txt
    python -u src/main.py --publish events     # 发布当天事件 docx（转文本后投稿）
    python -u src/main.py --file-key <key>     # 指定 R2 key 发布
"""
import argparse
import os
import sys
from pathlib import Path

import config


def _docx_to_txt(docx_path, txt_path):
    """用 python-docx 将 docx 转成纯文本 txt（保留段落与表格行）。"""
    from docx import Document
    from docx.text.paragraph import Paragraph
    from docx.table import Table

    doc = Document(docx_path)
    lines = []
    try:
        # 按文档元素顺序遍历段落与表格（python-docx>=1.1.0）
        body = doc.element.body
        for child in body.iterchildren():
            tag = child.tag
            if tag.endswith("}p"):
                p = Paragraph(child, doc)
                if p.text.strip():
                    lines.append(p.text.rstrip())
            elif tag.endswith("}tbl"):
                tbl = Table(child, doc)
                for row in tbl.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
    except Exception:  # noqa: BLE001
        # 兜底：仅段落
        for p in doc.paragraphs:
            if p.text.strip():
                lines.append(p.text.rstrip())

    Path(txt_path).write_text("\n".join(lines), encoding="utf-8")
    print(f"  📄 docx 已转文本: {txt_path}（{len(lines)} 行）")
    return str(txt_path)


def main():
    parser = argparse.ArgumentParser(description="收评分析/事件 → B站专栏发布")
    parser.add_argument(
        "--publish", default="txt", choices=["txt", "events"],
        help="发布内容：txt=收评分析（默认），events=事件 docx",
    )
    parser.add_argument("--file-key", default="", help="指定 R2 上的 key（留空则取当天）")
    parser.add_argument("--title", default="", help="文章标题（留空则按模板生成，如「11月25日 收盘复盘」）")
    parser.add_argument("--work-dir", default=str(Path(config.WORKSPACE_ROOT) / "bili_work"), help="工作目录")
    parser.add_argument("--headed", action="store_true", help="使用有头浏览器（调试用）")
    args = parser.parse_args()

    # stdout 实时刷新，避免被强杀时丢失日志
    os.environ.setdefault("PYTHONUNBUFFERED", "1")

    import r2_client

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    # 交易日判断：非交易日（工作日节假日）源项目不生成产物，跳过避免空等后失败。
    # 指定 --file-key（手动验证指定产物）或 FORCE_RUN 时跳过该判断。
    force_run = os.environ.get("FORCE_RUN", "").strip().lower() in ("1", "true", "yes", "on")
    if not args.file_key and not force_run:
        import trading_day
        if not trading_day.is_trading_day():
            print("🗓️ 今天非交易日（东方财富财经早餐不存在），跳过发布。")
            sys.exit(0)

    try:
        # 1. 下载当天产物（txt 或 docx）
        if args.publish == "events":
            docx_path = work_dir / "events.docx"
            if args.file_key:
                events_key = args.file_key
                r2_client.download_file(events_key, str(docx_path))
            else:
                events_key = r2_client.wait_for_file(str(docx_path), key=r2_client.get_today_events_key())
            print(f"  📄 事件文件: {events_key}")
            # docx → txt（再走同一投稿器）
            article_path = work_dir / "events.txt"
            _docx_to_txt(docx_path, article_path)
        else:
            article_path = work_dir / "article.txt"
            if args.file_key:
                article_key = args.file_key
                r2_client.download_file(article_key, str(article_path))
            else:
                article_key = r2_client.wait_for_file(str(article_path))
            print(f"  📄 产物文件: {article_key}")

        # 2. 下载 B 站 Cookie
        print("🍪 下载 B 站 Cookie...")
        cookies_path = work_dir / "cookies.json"
        r2_client.download_file(config.BILI_COOKIES_KEY, str(cookies_path))

        # 3. 调用专栏投稿器
        print("\n🚀 开始发布到 B 站专栏...")
        # 动态导入，避免在未安装 playwright 时启动即报错
        import bilibili_article_uploader as uploader_mod
        from bilibili_article_uploader import main as upload_main

        # 标题：收评分析 →「11月25日 收盘复盘」；事件 →「11月25日 个股异动」
        tmpl = config.EVENTS_TITLE_TMPL if args.publish == "events" else config.ARTICLE_TITLE_TMPL
        title = args.title.strip() or uploader_mod.build_article_title(tmpl)
        print(f"  📝 文章标题: {title}")

        upload_argv = [
            "--work-dir", str(work_dir),
            "--panq-file", str(article_path),
            "--cookies-path", str(cookies_path),
            "--title", title,
        ]
        if args.headed:
            upload_argv.append("--headed")

        upload_main(upload_argv)

    except Exception as e:
        print(f"\n❌ 发布流程失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
