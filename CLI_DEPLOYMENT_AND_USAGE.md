# manga-translator-ui 增强版 & CLI-Anything 部署与使用教程

基于 [hgmzhn/manga-translator-ui](https://github.com/hgmzhn/manga-translator-ui) Fork，新增**零侵入增强插件**（`local_plugins/`）与 **Agent 原生 CLI 工具**（`agent-harness/`，`cli-anything-manga-translator`），支持：

- **GPU 车道 ⇄ GemLatch 翻译车道页级并发流水线**（常驻单进程 GPU Worker，整本只加载一次模型，不爆显存、提取完第 1 页立刻送翻、翻完一页立刻出图到 `Chinese/`）
- **自定义每批发送页数**（`--batch-pages`，默认 `5` 页）+ **整批遇风控/失败自动降级为逐页发送**
- **单页独立重试**（`--max-retries`，默认 `3` 次），每次重试自动**新开干净会话 + 重发完整提示词/术语表/`[BR]` 断行规则**
- **自动清理旧标签页与旧会话**（`--delete-old-chat`，默认开启）：每次新开会话以及整本翻译结束时，通过 CDP 精准删除本次任务创建的 Gemini 侧边栏会话并关闭旧标签页，不碰用户其他历史记录
- **自动加载默认提示词**（`dict/日漫翻译提示词.yaml`，如存在则自动提取 `system_prompt` 正文；可用 `--prompt-file` 覆盖或传 `""` 禁用）
- **自动译后清洗**（OpenCC 简繁转换 + 去句末句号）与**语义 `[BR]` 断行**
- **可选多模态视觉上下文**（`--multimodal`，默认关闭；开启后附加压缩至 ≤1280px 的页面 JPEG）
- **提示词与术语表/自动提取彻底解耦（CLI + 桌面端双端支持）**：提示词文件只读不写；开始翻译时可选 `dict/glossaries/*.yaml` 或默认为空；自动提取的新人名/专有名词仅在本次翻译内存中跨批次生效，**翻译完成后默认自动销毁**，开启「保存术语表」开关才会保存至 `dict/glossaries/<名称>.yaml`
- **实时 JSONL 结构化日志**（`result/cli_pipeline_*.jsonl`、`result/cli_gemlatch_*.jsonl`、`result/cli_worker_*.log`）
- **桌面端零侵入增强插件**（`local_plugins/custom_enhancements.py`）：`Chinese/` 输出开关与防递归扫描、常用字体 MRU 置顶下拉框、字体磁盘缓存、批量 6 属性 `Ctrl+C`/`Ctrl+V` 样式复制粘贴、`hayai_ocr_v2_7` & `baberu_ocr` OCR 模型支持

---

## 一、部署教程

### 1. 环境准备

- **操作系统**：Windows 10/11（推荐，已针对 PowerShell 与 CUDA 环境验证）
- **Python**：3.10–3.12（建议使用 Conda 创建独立环境 `manga-env`）
- **GPU**：NVIDIA 显卡 + CUDA（用于 Detector、OCR 与 LaMa Inpainting）

```powershell
# 1. 克隆仓库（国内建议使用镜像加速）
git clone https://github.com/KeeE-dor/cli-anything-manga-translator.git
cd cli-anything-manga-translator

# 2. 创建并激活 Conda 环境
conda create -n manga-env python=3.12 -y
conda activate manga-env

# 3. 安装主项目依赖（按原项目要求安装 PyTorch CUDA 与 requirements）
pip install -r requirements.txt

# 4. 复制示例配置并按需修改（注意 config/config.json 已被 .gitignore 排除，勿提交到仓库）
copy config\config-example.json config\config.json
```

### 2. 安装 CLI 工具（`cli-anything-manga-translator`）

```powershell
# 以 editable 模式安装，后续更新源码无需重装
pip install -e ./agent-harness

# 确认安装成功
cli-anything-manga-translator --help
cli-anything-manga-translator pipeline run --help
```

> **提示（全局免切环境调用）**：如果希望在任意终端或 WorkBuddy / Antigravity / Claude Code 中直接调用 `cli-anything-manga-translator` 而无需先 `conda activate manga-env`，可以在全局 `PATH` 目录（如 `D:\Anaconda\Scripts\`）创建一个启动脚本 `cli-anything-manga-translator.cmd`：
>
> ```bat
> @echo off
> set "PYTHONUTF8=1"
> set "PATH=D:\Anaconda\envs\manga-env;D:\Anaconda\envs\manga-env\Scripts;%PATH%"
> if not defined GEMLATCH_BIN if exist "D:\gemlatch-workspace\gemlatch\gemlatch.exe" set "GEMLATCH_BIN=D:\gemlatch-workspace\gemlatch\gemlatch.exe"
> "D:\Anaconda\envs\manga-env\Scripts\cli-anything-manga-translator.exe" %*
> ```

### 3. （可选）启用桌面端零侵入增强插件

将 `.pth` 文件放入 `manga-env` 的 `site-packages` 目录，启动桌面端时即可自动挂载 `local_plugins/custom_enhancements.py`：

```powershell
$repoRoot = (Get-Location).Path
$sitePkg = & python -c "import site; print(site.getsitepackages()[0])"
$pth = Join-Path $sitePkg "manga_translator_custom_enhancements.pth"
Set-Content -Path $pth -Value $repoRoot -Encoding UTF8
```

### 4. 配置 GemLatch v0.8.0（用于 `--via gemlatch` 零主代理 Token 外包翻译）

1. 从 [DicSeek/gemlatch Releases](https://github.com/DicSeek/gemlatch/releases/latest) 下载 `v0.8.0`（推荐，修复长对话超时、后台漏读与支持蜂群并发）。
2. 启动带 `--enable-delegate` 的本地网关（默认端口 `3006`）：
   ```powershell
   gemlatch.exe --root "D:\gemlatch-workspace\project" --host 127.0.0.1 --port 3006 --allowlist "<你的allowlist.toml>" --key-file "<你的secret.key>" --enable-delegate
   ```
3. 使用独立 `--user-data-dir` 与 `--remote-debugging-port=9333` 启动 Chrome 或 Edge，并登录 **English (US)** 界面的 [Gemini Web](https://gemini.google.com/app?hl=en)。
4. 在 Gemini Web 左侧 `Preferences -> </> Developer Mode` 中添加并保存你的 Custom MCP App（名称例如 `Gemlatch`）。
5. 验证网关就绪：
   ```powershell
   cli-anything-manga-translator --json translate check-gemlatch --port 3006
   ```

> **提示**：你也可以完全不装 GemLatch，直接使用 `--via cmd`（对接任意 OpenAI/DeepSeek/Ollama/Sakura 脚本）或 `--via builtin`（使用 `config/config.json` 内置翻译器）。

### 5. 接入 AI Agent（Antigravity / WorkBuddy / Claude Code 等）

将仓库内的 Skill 文件复制到对应 Agent 的用户技能目录，重启或新开对话即可让 Agent 一句话帮你调用：

| Agent | 目标路径 |
| --- | --- |
| Antigravity | `%USERPROFILE%\.gemini\config\skills\cli-anything-manga-translator\SKILL.md` |
| WorkBuddy | `%USERPROFILE%\.workbuddy\skills\cli-anything-manga-translator\SKILL.md` |
| 通用 `.agents` | `%USERPROFILE%\.agents\skills\cli-anything-manga-translator\SKILL.md` |

源文件位置：`skills/cli-anything-manga-translator/SKILL.md`

---

## 二、使用教程

### 1. 一键并发流水线（最推荐）

无需提前建项目，直接传入漫画文件夹路径，自动完成**提取 ⇄ GemLatch 翻译 ⇄ 修图 ⇄ 渲染 PNG 到 `<漫画目录>/Chinese/`**：

```powershell
# 默认配置：并发流水线、每批 5 页、遇风控自动降级逐页、单页最多重试 3 次、
# 重试新开会话重发完整提示词、自动删旧会话和旧标签页、译后清洗、语义 [BR] 断行、纯文本（多模态关闭）
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via gemlatch --inpaint --preset chinese_png
```

#### 常用自定义参数

```powershell
# 自定义每批 8 页 + 降级后每页最多重试 2 次 + 指定自定义提示词
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" `
  --via gemlatch --batch-pages 8 --max-retries 2 `
  --prompt-file "D:\manga-translator-gpu-v3.0\manga-translator-ui\dict\my_prompt.yaml" `
  --inpaint --preset chinese_png

# 开启多模态视觉上下文（把当前页压缩为 <=1280px JPEG 一并发给 Gemini Web，默认关闭）
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via gemlatch --multimodal --inpaint --preset chinese_png

# 只做到提取 + 翻译 + 修图（不渲染成图，方便直接用桌面 Qt 编辑器手动嵌字润色）
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via gemlatch --inpaint --no-render

# 保留 Gemini 聊天记录（不自动删除旧会话与结束会话）
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via gemlatch --no-delete-old-chat --inpaint --preset chinese_png

# 切回旧版全本串行模式
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via gemlatch --no-concurrent --batch-pages 5 --inpaint --preset chinese_png
```

### 2. 使用直连 API / 本地模型（`--via cmd`）或内置翻译器（`--via builtin`）

```powershell
# --via cmd：把 Compact TSV 交给外部脚本的 stdin，脚本向 stdout 输出翻译后的 TSV
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via cmd --translate-cmd "python my_api_translator.py" --inpaint --preset chinese_png

# --via builtin：直接调用 config/config.json 里配置的翻译器
cli-anything-manga-translator --json pipeline run "D:\manga\你的漫画目录" --via builtin --inpaint --preset chinese_png
```

### 3. 分步工作流（适合精细控制或手动改字）

```powershell
# 1. 创建项目并运行 GPU 检测 + OCR + 掩膜提取
cli-anything-manga-translator --json project new "D:\manga\ch01" -o "D:\manga\ch01\manga_translator_work\cli_project.json"
cli-anything-manga-translator --json --project "D:\manga\ch01\manga_translator_work\cli_project.json" extract run

# 2. 导出低 Token Compact TSV（默认只导未翻译气泡、跨页 #D 去重、跳过纯标点）
cli-anything-manga-translator --json --project "D:\manga\ch01\manga_translator_work\cli_project.json" text export -o "D:\manga\ch01\manga_translator_work\raw.tsv"

# 3. 翻译后写回 JSON（自动执行 OpenCC 简繁清洗并移除会导致覆盖的 stale originals/*_original.*）
cli-anything-manga-translator --json --project "D:\manga\ch01\manga_translator_work\cli_project.json" text apply "D:\manga\ch01\manga_translator_work\translated.tsv"

# 4. 掩膜复用修图与渲染成图
cli-anything-manga-translator --json --project "D:\manga\ch01\manga_translator_work\cli_project.json" render inpaint
cli-anything-manga-translator --json --project "D:\manga\ch01\manga_translator_work\cli_project.json" render run --preset chinese_png
```

### 4. 查看任务进度与日志

```powershell
# 方式一：查看整本进度统计（Agent 并发模式可用 translate agent-status 查看后台三路实时状态）
cli-anything-manga-translator --project "D:\manga\ch01\manga_translator_work\cli_project.json" project status
cli-anything-manga-translator --project "D:\manga\ch01\manga_translator_work\cli_project.json" translate agent-status

# 方式二：实时滚动查看最新 JSONL 事件日志
$log = Get-ChildItem ".\result\cli_*.jsonl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
Get-Content $log.FullName -Wait -Tail 20

# 方式三：直接打开 <漫画目录>\Chinese\ 查看实时渲染出的成图
```

### 5. 运行单元测试

```powershell
python -m pytest agent-harness/cli_anything/manga_translator/tests/test_core.py -v
```

---

## 三、CLI 参数速查表

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--via / --mode` | 由 `config/cli_config.json` 决定（GitHub 模板默认 `agent`） | 翻译通道：`agent`（Agent 自翻译）/ `gemlatch` / `api`（直连桌面端 API）/ `cmd` / `builtin` |
| `--api-provider` / `--api-model` / `--api-base` | 跟随桌面端 `.env` + `config.json` | `--via api` 模式下临时覆盖桌面端 API 提供商（`openai`/`gemini`/`sakura`）、模型或接口地址 |
| `--self-translate / --no-self-translate` | 由 `config/cli_config.json` 决定 | 启用 Agent 自翻译模式（与 `--via gemlatch` 及 GemLatch 专属参数严格互斥） |
| `--concurrent / --no-concurrent` | `concurrent` | 启用三路并发流水线（`gemlatch`、`api`、`agent` 均默认开启；`agent` 模式通过本地常驻 GPU 守护进程实现边翻边提边渲染） |
| `--daemon-idle-timeout` | `600` | `agent` 并发模式下后台 GPU 守护进程空闲自动退出释放显存的秒数（默认 600 秒） |
| `--batch-pages` | `5` | 每批合并发送的页数；失败/风控时自动降级为逐页发送 |
| `--max-retries` | `3` | 单页失败/漏行/拒答时的独立重试次数 |
| `--prompt-file` | `dict/日漫翻译提示词.yaml`（存在时） | 自定义提示词路径（只读，不读取也不写回术语表），传 `""` 可禁用默认提示词 |
| `--glossary` | 空（不加载） | 指定 `dict/glossaries/` 下的独立术语表名称或路径；不传则从空白开始 |
| `--extract-glossary / --no-extract-glossary` | 跟随 `config.json` | 翻译过程中自动提取新人名/专有名词并在本次会话内供后续批次使用 |
| `--save-glossary / --no-save-glossary` | `no-save-glossary` | 默认翻译完成后销毁临时术语表；开启后保存到 `dict/glossaries/<名称>.yaml` |
| `--save-glossary-name` | 漫画目录名 | 开启 `--save-glossary` 时自定义保存文件名 |
| `--prompt-refresh-every` | `30` | 每 N 个真实发送批次刷新一次完整提示词（`0` = 仅第 1 批） |
| `--semantic-linebreak / --no-semantic-linebreak` | 跟随 `config.json` | 启用 `[BR]` 语义断行标记 |
| `--multimodal / --no-multimodal` | `no-multimodal` | 是否附加压缩页面图给 Gemini Web |
| `--delete-old-chat / --no-delete-old-chat` | `delete-old-chat` | 新开会话时删旧会话/关旧标签页，结束时删除最后一条会话 |
| `--skip-on-refusal / --no-skip-on-refusal` | `skip-on-refusal` | 重试耗尽后跳过该页（不渲染）继续处理后续页 |
| `--inpaint / --no-inpaint` | `inpaint` | 渲染前执行掩膜复用修图 |
| `--render / --no-render` | `render` | 是否输出最终渲染图片 |
| `--preset` | `chinese_png` | 渲染预设（默认输出 PNG 至 `<漫画目录>/Chinese/`） |
| `--port` / `--cdp-port` | `3006` / `9333` | GemLatch 网关端口与浏览器 CDP 调试端口 |

---

## 四、常见问题与排查

1. **退出码 `10`（`gateway_unreachable`）**：本地 GemLatch 网关（`http://127.0.0.1:3006/health`）未启动或未加 `--enable-delegate`。
2. **退出码 `4`（`needs_human`）**：Edge/Chrome 调试窗口中出现登录、验证码或 Allow/Deny 确认卡片，请人工处理后再重跑（支持自动断点续跑）。
3. **退出码 `12`（`cdp_unavailable`）**：CDP 调试端口（默认 `9333`）不可达或 WebSocket 异常，重启调试浏览器即可。
4. **`guardian_agent_3p_mcp_sensitive_info_policy`**：Google 对第三方 MCP 工具返回值的内容策略拦截。CLI 已内置识别并会自动降级逐页重试/跳过；如需彻底避免该策略限制，建议改用 `--via cmd`（直连 API 或本地模型）或 `--via builtin`。
5. **WorkBuddy 没刷出新技能**：完全退出（包括系统托盘图标）并重启 WorkBuddy 以刷新 `.skill-list-cache.json`，然后新开对话。

---

## 五、开源协议与致谢

- 上游项目：[hgmzhn/manga-translator-ui](https://github.com/hgmzhn/manga-translator-ui)
- 委派网关：[DicSeek/gemlatch](https://github.com/DicSeek/gemlatch)
- CLI 架构参考：[CLI-Anything](https://github.com/HKUDS/CLI-Anything)
