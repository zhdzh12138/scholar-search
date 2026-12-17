# Scholar Search — 学术论文搜索下载 MCP

通过 **CDP 连接用户真实 Chrome/Edge**，一站式搜索和下载 IEEE / ScienceDirect / CNKI 论文。

用户在专用 Chrome/Edge 配置中手动登录，后续优先复用浏览器已有会话。
服务器不会在重连时自动回灌旧 Cookie；登录过期或验证码仍需人工处理。

```
chrome/msedge --remote-debugging-port=9222   ← 自动启动（如未运行，Windows 优先 Edge）
       ↓
CDP 连接 (carsi_search/engine.py)      ← 复用浏览器会话，按需恢复快照
       ↓
┌──────────┬───────────┬──────────┐
│   IEEE   │Elsevier   │   CNKI   │
│  CARSI   │  CARSI    │   CDP    │
└──────────┴───────────┴──────────┘
```

## 安装

需要 Python 3.10+ 和已安装的 Chrome/Edge。

```bash
git clone https://github.com/zhdzh12138/scholar-search.git
cd scholar-search
pip install -r cnki-ieee-download/requirements.txt
```

日常 CDP 模式使用系统浏览器，无需额外下载 Playwright Chromium。

注册 MCP（全局配置，把 `<克隆目录>` 换成你 clone 仓库的绝对路径）：

```bash
claude mcp add cnki-ieee-download -- python <克隆目录>/cnki-ieee-download/server.py
```

或编辑 `.mcp.json`（参考 `.mcp.json.example`，`IEEE_API_KEY` 为可选，不填也可免 Key 使用）：

```json
{
  "mcpServers": {
    "cnki-ieee-download": {
      "command": "python",
      "args": ["<克隆目录>/cnki-ieee-download/server.py"],
      "env": {
        "IEEE_API_KEY": ""
      }
    }
  }
}
```

## MCP 工具

| 工具 | 说明 |
|------|------|
| `ieee_login` | 连接浏览器，检测 IEEE 登录状态 |
| `ieee_search` | 搜索 IEEE 论文（支持年份范围 `year_from`/`year_to`、类型 `content_type`、作者 `author`、期刊/会议 `publication_title`、单位 `affiliation`、`open_access`、排序 `sort_by`、`page_size`；配置 `IEEE_API_KEY` 时优先走官方接口并自动降级） |
| `ieee_detail` | 获取 IEEE 论文详情（支持详情页、`stamp.jsp`、`getPDF.jsp` 或纯数字 `arnumber`，返回结构化卷期页码、DOI 与 BibTeX） |
| `ieee_download` | 下载 IEEE PDF（支持详情页、`stamp.jsp`、`getPDF.jsp`、直链或 `arnumber`，支持 `save_dir` / `output_path`） |
| `ieee_batch_download` | 服务端串行批量下载 IEEE PDF，单篇失败隔离并汇总结果 |
| `sciencedirect_login` | 连接浏览器，检测 ScienceDirect 登录状态 |
| `sciencedirect_search` | 搜索 ScienceDirect 论文 |
| `sciencedirect_detail` | 获取 ScienceDirect 论文详情 |
| `sciencedirect_download` | 下载 ScienceDirect PDF（可能需手动过 Cloudflare，支持 `save_dir` / `output_path`） |
| `cnki_search` | 搜索 CNKI；支持 `doc_type`（`journal`/`thesis`/`doctoral`/`master`/`conference`）、`page_size`（10/20/50）、`sort`，及可选 `author`/`journal`/`year_start`/`year_end` 专业检索 |
| `cnki_login` | 检测 CNKI 登录状态 |
| `cnki_detail` | 获取 CNKI 论文详情（含完整展开摘要、年/卷/期/页码、DOI、GB/T 7714 与 BibTeX） |
| `cnki_download` | 下载 CNKI PDF（支持 `title` / `save_dir` / `output_path`，自动复用已打开详情页）；CAJ-only 页面会明确报告暂不支持 |
| `cnki_batch_download` | 服务端串行批量下载 CNKI PDF，单篇失败隔离并汇总结果 |
| `status` | 只读探测连接及认证状态（无打开站点标签页时自动结合浏览器 Cookie 与轻量探针识别，不启动或导航浏览器） |
| `diagnose_login(database, observation_seconds=5)` | 连接已运行的 CDP，限时观察登录循环与网络错误；不启动浏览器、不导航、不保存快照；输出地址已脱敏 |
| `disconnect` | 保存作用域受限的快照并断开 CDP，不关闭浏览器、不清除登录 |
| `logout` | 兼容旧调用，等同于 `disconnect` |
| `clear_session(database, confirm=true)` | 显式清除所选数据库的浏览器会话和对应快照，须用户确认 |
| `restore_session(database, confirm=true)` | 仅向没有该数据库会话数据的浏览器恢复快照，须用户确认 |

## 首次使用

1. 打开 Claude Code
2. 首次调用 MCP 工具时**自动启动 Chrome/Edge**（带 `--remote-debugging-port=9222`，Windows 优先 Edge）
3. 在浏览器窗口中**手动登录**：
   - CNKI：点击"机构登录" → 校外访问 → 选择学校
   - IEEE：点击"Institutional Sign In" → CARSI → 学校认证
   - ScienceDirect：点击"Institutional Sign In" → CARSI → 学校认证
4. 会话由浏览器配置持久化；成功操作后保存数据库域范围内的 Cookie/localStorage 快照
5. 未登录、状态不明、验证码和连接中断会分别报告，不会把空白页或异常当作登录成功
6. PDF 默认下载到调用进程工作目录的 `downloads/`（也可通过 `SCHOLAR_DOWNLOAD_DIR` 指定全局目录）；各下载工具均支持传入 `save_dir` 或 `output_path` 精确指定保存位置。

公开搜索和详情不强制提前登录。检测到登录/机构访问标识，也不代表账号有每篇论文的下载权限。

## 登录优化与排障

- `*_login()` 优先复用同一浏览器中已有的已登录页面。CNKI 的新版机构名称控件和 IEEE 的机构退出控件会被识别为 `access=institutional`；旁边仍显示“个人登录”不代表机构未登录。
- 已有认证页面会被保留，不重复新建登录标签页，也不会用搜索或下载覆盖它。输入密码、验证码和选择机构仍由用户在浏览器中完成，工具不接收或保存账号密码。
- 登录检查会限时等待页面稳定。若观察窗口内同一认证端点出现至少 4 次顶层导航且仍停在认证页，会返回 `AUTH_REDIRECT_LOOP`，而不是误报“已登录”或无限等待。iframe 的刷新和正常 SSO 的不同步骤不算主页面循环。
- `diagnose_login(database="sciencedirect", observation_seconds=6)` 仅记录脱敏位置、主页面导航次数、HTTP 状态和网络错误类别；不会输出 Cookie、请求体、查询参数、认证票据或个人信息。
- 需要重新开始时，显式调用 `sciencedirect_login(restart=true)`：只把选中的 ScienceDirect 登录标签页导航回公开主页，保留浏览器会话、其他站点和 Cookie。随后手动进入机构登录；这个动作不承诺已登录，也不会自动反复重试。
- 不要把 `clear_session` 当作登录循环的默认修复。先区分“页面标识漏识别”“组织选择页循环”“人工验证”“学校认证失败”和“论文无订阅权限”。第三方统计脚本被拦截也不能单独证明登录 Cookie 被禁用。
- 更新代码后，需要在 MCP 客户端重新加载本服务器，才能获得新工具和 `restart` 参数。重新加载服务器不需要关闭浏览器或重新登录。

### 长期会话的边界

日常“自动登录”指复用固定 `CARSI_PROFILE_DIR` 中的现有机构会话和浏览器 SSO，避免每次启动重新输入账号。
保持同一配置目录，不使用无痕窗口、不定期清空站点数据；服务器重连不会注入旧快照。
站点提供的“记住我”选项可由用户自行选择，但最终有效期仍由学校和出版社控制。
本项目不修改 Cookie 过期时间、不循环提交认证、不后台保活，也不能承诺永久登录。
机构会话过期后，仍需通过正常的机构认证或人工验证。

## 会话与恢复

- 默认专用配置仍为 `~/.carsi_chrome_profile`，升级不会迁移或删除已有配置。
- 正常使用不需要 `restore_session`。只有切换到空配置等明确恢复场景才调用它；已有同库 Cookie、localStorage 或 IndexedDB 时会拒绝覆盖。
- 快照只保存 `registry.py` 中列出的数据库域，过滤过期 Cookie，采用同目录临时文件和原子替换写入。学校 IdP 和无关网站仍由浏览器配置管理，不导出到快照。
- `clear_session` 会同时移除所选数据库的备份，不能当作“先清空再恢复旧备份”的快捷步骤。它不会注销学校 SSO 或撤销服务器端会话；学校 SSO 可能在下次访问时重新认证。需要完整注销时请在网站中手动退出。
- Cookie 有服务器端有效期，保存或恢复快照都不能延长有效期。快照不包含完整浏览器配置，也不保证跨机器恢复所有验证状态。
- 快照仍是敏感明文文件，需保护本机账号和文件权限，禁止提交或分享。不会在工具错误中输出 Cookie 值或下载失败页面的正文。

## 流程与错误

认证状态为 `authenticated`、`unauthenticated`、`expired`、`challenge`、`disconnected`、`unknown`；限时登录诊断还可报告 `redirect_loop`。
`status` 返回结构化状态（当浏览器未打开对应站点标签页时，自动结合作用域 Cookie 与轻量 `/rest/user/info` 探针判断）；空白页、页面检测异常或缺少可靠标识时显示 `unknown`，不据此承诺已登录。

工具失败使用 MCP `isError=true`，并附带 `structuredContent.code`、`action` 和非空 `message`。
搜索的结构化结果包含 `papers`、`total`、`page`，详情包含 `paper`，下载包含绝对 `path`、`bytes`、`format`。
同时保留文本结果，兼容只读取 `content` 或只读取 `structuredContent` 的客户端，避免只收到成功标志却拿不到论文或文件。
常见错误包括 `AUTH_REQUIRED`、`AUTH_UNKNOWN`、`AUTH_IN_PROGRESS`、`AUTH_REDIRECT_LOOP`、`CHALLENGE_REQUIRED`、`DISCONNECTED`、
`ACCESS_DENIED`、`NOT_FOUND`、`DOWNLOAD_TIMEOUT`、`INVALID_PDF`、`BROWSER_ERROR`、`SORT_FAILED`、`FILTER_FAILED` 和 `PAGINATION_FAILED`。
需要人工操作时会返回控制权，完成验证后重试同一工具；不会自动点击验证码或重复提交下载。

`ieee_search` 与 `ieee_detail` 默认走轻量 HTTP 接口并支持客户端并发（不占浏览器锁）；涉及浏览器标签页与 CDP 的操作则在单个服务器进程内串行执行，并在发生 `BROWSER_ERROR` 时自动清理临时页面、重置失效连接，避免单次失败污染后续调用。
不要让多个服务器进程同时操作同一个 CDP 浏览器；确需隔离时，分别配置 CDP 端口、配置目录和独立仓库副本。

下载按页面/弹窗事件与 CDP GUID 关联，等待浏览器报告完成后验证 PDF。
同名文件自动追加序号，不覆盖已有文件，也不会扫描下载目录选择“新出现的文件”。
浏览器的下载目录设置是上下文级的：任务期间建议不要在该专用浏览器中启动其他手动下载。
失败或无法归属的文件保留在 `downloads/.pending/`，不会自动递归清理；可人工核对后处理。

## 配置

| 环境变量 | 用途 |
|------|------|
| `IEEE_API_KEY` | （可选）IEEE Xplore 官方 Metadata API Key（`developer.ieee.org`）；`ieee_search` 优先走官方接口（单页最多 200 条）并在超额或异常时自动降级；`ieee_detail` 优先走不耗配额的免 Key `/rest/document/{id}/abstract` 并在需要时回退官方接口 |
| `CHROME_CDP_URL` | CDP HTTP(S) 地址，默认 `http://127.0.0.1:9222` |
| `CHROME_PATH` | 自定义 Chrome/Edge 可执行文件 |
| `CARSI_PROFILE_DIR` | 专用浏览器配置目录，默认沿用 `~/.carsi_chrome_profile` |
| `SCHOLAR_DOWNLOAD_DIR` | 下载目录，建议填写调用项目下的绝对路径 |
| `SCHOLAR_LOG_FILE` | 日志路径，默认服务器目录下的 `carsi.log`，自动轮转 |
| `SCHOLAR_STATE_FILE` | 独立会话快照路径，默认沿用服务器目录下的 `.carsi_state.json`；联调时可指定项目内已忽略的路径 |

仅当本机 CDP 不可用时自动启动浏览器；远程 CDP 不可用时直接报错，不在本机误启动。
CDP 可以控制浏览器和读取登录数据，请仅绑定可信本机接口，不要将调试端口暴露到公网。

## 功能覆盖

| 功能 | 数据源 | 实现 |
|------|--------|------|
| 英文学术论文搜索/详情 | IEEE Xplore | 官方 Metadata API v1（可选 `IEEE_API_KEY`）+ 免 Key REST JSON 并发检索 + 浏览器兜底；支持年份/类型/作者/期刊/单位/OA/排序过滤及结构化元数据 + BibTeX |
| IEEE PDF 下载 | IEEE Xplore | URL 归一化（详情页/`stamp.jsp`/`getPDF.jsp`/纯 `arnumber`）+ 三层容错下载（页内 fetch / 后台 Cookie 直连 / 隔离临时标签页）+ `save_dir`/`output_path` + 批量下载 |
| 英文学术论文搜索/详情 | ScienceDirect | CDP + CARSI cookie |
| ScienceDirect PDF 下载 | ScienceDirect | CDP + CARSI cookie（Cloudflare 可能需手动验证）+ `save_dir`/`output_path` |
| 中文学术论文搜索/详情 | CNKI 知网 | CDP 连接真实 Chrome/Edge；支持专业检索、`doc_type` 类型筛选、`page_size`、新版排序翻页、完整展开摘要、卷期页码与 GB/T 7714 / BibTeX |
| CNKI PDF 下载 | CNKI 知网 | 详情页复用 + CDP 下载事件关联 + PDF 校验 + `save_dir`/`output_path` + 防覆盖保存 + 批量下载 |

## 项目结构

```text
scholar-search/
├── cnki-ieee-download/             # MCP 服务器
│   ├── server.py                   # 入口 + 工具定义 + handler 函数
│   ├── requirements.txt            # 依赖（playwright + mcp）
│   └── carsi_search/               # CDP 引擎 + 数据库适配器
│       ├── engine.py               # CDP 生命周期 + 受限快照
│       ├── auth.py                 # 认证状态探测
│       ├── login.py                # 只读登录循环观察与地址脱敏
│       ├── downloads.py            # 下载事件关联 + 安全保存
│       ├── errors.py               # 结构化工具错误
│       ├── registry.py             # 数据库注册表 + 域名作用域
│       └── databases/              # ieee / sciencedirect / cnki 适配器
├── tests/                          # 离线回归测试 + 可选本地浏览器测试
├── .github/workflows/tests.yml     # Windows/Linux 测试
├── downloads/                      # PDF 下载目录
├── .mcp.json.example               # MCP 配置模板
└── README.md
```

## 依赖

| 组件 | 必需 | 用途 |
|------|------|------|
| 支持 MCP 的客户端 | 是 | MCP 宿主 |
| Chrome / Edge | 是（自动启动） | CDP 连接真实浏览器（Windows 优先 Edge） |
| Playwright + mcp | 是 | MCP 服务器运行时 |
| 机构账号 | 受限论文需要 | IEEE/ScienceDirect CARSI 认证；CNKI 机构登录 |

## 测试

不访问真实论文站点、不使用现有 CDP 或 Cookie 文件：

```bash
python -B -m unittest discover -s tests -v
```

可选的真实浏览器测试仅访问本地 HTTP 测试页面，使用项目 `.test-artifacts/` 下的临时配置。
Windows PowerShell：

```powershell
$env:SCHOLAR_BROWSER_TESTS = "1"
python -B -m unittest discover -s tests -p test_browser_integration.py -v
Remove-Item Env:SCHOLAR_BROWSER_TESTS
```

测试使用系统 Edge/Chrome；没有系统浏览器时可执行 `python -m playwright install chromium`。
这些测试验证 CDP 下载、断开和流程边界，不代表真实站点 DOM、机构权限或反爬策略已通过验收。

需要验证尚未重载的源码时，可手动运行独立 stdio MCP 验收；运行期间不要让其他客户端操作同一个浏览器：

```powershell
python -B scripts/check_live_mcp.py diagnose ieee
python -B scripts/check_live_mcp.py search ieee --query "MIMO radar waveform design"
```

验收连接已运行的浏览器，日志存入项目 `logs/live-acceptance-日期/`，下载存入项目 `downloads/`。
快照使用独立的 `.carsi_state.validation.json`，不会自动恢复或清理 Cookie。需要论文 URL 的 `detail` / `download` 操作须显式指定 `--url`。

## 免责声明

- 原版本仅在**西安电子科技大学**账号下测试过。其他学校和站点改版可能需要调整 `registry.py` 的域名配置、`auth.py` 的识别规则及数据库适配器；本次重构仍需真实账号联调验收。
- 本项目仅供学术研究使用，请遵守各数据库的使用条款。
- Cookie 文件（`.carsi_state.json`）包含登录凭证，请勿提交到公开仓库。

## 致谢

- [cnki-skills](https://github.com/cookjohn/cnki-skills) — CNKI 知网 Skills
- [cnki-codex-skills](https://github.com/cfh-7598/cnki-codex-skills) — CDP 连接模式参考

## License

MIT

## Links

**[Linux DO](https://linux.do/)**
