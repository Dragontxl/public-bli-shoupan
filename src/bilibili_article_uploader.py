"""B站（哔哩哔哩）专栏文章无头投稿脚本

复用 pexel-remotion 项目的登录/Cookie 方案：B 站 Cookie（含 SESSDATA、bili_jct）
由本地扫码脚本导出并存入 R2，本脚本在 CI 中从 R2 下载 Cookie，用 Playwright
无头浏览器打开专栏投稿页，自动填写标题、正文、AI 声明并发布。

投稿页面：https://member.bilibili.com/platform/upload/text/new-edit

⚠️ 页面结构（2026-11 实测）：
- 正文编辑器是 TipTap/ProseMirror，位于 read-editor iframe 内：
  - 标题：iframe 内 textarea.title-input__inner（placeholder「请输入标题」）
  - 正文：iframe 内 div.tiptap.ProseMirror[contenteditable="true"]
  - AI 声明：iframe 内「发布设置」面板中的 AI辅助创作声明 checkbox
  - 发布/保存为草稿按钮：iframe 底部 button.vui_button
- 新编辑器已移除「分类」「标签」字段（仅保留「话题」「文集」），故分类/标签步骤已废弃。

流程：
1. 从 R2 下载最新盘前纪要 txt 与 B 站 Cookie
2. 解析 txt：标题按模板生成（如「11月25日收盘复盘」），全文转富文本 HTML
3. 启动无头浏览器，注入 Cookie，打开专栏投稿页
4. 切换进 read-editor iframe
5. 填写标题、正文（TipTap 粘贴 HTML）、AI 创作声明
6. 点击发布，等待文章创建成功，从接口响应/创作中心接口获取文章 cvid
7. 输出发布结果

用法（CI 调用）：
    python -m src.bilibili_article_uploader \
        --work-dir ./bili_work \
        --panq-file ./panq.txt \
        --cookies-path ./cookies.json
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import config


# ── 标题生成 ────────────────────────────────────────────────────────────

def build_article_title(tmpl: str = None, now: datetime = None) -> str:
    """按模板生成文章标题，例如「11月25日 收盘复盘」。

    模板中的 {y}/{m}/{d} 分别替换为当前北京时间的年/月/日；
    月日不带前导零，故 11 月 25 日 → 「11月25日 收盘复盘」。
    """
    tmpl = tmpl or config.ARTICLE_TITLE_TMPL
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    return tmpl.format(y=now.year, m=now.month, d=now.day)


# ── txt → 富文本 HTML ──────────────────────────────────────────────────

def parse_panq_file(txt_path: str, title: str) -> tuple[str, str]:
    """解析收评分析 txt，返回 (标题, 正文HTML)。

    标题由调用方按模板生成（如「11月25日 收盘复盘」），不取自 txt 内容；
    txt 全文（含首行）均作为正文转 HTML：
    - 章节标题（如「一、大势与宏观」）→ <h3>
    - 列表项（- 开头）→ <p>• ...</p>
    - 普通段落 → <p>
    - 空行跳过（用于分段）
    """
    with open(txt_path, "r", encoding="utf-8") as f:
        content = f.read()

    lines = content.splitlines()
    # 去掉首部可能的空行
    while lines and not lines[0].strip():
        lines.pop(0)

    # 标题过长截断（B 站标题建议 30 字以内，最多 40 字）
    if len(title) > 40:
        title = title[:40]

    html_parts = []
    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        # 章节标题：一、二、三... / 1. 2. 3.
        if re.match(r"^[一二三四五六七八九十]+、", stripped) or re.match(r"^\d+\.\s*\S", stripped) and len(stripped) < 30:
            html_parts.append(f"<h3>{_escape(stripped)}</h3>")
        # 列表项
        elif stripped.startswith("- ") or stripped.startswith("• "):
            html_parts.append(f"<p>• {_escape(stripped.lstrip('-• ').strip())}</p>")
        # 表格分隔行跳过（tab 分隔的表头分隔）
        elif re.match(r"^[-:|\s]+$", stripped):
            continue
        # 普通段落
        else:
            html_parts.append(f"<p>{_escape(stripped)}</p>")

    body_html = "\n".join(html_parts)
    return title, body_html


def _escape(text: str) -> str:
    """简单 HTML 转义，避免正文里的尖括号破坏结构。"""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ── Playwright 专栏投稿 ─────────────────────────────────────────────────

class BilibiliArticleUploader:
    """B站专栏文章无头投稿器（Playwright 实现）

    适配新版专栏编辑器：TipTap/ProseMirror，位于 read-editor iframe 内。
    """

    # TipTap 编辑器选择器（iframe 内）
    EDITOR_SEL = 'div.tiptap.ProseMirror[contenteditable="true"]'
    TITLE_SEL = "textarea.title-input__inner"

    def __init__(
        self,
        title: str,
        content_html: str,
        tags: list,
        cookies_path: str,
        category_id: str = "",
        ai_declaration: bool = True,
        work_dir: str = "./bili_work",
        headless: bool = True,
    ):
        self.title = title
        self.content_html = content_html
        self.tags = tags
        self.cookies_path = cookies_path
        self.category_id = category_id or config.ARTICLE_CATEGORY_ID
        self.ai_declaration = ai_declaration
        self.work_dir = work_dir
        self.headless = headless
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.frame = None  # read-editor iframe
        self.article_cvid = None
        self._submit_api_responses = []

    def run(self):
        """执行投稿，返回 (cvid, url) 或 (None, None)"""
        self._launch()
        try:
            self._inject_cookies(self.cookies_path)
            self._navigate()
            self._check_login()
            self._close_notification()
            self._switch_to_editor_frame()
            self._fill_title()
            self._fill_content()
            self._handle_markdown_prompt()
            # 新版编辑器已移除「分类」「标签」，保留调用以兼容（内部为 no-op 提示）
            self._select_category()
            self._fill_tags()
            if self.ai_declaration:
                self._select_ai_declaration()
            self._submit()
            cvid = self._wait_for_cvid()
            url = f"https://www.bilibili.com/read/cv{cvid}" if cvid else None
            return cvid, url
        finally:
            self._close()

    # ---- 截图 ----
    def _take_screenshot(self, name, full_page=False):
        try:
            os.makedirs(self.work_dir, exist_ok=True)
            path = os.path.join(self.work_dir, f"{name}.png")
            self.page.screenshot(path=path, full_page=full_page)
            print(f"  📸 截图已保存: {path}")
        except Exception as e:
            print(f"  ⚠️ 截图失败: {e}")

    # ---- 启动浏览器 ----
    def _launch(self):
        from playwright.sync_api import sync_playwright

        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(
            headless=self.headless,
            args=[
                "--no-sandbox",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--start-maximized",
                "--disable-background-networking",
                "--disable-popup-blocking",
            ],
        )
        self.context = self.browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            permissions=["clipboard-read", "clipboard-write"],
        )
        self.page = self.context.new_page()
        # 反检测：隐藏 navigator.webdriver
        self.page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        # 监听投稿接口响应，直接拿文章 cvid（page 会捕获 iframe 内的响应）
        self.page.on("response", self._on_submit_response)
        print("  🚀 浏览器已启动")

    def _on_submit_response(self, response):
        """记录专栏投稿接口响应"""
        try:
            url = response.url
            # 专栏投稿接口可能包含 /x/article/ 或 /platform/upload/text
            if "/x/article/" in url and ("add" in url or "create" in url or "publish" in url):
                self._submit_api_responses.append(response)
                print(f"  📡 捕获专栏投稿接口响应: {response.status} {url[:100]}")
            elif "/platform/upload/text" in url and response.request.method == "POST":
                self._submit_api_responses.append(response)
                print(f"  📡 捕获专栏投稿接口响应: {response.status} {url[:100]}")
            # 实测：新版编辑器发布走动态 opus 接口，dyn_rid 即文章 cvid
            elif "/x/dynamic/feed/create/opus" in url and response.request.method == "POST":
                self._submit_api_responses.append(response)
                print(f"  📡 捕获专栏投稿接口响应（opus）: {response.status} {url[:80]}")
        except Exception:
            pass

    # ---- Cookie 注入 ----
    def _inject_cookies(self, cookies_json_path):
        """从 JSON 文件注入 Cookie"""
        with open(cookies_json_path, "r", encoding="utf-8") as f:
            cookies = json.load(f)

        playwright_cookies = []
        for c in cookies:
            cookie = {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ".bilibili.com"),
                "path": c.get("path", "/"),
                "secure": c.get("secure", True),
            }
            same_site = c.get("sameSite", "Lax")
            if same_site in ("Strict", "Lax", "None"):
                cookie["sameSite"] = same_site
            else:
                cookie["sameSite"] = "Lax"
            playwright_cookies.append(cookie)

        self.context.add_cookies(playwright_cookies)
        sessdata = any(c["name"] == "SESSDATA" for c in playwright_cookies)
        bili_jct = any(c["name"] == "bili_jct" for c in playwright_cookies)
        print(f"  🍪 已注入 {len(playwright_cookies)} 个 Cookie (SESSDATA={sessdata}, bili_jct={bili_jct})")

    # ---- 导航 ----
    def _navigate(self):
        self.page.goto(config.BILI_ARTICLE_UPLOAD_URL, wait_until="domcontentloaded", timeout=config.BROWSER_TIMEOUT_MS)
        time.sleep(3)
        print(f"  🌐 已打开专栏投稿页: {self.page.url}")
        self._take_screenshot("01_navigate", full_page=True)

    def _check_login(self):
        """登录态检测：若跳转到登录页则失败"""
        url = self.page.url
        if "passport.bilibili.com/login" in url or "passport.bilibili.com/sso" in url:
            raise RuntimeError(f"登录态失效，页面被重定向到登录页: {url}")
        login_form = self.page.query_selector("input[type='password']")
        if login_form:
            raise RuntimeError("登录态失效，页面出现登录表单")
        print("  ✅ 登录态正常")
        self._take_screenshot("02_login_check", full_page=True)

    def _close_notification(self):
        """关闭通知弹窗（若有）"""
        self._take_screenshot("03_before_close_notification")
        selectors = [
            'button:has-text("知道了")',
            'button:has-text("暂不设置")',
            '.close-btn',
            '[class*="close"]',
        ]
        for sel in selectors:
            try:
                el = self.page.query_selector(sel)
                if el and el.is_visible():
                    el.click(timeout=2000)
                    print("  🔕 已关闭通知弹窗")
                    time.sleep(1)
                    self._take_screenshot("03_after_close_notification")
                    return
            except Exception:
                continue
        self._take_screenshot("03_after_close_notification_none")

    # ---- 进入编辑器 iframe ----
    def _switch_to_editor_frame(self):
        """找到并进入 read-editor iframe，等待编辑器就绪。

        SPA 编辑器挂载偶发延迟：首次未找到则重载页面重试一次，并打印当前
        frame 列表便于诊断。
        """
        print("  🔍 查找 read-editor iframe...")
        for attempt in (1, 2):
            if attempt == 2:
                print("  🔄 重新加载投稿页后重试...")
                self.page.reload(wait_until="domcontentloaded", timeout=config.BROWSER_TIMEOUT_MS)
                time.sleep(3)
            deadline = time.time() + 40
            while time.time() < deadline:
                for fr in self.page.frames:
                    if "read-editor" in fr.url:
                        self.frame = fr
                        # 等待编辑器真正渲染
                        try:
                            self.frame.wait_for_selector(
                                self.EDITOR_SEL, timeout=15000, state="attached"
                            )
                            self.frame.wait_for_timeout(1500)
                            print(f"  ✅ 已进入编辑器 iframe（第{attempt}次）: {fr.url[:80]}")
                            self._take_screenshot("03b_editor_frame", full_page=True)
                            return
                        except Exception:
                            time.sleep(1)
            print(f"  ⚠️ 第 {attempt} 次未找到 read-editor iframe，当前 frame 列表：")
            for fr in self.page.frames:
                print(f"    - {fr.url[:120]}")
        raise RuntimeError("未找到专栏编辑器 iframe（read-editor）")

    # ---- 填写标题 ----
    def _fill_title(self):
        """填写标题（iframe 内 textarea.title-input__inner）"""
        print(f"  ✏️ 填写标题: {self.title}")
        self._take_screenshot("04_before_fill_title", full_page=True)
        for attempt in range(5):
            try:
                title_input = self.frame.locator(self.TITLE_SEL)
                title_input.wait_for(state="visible", timeout=5000)
                title_input.fill(self.title)
                # 触发 input/change 事件（框架受控组件）
                self.frame.evaluate("""() => {
                    const el = document.querySelector('textarea.title-input__inner');
                    if (el) {
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }""")
                self.frame.wait_for_timeout(300)
                actual = title_input.input_value()
                if actual != self.title:
                    print(f"  ⚠️ 标题校验不符: 实际「{actual[:30]}」")
                print(f"  ✅ 标题已填写: {self.title[:40]}")
                self._take_screenshot("04_after_fill_title", full_page=True)
                return
            except Exception as e:
                if attempt < 4:
                    time.sleep(2)
                    continue
                raise

    # ---- 填写正文（TipTap/ProseMirror） ----
    def _fill_content(self):
        """填写正文：向 TipTap/ProseMirror 粘贴 HTML（模拟剪贴板 paste 事件）"""
        print(f"  📝 填写正文（{len(self.content_html)} 字符）...")
        self._take_screenshot("05_before_fill_content", full_page=True)

        for attempt in range(3):
            try:
                editor = self.frame.locator(self.EDITOR_SEL)
                editor.wait_for(state="visible", timeout=5000)
                editor.click()
                self.frame.wait_for_timeout(300)

                result = self.frame.evaluate("""(html) => {
                    const el = document.querySelector('div.tiptap.ProseMirror[contenteditable="true"]');
                    if (!el) return 'NO_EDITOR';
                    el.focus();
                    const dt = new DataTransfer();
                    dt.setData('text/html', html);
                    // text/plain 去掉编号/项目符号/加粗/标题等 Markdown 标记，
                    // 避免 B站把已排版的富文本误判为 Markdown 弹窗（该弹窗会阻塞发布）。
                    const plain = html.replace(/<[^>]+>/g, '\\n')
                        .replace(/^\\s*\\d+\\.\\s+/gm, '')
                        .replace(/^\\s*[-•*]\\s+/gm, '')
                        .replace(/\\*\\*([^*]+)\\*\\*/g, '$1')
                        .replace(/^#{1,6}\\s*/gm, '');
                    dt.setData('text/plain', plain);
                    el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
                    return 'DISPATCHED';
                }""", self.content_html)
                print(f"  📋 正文粘贴结果: {result}")
                self.frame.wait_for_timeout(1200)

                # 验证写入
                body_text = self.frame.evaluate("""() => {
                    const el = document.querySelector('div.tiptap.ProseMirror[contenteditable="true"]');
                    return el ? (el.innerText || '') : '';
                }""")
                plain = re.sub(r"<[^>]+>", " ", self.content_html)
                plain = re.sub(r"\s+", "", plain)
                got = re.sub(r"\s+", "", body_text or "")
                if plain[:20] and plain[:20] in got:
                    print(f"  ✅ 正文已填写（{len(self.content_html)} 字符）")
                    self._take_screenshot("05_after_fill_content", full_page=True)
                    return
                print(f"  ⚠️ 正文校验未完全匹配，尝试重填（got={got[:30]}...）")
                if attempt < 2:
                    time.sleep(2)
                    continue
            except Exception as e:
                print(f"  ⚠️ 正文填写异常: {e}")
                if attempt < 2:
                    time.sleep(2)
                    continue
        print("  ⚠️ 正文填写完成（未严格校验通过，继续发布流程）")

    # ---- 工具：触发 click，绕过被其他元素遮挡的 pointer-events 拦截 ----
    def _js_click_in_scope(self, selector, timeout=5000):
        """在 iframe 内查找选择器并点击；找不到再到顶层页面。返回是否成功点击。

        B站编辑器的标题 <textarea class="title-input__inner"> 会拦截某些按钮的
        pointer-events（点击被它遮挡），Playwright 物理点击会因此失败。这里先尝试
        正常点击（受信事件，能触发 Vue @click），若被遮挡则回退为 element.click()
        派发 click 事件绕过命中检测。返回是否点击成功。
        """
        for scope in (self.frame, self.page):
            if scope is None:
                continue
            try:
                loc = scope.locator(selector)
                if loc.count() > 0 and loc.first.is_visible():
                    try:
                        loc.first.click(timeout=timeout)
                    except Exception:  # noqa: BLE001
                        # 被遮挡/拦截时用 JS 直接触发
                        loc.first.evaluate("el => el.click()")
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ---- 工具：检查编辑器正文是否非空 ----
    def _editor_has_content(self):
        try:
            t = self.frame.evaluate("""() => {
                const el = document.querySelector('div.tiptap.ProseMirror[contenteditable="true"]');
                return el ? (el.innerText || '').trim() : '';
            }""")
            return bool(t)
        except Exception:  # noqa: BLE001
            return False

    # ---- 工具：正文被清空后以纯文本重新粘贴兜底 ----
    def _fill_content_as_plain(self):
        """正文为空时的兜底：以纯文本重新粘贴（去掉 Markdown 标记避免再次误判）。"""
        plain_text = re.sub(r"<[^>]+>", "\n", self.content_html)
        plain_text = re.sub(r"\n{3,}", "\n\n", plain_text).strip()
        # 去掉行首编号/项目符号、加粗、标题标记，避免 B站再次误判为 Markdown
        plain_text = re.sub(r"^\s*\d+\.\s*", "", plain_text, flags=re.M)
        plain_text = re.sub(r"^\s*[-•*]\s*", "", plain_text, flags=re.M)
        plain_text = re.sub(r"\*\*([^*]+)\*\*", r"\1", plain_text)
        plain_text = re.sub(r"^#{1,6}\s*", "", plain_text, flags=re.M)
        try:
            self.frame.evaluate("""(text) => {
                const el = document.querySelector('div.tiptap.ProseMirror[contenteditable="true"]');
                if (!el) return;
                el.innerHTML = '';
                el.focus();
                const dt = new DataTransfer();
                dt.setData('text/plain', text);
                el.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
            }""", plain_text)
            self.frame.wait_for_timeout(1200)
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠️ 纯文本兜底粘贴异常: {e}")
        ok = self._editor_has_content()
        print(f"  {'✅' if ok else '⚠️'} 纯文本兜底粘贴完成，正文非空={ok}")

    # ---- 处理 Markdown 检测弹窗 ----
    def _markdown_popup_visible(self):
        """检测「检测到 Markdown 语法」弹窗是否可见。"""
        try:
            popup = self.frame.locator("text=检测到 Markdown 语法")
            if popup.count() == 0 or not popup.first.is_visible():
                popup = self.page.locator("text=检测到 Markdown 语法")
            return popup.count() > 0 and popup.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def _handle_markdown_prompt(self):
        """处理「检测到 Markdown 语法」弹窗。

        正文为已排版好的富文本（章节标题/编号已转成 <h3>/<p>），并非真正的 Markdown；
        B站会误判并弹窗，未处理时发布按钮保持 disabled。实测点击「转换文本样式」会把
        富文本当作 Markdown 重新解析导致正文被清空，故优先以「取消转换」/关闭 保留正文；
        实在无法关闭再走「转换文本样式」，正文仍为空则以纯文本重新粘贴兜底。
        所有按钮用 JS click 触发，绕过被标题 textarea 遮挡的 pointer-events 拦截。
        """
        try:
            if not self._markdown_popup_visible():
                return
            print("  📑 检测到 Markdown 语法弹窗，处理中...")
            # 优先「取消转换」：保留已排版的富文本正文
            if self._js_click_in_scope("text=取消转换"):
                print("  ⚠️ 已点击「取消转换」")
                self.frame.wait_for_timeout(1200)
                if self._editor_has_content() and not self._markdown_popup_visible():
                    self._take_screenshot("06_after_markdown_convert", full_page=True)
                    return
            # 其次尝试关闭弹窗的 X 图标
            if self._close_markdown_popup_x():
                print("  ⚠️ 已点击弹窗关闭(X)")
                self.frame.wait_for_timeout(800)
                if self._editor_has_content() and not self._markdown_popup_visible():
                    self._take_screenshot("06_after_markdown_convert", full_page=True)
                    return
            # 兜底「转换文本样式」
            if self._js_click_in_scope("button:has-text('转换文本样式')"):
                print("  ⚠️ 已点击「转换文本样式」")
                self.frame.wait_for_timeout(1200)
                if self._editor_has_content() and not self._markdown_popup_visible():
                    self._take_screenshot("06_after_markdown_convert", full_page=True)
                    return
            # 正文仍为空：以纯文本重新粘贴兜底，确保非空
            if not self._editor_has_content():
                print("  ⚠️ 正文为空，重新以纯文本粘贴兜底...")
                self._fill_content_as_plain()
        except Exception as e:  # noqa: BLE001
            print(f"  ⚠️ 处理 Markdown 弹窗异常: {e}")

    def _close_markdown_popup_x(self):
        """点击 Markdown 弹窗右上角的关闭(X)图标（按 close 类名定位）。返回是否成功。"""
        for scope in (self.frame, self.page):
            if scope is None:
                continue
            try:
                result = scope.evaluate("""() => {
                    const nodes = document.querySelectorAll('*');
                    let popup = null;
                    for (const n of nodes) {
                        if (n.children.length === 0) continue;
                        const t = (n.textContent || '');
                        if (t.includes('检测到 Markdown 语法') && t.length < 400) { popup = n; break; }
                    }
                    if (!popup) return 'NOT_FOUND';
                    const closers = popup.querySelectorAll('button, [class*="close"], [class*="Close"], i, span');
                    for (const c of closers) {
                        const cls = (c.className || '').toString();
                        const t = (c.textContent || '').trim();
                        if (/close/i.test(cls) || t === '×' || t === '✕') {
                            c.click();
                            return 'CLOSED';
                        }
                    }
                    return 'NO_CLOSER';
                }""")
                if result == "CLOSED":
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ---- 选择分类（新版已移除，保留兼容） ----
    def _select_category(self):
        """新版专栏编辑器已移除「分类」字段，此方法保留为 no-op 兼容。"""
        print("  📂 分类：新版编辑器已移除该字段，跳过")
        return

    # ---- 填写标签（新版已移除，保留兼容） ----
    def _fill_tags(self):
        """新版专栏编辑器已移除「标签」字段（仅保留话题/文集），此方法保留为 no-op 兼容。"""
        print(f"  🏷️ 标签：新版编辑器已移除该字段，跳过（配置: {', '.join(self.tags)}）")
        return

    # ---- AI 创作声明 ----
    def _select_ai_declaration(self):
        """勾选「AI辅助创作声明」checkbox（位于「发布设置」面板内）"""
        print("  🤖 勾选 AI辅助创作声明...")
        self._take_screenshot("08_before_ai_declaration", full_page=True)
        for attempt in range(3):
            try:
                # 打开发布设置面板
                settings_btn = self.frame.locator("button.settings-button")
                if settings_btn.count() > 0:
                    settings_btn.first.click()
                    self.frame.wait_for_timeout(1200)

                # 点击 AI辅助创作声明 checkbox
                result = self.frame.evaluate("""() => {
                    const labels = document.querySelectorAll('.vui_checkbox--label, .vui_checkbox');
                    for (const l of labels) {
                        const t = (l.textContent || '').trim();
                        if (t.includes('AI辅助创作')) {
                            const box = l.closest('.vui_checkbox') || l;
                            box.click();
                            return 'CLICKED';
                        }
                    }
                    return 'NOT_FOUND';
                }""")
                self.frame.wait_for_timeout(800)

                # 验证勾选
                checked = self.frame.evaluate("""() => {
                    const labels = document.querySelectorAll('.vui_checkbox--label, .vui_checkbox');
                    for (const l of labels) {
                        const t = (l.textContent || '').trim();
                        if (t.includes('AI辅助创作')) {
                            const input = l.querySelector('input[type="checkbox"]');
                            return input ? input.checked : null;
                        }
                    }
                    return null;
                }""")
                if result == "CLICKED" and checked:
                    print("  ✅ AI辅助创作声明已勾选")
                    self._take_screenshot("08_after_ai_declaration", full_page=True)
                    return
                print(f"  ⚠️ AI声明勾选结果: {result}, 状态: {checked}，重试...")
                if attempt < 2:
                    time.sleep(2)
                    continue
            except Exception as e:
                print(f"  ⚠️ AI声明异常: {e}")
                if attempt < 2:
                    time.sleep(2)
                    continue
        print("  ⚠️ AI声明勾选未成功，继续")

    # ---- 提交发布 ----
    def _submit(self):
        """点击发布按钮提交"""
        print("  📤 提交发布...")
        self._take_screenshot("09_before_submit", full_page=True)

        # 确保设置面板不遮挡：尝试点击「回到顶部」收起面板（JS 触发）
        if self._js_click_in_scope("button:has-text('回到顶部')"):
            self.frame.wait_for_timeout(800)

        # 处理可能残留的 Markdown 弹窗，确保正文非空、发布按钮可用
        self._handle_markdown_prompt()

        # 找发布按钮（蓝色），等待其可用（非 disabled）后用 JS 点击
        publish_btn = self.frame.locator("button.vui_button--blue:has-text('发布')")
        clicked = False
        for attempt in range(6):
            try:
                if publish_btn.count() == 0 or not publish_btn.first.is_visible():
                    print(f"  ⚠️ 发布按钮不可见（第{attempt+1}次），处理 Markdown 弹窗后重试...")
                    self._handle_markdown_prompt()
                    time.sleep(2)
                    continue
                disabled = publish_btn.first.evaluate(
                    "el => el.disabled || el.classList.contains('vui_button--disabled')"
                )
                if disabled:
                    print(f"  ⚠️ 发布按钮仍 disabled（第{attempt+1}次），处理 Markdown 弹窗后重试...")
                    self._handle_markdown_prompt()
                    time.sleep(2)
                    continue
                # 正常受信点击，失败（被遮挡）则回退 JS 触发
                try:
                    publish_btn.first.click(timeout=10000)
                    print("  🖱️ 发布按钮已点击")
                except Exception:  # noqa: BLE001
                    publish_btn.first.evaluate("el => el.click()")
                    print("  🖱️ 发布按钮已点击（JS 回退）")
                clicked = True
                break
            except Exception as e:
                print(f"  ⚠️ 发布点击异常: {e}")
                self._handle_markdown_prompt()
                if attempt < 5:
                    time.sleep(2)
                    continue
                raise
        if not clicked:
            raise RuntimeError("发布按钮不可用（仍为 disabled 或不可见），无法发布")

        # 等确认弹窗
        time.sleep(5)
        self._take_screenshot("09_after_submit_click", full_page=True)

        # 处理确认弹窗（可能是「确认发布」）
        print("  🔍 处理确认弹窗...")
        self._retry_handle_dialog(3)
        time.sleep(5)
        self._take_screenshot("09_after_confirm", full_page=True)

    # ---- 弹窗处理 ----
    def _handle_confirm_dialog(self):
        """处理提示弹窗（在 iframe 与主页面都检测）

        成功弹窗（含「提交成功」「发布成功」）不点击，直接返回 True 表示已完成；
        其他确认/关闭弹窗按需点击。
        """
        try:
            if self.frame:
                info = self.frame.evaluate("""() => {
                    var dialogs = document.querySelectorAll('.vui_dialog, [class*="dialog"], [class*="modal"]');
                    var dialog = null;
                    for (var d of dialogs) {
                        if (d.offsetParent !== null && d.offsetWidth > 0) { dialog = d; break; }
                    }
                    if (!dialog) return JSON.stringify({status: 'NO_DIALOG'});
                    var dialogText = dialog.textContent.trim().substring(0, 200);
                    // 成功弹窗：不点「点击查看」，仅记录成功
                    if (dialogText.indexOf('提交成功') !== -1 || dialogText.indexOf('发布成功') !== -1) {
                        return JSON.stringify({status: 'SUCCESS', dialogText: dialogText});
                    }
                    var btns = dialog.querySelectorAll('button, [class*="btn"], a');
                    var visibleBtns = [];
                    for (var b of btns) {
                        if (b.offsetParent !== null && b.offsetWidth > 0 && b.offsetHeight > 0) {
                            visibleBtns.push(b);
                        }
                    }
                    var confirmKeywords = ['确认发布', '确定', '确认', '发布', '继续'];
                    var closeKeywords = ['取消', '暂不', '关闭', '知道了'];
                    var targetBtn = null;
                    for (var b of visibleBtns) {
                        var t = (b.textContent || '').trim();
                        for (var kw of confirmKeywords) {
                            if (t.indexOf(kw) !== -1) { targetBtn = b; break; }
                        }
                        if (targetBtn) break;
                    }
                    if (!targetBtn) {
                        for (var b of visibleBtns) {
                            var t = (b.textContent || '').trim();
                            for (var kw of closeKeywords) {
                                if (t.indexOf(kw) !== -1) { targetBtn = b; break; }
                            }
                            if (targetBtn) break;
                        }
                    }
                    if (!targetBtn && visibleBtns.length === 1) { targetBtn = visibleBtns[0]; }
                    if (!targetBtn) return JSON.stringify({status: 'NO_DIALOG'});
                    targetBtn.scrollIntoView({block: 'center'});
                    var rect = targetBtn.getBoundingClientRect();
                    return JSON.stringify({
                        status: 'FOUND', text: targetBtn.textContent.trim().substring(0, 30),
                        x: rect.x + rect.width / 2, y: rect.y + rect.height / 2,
                        dialogText: dialogText
                    });
                }""")
                import json as _json
                btn = _json.loads(info)
                if btn.get("status") == "SUCCESS":
                    print(f"  ✅ 检测到成功弹窗: {btn.get('dialogText', '')[:60]}")
                    return True
                if btn.get("status") == "FOUND":
                    print(f"  💬 检测到弹窗: {btn.get('dialogText', '')[:60]} | 按钮: {btn.get('text', '')}")
                    self.frame.mouse.move(btn["x"], btn["y"])
                    self.frame.mouse.click(btn["x"], btn["y"])
                    print("  ✅ 弹窗按钮已点击")
                    return True
        except Exception:
            pass
        return False

    def _retry_handle_dialog(self, max_retries):
        """重试处理确认弹窗（弹窗可能延迟出现）"""
        for attempt in range(max_retries):
            if self._handle_confirm_dialog():
                time.sleep(2)
                return
            time.sleep(2)

    def _check_form_errors(self):
        """检查表单是否有未填项或验证错误（iframe 内）"""
        try:
            errors = self.frame.evaluate("""() => {
                var errors = [];
                var requiredSelectors = [
                    '[class*="error"]',
                    '.vui_tips--error',
                ];
                for (var sel of requiredSelectors) {
                    var els = document.querySelectorAll(sel);
                    for (var el of els) {
                        if (el.offsetParent !== null) {
                            var t = (el.textContent || '').trim();
                            if (t && t.length < 100) errors.push(t);
                        }
                    }
                }
                var titleInput = document.querySelector('textarea.title-input__inner');
                if (titleInput && !(titleInput.value || '').trim()) errors.push('标题未填写');
                var editor = document.querySelector('div.tiptap.ProseMirror[contenteditable="true"]');
                if (editor && !(editor.innerText || '').trim()) errors.push('正文未填写');
                return errors;
            }""")
            return errors or []
        except Exception:
            return []

    def _check_submit_errors(self):
        """检测提交后的页面错误提示"""
        try:
            info = self.frame.evaluate("""() => {
                var errors = [];
                var errorSelectors = [
                    '[class*="toast-error"]',
                    '[class*="message-error"]',
                    '[class*="error-text"]',
                    '[class*="form-error"]',
                    '[class*="tips-error"]',
                    '[class*="tips--error"]',
                    '[class*="error-tips"]',
                    '.vui_tips--error',
                ];
                for (var sel of errorSelectors) {
                    var els = document.querySelectorAll(sel);
                    for (var el of els) {
                        if (el.offsetParent !== null && el.offsetWidth > 0) {
                            var t = (el.textContent || '').trim();
                            if (t) errors.push(sel + ': ' + t.substring(0, 100));
                        }
                    }
                }
                var errorKeywords = ['发布失败', '投稿失败', '提交失败', '操作失败', '请求失败',
                    '错误', '请填写', '不能为空', '请选择', '不符合', '违规', '不合法',
                    '未通过', '已存在', '格式错误', '校验失败'];
                var messageContainers = document.querySelectorAll(
                    '[class*="toast"], [class*="message"], [class*="dialog"], [class*="alert"]'
                );
                for (var c of messageContainers) {
                    if (c.offsetParent === null || c.offsetWidth === 0) continue;
                    var t = (c.textContent || '').trim();
                    if (!t || t.length > 200) continue;
                    for (var kw of errorKeywords) {
                        if (t.indexOf(kw) !== -1) {
                            errors.push('msg: ' + t.substring(0, 100));
                            break;
                        }
                    }
                }
                return errors;
            }""")
            if info and len(info) > 0:
                return "; ".join(info[:3])
        except Exception:
            pass
        return ""

    # ---- 获取文章 cvid ----
    def _wait_for_cvid(self):
        """获取文章 cvid（投稿接口 → 页面 URL → 创作中心接口，逐级兜底）"""
        print("  🔍 获取文章 cvid...")

        # 1) 从投稿接口响应提取
        for attempt in range(6):
            cvid = self._extract_cvid_from_submit_responses()
            if cvid:
                print(f"  ✅ 从投稿接口获取 cvid: {cvid}")
                return cvid
            # 检查页面 URL（发布成功后可能跳转到 read/cvXXXX 或 manage 页）
            try:
                url = self.page.url
                cvid = self._extract_cvid_from_url(url)
                if cvid:
                    print(f"  ✅ 从页面 URL 获取 cvid: {cvid}")
                    return cvid
            except Exception:
                pass
            time.sleep(3)

        # 检查错误
        error_msg = self._check_submit_errors()
        if error_msg:
            self._take_screenshot("submit_error")
            raise RuntimeError(f"发布提交失败: {error_msg}")

        # 2) 创作中心接口兜底：按标题匹配最新文章
        deadline = time.time() + config.PUBLISH_WAIT_TIMEOUT
        title_prefix = self.title[:8] if len(self.title) >= 8 else self.title
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            cvid = self._find_recent_article_via_member_api(title_prefix)
            if cvid:
                print(f"  ✅ 已获取 cvid: {cvid}（创作中心匹配）")
                return cvid
            time.sleep(10)

        print(f"  ⚠️ 超时未获取到 cvid（文章可能仍在审核中）")
        self._take_screenshot("final_check", full_page=True)
        return None

    def _extract_cvid_from_submit_responses(self):
        """从拦截到的投稿接口响应中提取文章 cvid"""
        for resp in list(self._submit_api_responses):
            try:
                data = resp.json()
                cvid = self._find_cvid_in_obj(data)
                if cvid:
                    return cvid
            except Exception:
                pass
            try:
                text = resp.text()
                match = re.search(r"cv(\d+)", text or "")
                if match:
                    return match.group(1)
            except Exception:
                pass
        return None

    def _find_cvid_in_obj(self, obj):
        """递归查找 JSON 中的 cvid / id 字段（专栏文章 ID）"""
        if isinstance(obj, dict):
            # 优先匹配明确的 cvid / article id 字段
            for key in ("cvid", "article_id", "articleId", "dyn_rid"):
                val = obj.get(key)
                if val is not None:
                    return str(val)
            # id 字段（排除常见非文章 id）
            if "id" in obj and isinstance(obj["id"], (int, str)):
                val = str(obj["id"])
                if val.isdigit() and len(val) > 3:
                    return val
            for value in obj.values():
                found = self._find_cvid_in_obj(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = self._find_cvid_in_obj(value)
                if found:
                    return found
        return None

    def _extract_cvid_from_url(self, url):
        """从 URL 中提取 cvid"""
        match = re.search(r"cv(\d+)", url or "")
        if match:
            return match.group(1)
        return None

    def _find_recent_article_via_member_api(self, title_prefix):
        """在已登录的浏览器里调用创作中心接口，按标题匹配最新文章"""
        try:
            raw = self.page.evaluate("""async (titlePrefix) => {
                const urls = [
                    'https://member.bilibili.com/x/article/creative/article/archive/list?pn=1&ps=20',
                    'https://member.bilibili.com/x/web/article/archives?pn=1&ps=20'
                ];
                for (const u of urls) {
                    try {
                        const r = await fetch(u, { credentials: 'include' });
                        const j = await r.json();
                        if (j && j.code === 0 && j.data) {
                            var items = j.data.archives || j.data.list || j.data.arc_audits || [];
                            items = items.map(x => x.Archive || x.archive || x);
                            for (const a of items) {
                                if (a.id && a.title && a.title.indexOf(titlePrefix) !== -1) {
                                    return JSON.stringify({ ok: true, id: a.id, title: a.title });
                                }
                            }
                            return JSON.stringify({ ok: true, id: null, count: items.length });
                        }
                    } catch (e) {}
                }
                return JSON.stringify({ ok: false });
            }""", title_prefix)
            import json as _json
            result = _json.loads(raw) if raw else {"ok": False}
            if result.get("id"):
                return str(result["id"])
            if result.get("ok"):
                print(f"  ⏳ 创作中心有 {result.get('count', 0)} 篇文章，暂无标题匹配「{title_prefix}」")
        except Exception as e:
            print(f"  ⚠️ 创作中心接口查询失败: {e}")
        return None

    def _close(self):
        """关闭浏览器"""
        try:
            if self.context:
                self.context.close()
            if self.browser:
                self.browser.close()
            if self.playwright:
                self.playwright.stop()
            print("  🔚 浏览器已关闭")
        except Exception:
            pass


# ── 主入口 ──────────────────────────────────────────────────────────────

def main(argv=None):
    parser = argparse.ArgumentParser(description="B站专栏文章无头投稿脚本")
    parser.add_argument("--work-dir", default="./bili_work", help="工作目录")
    parser.add_argument("--panq-file", required=True, help="盘前纪要 txt 文件路径")
    parser.add_argument(
        "--title", default="",
        help="文章标题（留空则按模板生成，如「11月25日 收盘复盘」）",
    )
    parser.add_argument("--cookies-path", required=True, help="B 站 Cookie JSON 文件路径")
    parser.add_argument("--category-id", default=config.ARTICLE_CATEGORY_ID, help="文章分类 ID（新版已弃用）")
    parser.add_argument("--tags", default=config.ARTICLE_TAGS, help="标签，逗号分隔（新版已弃用）")
    parser.add_argument("--ai-declaration", default=str(config.ARTICLE_AI_DECLARATION).lower(), help="是否声明含AI生成内容")
    parser.add_argument("--headed", action="store_true", help="使用有头浏览器（调试用）")
    args = parser.parse_args(argv)

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. 解析收评 txt（标题按模板生成，如「11月25日 收盘复盘」）
        print("📂 解析收评分析文件...")
        title = args.title.strip() or build_article_title()
        _, content_html = parse_panq_file(args.panq_file, title)
        print(f"  📝 标题: {title}")
        print(f"  📄 正文: {len(content_html)} 字符")

        tags = [t.strip() for t in args.tags.split(",") if t.strip()]

        # 2. 浏览器自动化投稿
        print("\n🚀 开始 B站专栏投稿...")
        uploader = BilibiliArticleUploader(
            title=title,
            content_html=content_html,
            tags=tags,
            cookies_path=args.cookies_path,
            category_id=args.category_id,
            ai_declaration=args.ai_declaration.lower() in ("1", "true", "yes"),
            work_dir=str(work_dir),
            headless=not args.headed,
        )
        cvid, url = uploader.run()

        if cvid:
            print(f"\n✅ B站专栏发布成功！cvid: {cvid}, 链接: {url}")
            sys.exit(0)
        else:
            print("\n⚠️ 文章已提交但未获取到 cvid（可能在审核中）")
            sys.exit(0)

    except Exception as e:
        error_msg = str(e)
        print(f"\n❌ B站专栏发布失败: {error_msg}")
        sys.exit(1)


if __name__ == "__main__":
    main()
