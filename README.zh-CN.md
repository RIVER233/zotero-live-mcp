# zotero-live-mcp（简体中文）

[English](README.md) · [与 WarpBeam 联合使用（1+1>2）](docs/with-warpbeam.md) · [Releases 发行版](https://github.com/RIVER233/zotero-live-mcp/releases) · [MIT 协议](LICENSE) · [上游声明](NOTICE.md)

**本地优先、严格只读的 Zotero MCP 服务器与 CLI，面向 Codex、Claude Code、Antigravity 等 stdio MCP 客户端。**

专门解决科研日常痛点：**Codex 只能扫描当前工作区，扫不到 Zotero 文献库，或 PDF 存放在自定义数据目录 / ZotFile / ZotMoov / Attanger 相对链接目录里导致找不到文件。**

无需预建索引、绝不写回 Zotero。只有纯净版 Zotero + Codex 即可开箱即用；需要跨多篇深度核验、公式表格解析与改版影响审计时，可通过零耦合的 `source/1` 契约无缝联动 [WarpBeam](https://github.com/RIVER233/WarpBeam)。

---

## Codex 一键安装

环境要求：Python 3.11–3.13。

### 方式一：给 Codex 发一句话自动安装（推荐）

直接把下面这段提示词复制给 Codex：

> 请帮我安装 `https://github.com/RIVER233/zotero-live-mcp`（标签 `v0.2.1`）到独立的 Python 3.11–3.13 虚拟环境 `~/.zotero-live-mcp/venv`（带 `[pdf]` 扩展，不要放在当前项目目录内），运行 `zotero-live-mcp doctor` 检查我的 Zotero 文献库与链接附件路径，用 `zotero-live-mcp setup codex` 完成 Codex 配置注册，并回报可用的只读工具列表。保持纯本地运行（不要配置 Zotero Web API 密钥）。

### 方式二：终端一行命令安装

**Linux / macOS / WSL：**

```bash
git clone --depth 1 --branch v0.2.1 https://github.com/RIVER233/zotero-live-mcp.git ~/.zotero-live-mcp/src && bash ~/.zotero-live-mcp/src/scripts/install_codex.sh
```

**Windows PowerShell：**

```powershell
git clone --depth 1 --branch v0.2.1 https://github.com/RIVER233/zotero-live-mcp.git "$HOME\.zotero-live-mcp\src"; & "$HOME\.zotero-live-mcp\src\scripts\install_codex.ps1"
```

### 方式三：手动 / Release 发行包安装

从 [v0.2.1 Release](https://github.com/RIVER233/zotero-live-mcp/releases/tag/v0.2.1) 下载 `zotero_live_mcp-0.2.1-py3-none-any.whl` 与 `SHA256SUMS.txt`（或直接从 Git 标签安装）：

```bash
python3 -m venv ~/.zotero-live-mcp/venv
~/.zotero-live-mcp/venv/bin/python -m pip install "zotero-live-mcp[pdf] @ git+https://github.com/RIVER233/zotero-live-mcp.git@v0.2.1"
~/.zotero-live-mcp/venv/bin/zotero-live-mcp doctor
~/.zotero-live-mcp/venv/bin/zotero-live-mcp setup codex --dry-run
~/.zotero-live-mcp/venv/bin/zotero-live-mcp setup codex
```

卸载 Codex 注册（仅移除 `zotero-live` 块，保留注释与其他 MCP 配置）：

```bash
~/.zotero-live-mcp/venv/bin/zotero-live-mcp setup codex --remove
```

> **提示（Zotero 7 开启 Local API）**：打开 **Zotero → 设置 → 高级 → 允许本机其他应用程序与 Zotero 通信**。即使关闭 Zotero（或在 WSL NAT 模式下无法访问 Windows 本地端口），工具仍会自动平滑回退到只读 SQLite（在 WSL `/mnt/<盘符>` 上遇锁库或 `disk I/O error` 时会自动复制本地临时快照读取）。

---

## 核心特性

- **自动识别“非默认路径 / 链接附件”**：自动读取 Zotero Profile 的 `prefs.js`（覆盖 Windows、macOS、Linux 以及 WSL 读取 Windows 侧配置），自动发现自定义 `dataDir` 与相对链接附件根目录 `baseAttachmentPath`，统一解析 `storage:`、`attachments:`、Windows 盘符路径与 POSIX 路径。
- **三级自动回退后端**：
  1. **Zotero Local API**（`127.0.0.1:23119`，隔离代理变量）——Zotero 打开且启用本地 API 时优先使用；
  2. **Zotero Web API**（可选，默认关闭；纯本地使用请勿配置 `ZOTERO_API_KEY`）；
  3. **只读 SQLite 回退**（`zotero.sqlite`，锁库/WSL 9p 异常时自动临时快照只读，过滤回收站 `deletedItems`，支持标签筛选、子笔记检索与 `fulltextWords` 离线全文词索引）。
- **省 Token 的精读链路**：先用 `zotero_search_in_pdf` 在单篇 PDF 内按关键词/正则定位页码与上下文，再用 `zotero_item_pages` 按页窗无损续读（长页支持页内 `char_offset` 续读）。
- **严格区分失败与空命中**：所有读取失败带明确错误类型（`not_found` / `read_failed` / `permission_denied` / `dependency_missing` / `invalid_input` / `backend_unavailable`）和修复提示（例如缺少 `ZOTERO_ATTACHMENT_BASE_DIR`），绝不伪装成空结果。
- **可选 WarpBeam 桥接**：一行命令将指定分类/标签/条目导出为标准 WarpBeam `source/1` 事件流与内容寻址对象，支持追踪 PDF 换版（如 arXiv v1 → 期刊终版）并自动递增 `revision`，详见 [联合使用指南](docs/with-warpbeam.md)。

---

## 10 个只读 MCP 工具

| 工具名 | 用途 |
| :--- | :--- |
| `zotero_search_items` | 搜索顶层文献（`titleCreatorYear` 或 `everything` 全文 + 标签筛选） |
| `zotero_item_metadata` | 完整题录、PDF 页数、`zotero://select/...` 与 `zotero://open-pdf/...` 链接及附件缺失诊断 |
| `zotero_search_in_pdf` | 在单篇 PDF 内按关键词或正则搜索，直接返回页码、上下文片段和跳页调用 |
| `zotero_item_pages` | 按页窗精读 PDF，支持长页内 `char_offset` 无损续读 |
| `zotero_item_fulltext` | 读取 Zotero 内置全文索引或前 20 页正文（带来源说明） |
| `zotero_item_pdf_path` | 返回本地 PDF 路径（含链接附件）、文件大小、SHA-256、附件 Key 和跳转链接 |
| `zotero_list_collections` | 列出所有分类目录与条目数 |
| `zotero_collection_items` | 按分类 Key 或名称浏览分类内顶层文献 |
| `zotero_recent_items` | 查看最近入库文献（支持 `since="YYYY-MM-DD"`） |
| `zotero_item_notes` | 读取条目笔记及 PDF 高亮/批注（带页码与 `zotero://open-pdf/...?page=N` 链接） |

---

## 常用环境变量（仅在需要覆盖自动探测时配置）

支持直接设置环境变量，或写入仅本人可读的 `~/.config/zotero-mcp/env`（不会扫描工作目录下的 `.env`）：

- `ZOTERO_STORAGE_DIR`（或 `ZOTERO_DATA_DIR`）：覆盖 Zotero 数据目录（含 `zotero.sqlite` 与 `storage/`）。
- `ZOTERO_ATTACHMENT_BASE_DIR`：覆盖相对链接附件（`attachments:...`）的根目录。
- `ZOTERO_PROFILE_DIR`：显式指定包含 `prefs.js` 的 Profile 目录。
- `ZOTERO_BIB`：可选 `.bib` 路径，供 `zotero-query` 离线回退引用键。

---

## 本地测试验收

全部测试使用运行时合成 PDF 与合成 Zotero SQLite，零网络、零隐私数据：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install ".[test]"
.venv/bin/python -m pytest -q tests
```
