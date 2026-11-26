# 收评分析 → B站专栏发布

将 [`analyz_shpan`](../analyz_shpan) 项目生成的当天收评分析 txt 与事件 docx 自动发布到 B站专栏（[`member.bilibili.com/platform/upload/text/new-edit`](https://member.bilibili.com/platform/upload/text/new-edit)）。

收评分析（`analyz_shpan.txt`）与事件（`events.docx`）**各发一篇独立文章**，互不合并。

## 流程

1. **GitHub Actions 触发**（定时 / 手动）
2. **从 Cloudflare R2 下载**当天产物：
   - 收评分析：`shpan/<YYYYMMDD>_analyz_shpan.txt`
   - 事件：`events/<YYYYMMDD>_events.docx`（用 python-docx 解析为文本后投稿）
3. **从 R2 下载 B站 Cookie**（`bili_cookies/cookies.json`，由本地扫码登录脚本导出并上传）
4. **Playwright 无头浏览器**打开专栏投稿页，注入 Cookie
5. **自动填写**标题（按模板生成，如「11月25日 收盘复盘」/「11月25日 个股异动」）、正文（富文本 HTML）、AI 创作声明
   - 新版编辑器为 TipTap/ProseMirror（位于 `read-editor` iframe 内），已移除「分类」「标签」字段
6. **点击发布**，从投稿接口响应（`/x/dynamic/feed/create/opus` 的 `dyn_rid`）获取文章 cvid，输出链接

## 目录结构

```
.github/workflows/publish_bilibili.yml   # GitHub Actions workflow
src/
  config.py                              # 配置（全部走环境变量 / Secrets）
  r2_client.py                           # R2 下载（收评分析 / 事件 + Cookie）
  bilibili_article_uploader.py           # Playwright 专栏投稿核心
  main.py                                # 主入口：下载 → 投稿（--publish txt|events）
scripts/
  bili_login.py                          # 本地扫码登录，导出 Cookie
requirements.txt                         # 含 python-docx（事件 docx 解析）
```

## 部署

### 1. 推送仓库

```bash
git init
git add .
git commit -m "收评分析发布到B站专栏"
git remote add origin https://github.com/<你的用户>/<仓库名>.git
git push -u origin main
```

### 2. 配置 GitHub Secrets

在仓库 **Settings → Secrets and variables → Actions** 中配置：

| Secret | 说明 |
|---|---|
| `R2_ACCOUNT_ID` | Cloudflare R2 账户 ID（与 `analyz_shpan` 共用） |
| `R2_ACCESS_KEY_ID` | R2 访问密钥 ID |
| `R2_SECRET_ACCESS_KEY` | R2 私密密钥 |
| `R2_BUCKET_NAME` | 存储桶名（默认 `ashare`） |
| `BILI_COOKIES_KEY` | B站 Cookie 在 R2 上的 key（默认 `bili_cookies/cookies.json`） |
| `WAIT_TIMEOUT` | 等待当天产物上传 R2 的最长秒数（可选，默认 `5400`=90 分钟，超时终止） |
| `POLL_INTERVAL` | 轮询检测间隔秒数（可选，默认 `60`=每分钟） |
| `ARTICLE_CATEGORY_ID` | 文章分类 ID（新版编辑器已移除该字段，保留兼容，默认 `23`） |
| `ARTICLE_TAGS` | 标签，逗号分隔（新版编辑器已移除该字段，保留兼容，默认 `收评,A股,财经`） |
| `ARTICLE_AI_DECLARATION` | 是否声明含 AI 生成内容（可选，默认 `true`） |
| `ARTICLE_TITLE_TMPL` | 收评分析标题模板（可选，默认 `{m}月{d}日 收盘复盘`） |
| `EVENTS_TITLE_TMPL` | 事件标题模板（可选，默认 `{m}月{d}日 个股异动`） |

> R2 凭据与 `analyz_shpan` 项目完全一致，可复用同一组 Secrets。

### 3. 登录 B站 获取 Cookie

B站对机房 IP 做风控，Cookie 需在本地浏览器扫码获取：

```bash
pip install -r requirements.txt
python -m playwright install chromium
python scripts/bili_login.py            # 扫码登录，导出到本地 cookies.json
python scripts/bili_login.py --upload-r2   # 登录后上传到 R2（需先配置 R2 环境变量）
```

也可用 `--check` 验证本地 Cookie 是否有效：`python scripts/bili_login.py --check`

### 4. 运行

- **触发**：已取消 GitHub `schedule` 定时，改为由外部服务（cron-job.org 等）在源项目上传 R2 后精确调用 `workflow_dispatch` 触发（依次发布收评分析与事件两篇）；也可在 Actions 页面手动 Run workflow。
- **等待产物**：若触发时 R2 上还没有当天对应产物（`shpan/YYYYMMDD_analyz_shpan.txt` 或 `events/YYYYMMDD_events.docx`），则每 60 秒检测一次，最长等待 90 分钟；仍检测不到则终止运行（可经 `WAIT_TIMEOUT`/`POLL_INTERVAL` 调整）。
- **手动**：Actions 页面 → "收评分析发布到B站专栏" → Run workflow，可指定：
  - `publish_which`：`both`（默认，收评+事件）/ `txt`（仅收评）/ `events`（仅事件）
  - `file_key`：指定 R2 key（留空则等待当天对应产物）
  - `headed`：有头调试

## 本地运行

```bash
pip install -r requirements.txt
python -m playwright install chromium
export R2_ACCOUNT_ID=xxx
export R2_ACCESS_KEY_ID=xxx
export R2_SECRET_ACCESS_KEY=xxx
python -u src/main.py                                     # 发布当天收评分析
python -u src/main.py --publish events                    # 发布当天事件 docx
python -u src/main.py --file-key "shpan/20261123_analyz_shpan.txt"   # 指定 R2 key 发布收评
```

## 说明

- **事件 docx**：用 python-docx 按文档顺序提取段落与表格行，写入临时 txt 后走同一投稿器；标题为「11月25日 个股异动」。
- **标题**：收评分析标题为「11月25日 收盘复盘」，事件为「11月25日 个股异动」（月/日取当前北京时间，无前导零），可通过 `--title` 覆盖，或经 Secrets `ARTICLE_TITLE_TMPL`/`EVENTS_TITLE_TMPL` 修改模板（占位符 `{y}`/`{m}`/`{d}`）。
- **Cookie 过期**：B站 Cookie 有有效期，失效后 CI 会报登录态失效，重新运行 `scripts/bili_login.py --upload-r2` 即可。
- **正文格式**：脚本自动将 txt 转富文本 HTML——章节标题（`一、`/`1.`）转 `<h3>`，列表项（`-`）转带圆点段落，普通行转 `<p>`。
- **编辑器兼容**：新版专栏编辑器是 TipTap/ProseMirror（`read-editor` iframe 内），正文通过模拟剪贴板粘贴 HTML 写入；「分类」「标签」已移除。
- **cvid 获取**：发布后从 `/x/dynamic/feed/create/opus` 接口响应的 `dyn_rid` 字段取文章 cvid。
- **截图**：投稿各步骤自动截图，CI 中作为 artifact 上传，便于排查问题。
