# manga-translator-ui-cli

> 基于 [hgmzhn/manga-translator-ui](https://github.com/hgmzhn/manga-translator-ui)（MTU）深度改造而来的 **Agent-Native 漫画翻译 CLI 套件 + 桌面端零侵入增强版**。
>
> 当前已同步上游 MTU `main` 至 **`f811b58b`**（2026-12-15）。

本项目在不破坏上游 MTU 引擎能力的前提下，将其封装为可供 AI Agent（Antigravity、WorkBuddy、Claude Code、Cursor 等）一键驱动的低 Token 命令行工具 `manga-translator-ui-cli`，同时在桌面端 Qt UI 中通过零侵入插件补充了大量高频实战功能。

---

## 基于 MTU 做了哪些改造？

### 1. Agent 原生 CLI 与三阶段页级并发流水线（`agent-harness/`）
- **GPU 车道 ⇄ 翻译车道并行**：常驻单进程 GPU Worker 整本只加载一次检测/OCR/LaMa 模型，严格单线程独占显存防 OOM；提取完第一批立刻送翻，在等待翻译的空档继续提取后续页，**每翻完一页优先渲染成图到 `<漫画目录>/Chinese/`**。
- **超低 Token Compact TSV 协议**：软件本地负责 GPU 检测、OCR、掩膜提取、修图与渲染，仅将极简 TSV 文本外包给翻译模型（支持跨页 `#D` 去重、增量译文缓存复用、自动跳过纯标点）。
- **多通道翻译（含独立全局 CLI 配置文件 `config/cli_config.json`）**：
  - `--via agent` / `--self-translate`（GitHub 模板 `config/cli_config.example.json` 默认开启）：**无需 GemLatch**，同样支持**三路并发流水线**（后台常驻轻量级本地 GPU 守护进程 `AgentGpuDaemon`：`urgent_extract > render > prefetch_extract` 优先级调度、10 分钟空闲自动退出释放显存），提取完第 1 批立刻交由 Agent 翻译，后台持续预提取后续页，每次 `translate agent-submit` 非阻塞入队渲染并秒领下一批，支持 `translate agent-status` 查看实时三路进度；
  - `--via gemlatch`（与 `--self-translate` 严格互斥）：通过 [GemLatch](https://github.com/DicSeek/gemlatch) 外包给 Gemini Web，主 Agent 极低 Token 消耗；
  - `--via api`（**直接复用桌面端 API 配置**）：自动继承桌面端 `.env` + `config/config.json` + 多 Key 故障转移/轮换 + `custom_api_params.json` + RPM 限流（支持 OpenAI/兼容中转站、Gemini、Sakura），同样走三路并发流水线、Compact TSV、多页分批+失败降级逐页与阅后即焚临时术语表；可用 `translate check-api` 脱敏自检；
  - `--via cmd`：对接任意外部脚本 / 本地自定义命令；
  - `--via builtin`：直接调用 `config/config.json` 内置翻译器；
  - 可用 `manga-translator-ui-cli config cli-show` / `config cli-set via gemlatch|agent|api` 随时切换本机默认模式（配置存于 `.gitignore` 排除的 `config/cli_config.json`）。
- **自定义多页分批 + 遇风控自动降级逐页**：
  - 默认每批合并 **5 页**发送（`--batch-pages 5`，可自定义）；
  - 若某批触发审核/风控、漏行或非致命失败，先保底保存并渲染已成功的页，其余页**自动降级为一页一页单独发送**；
  - 单页独立重试次数默认 **3 次**（`--max-retries 3`，可自定义），每次重试自动**新开干净会话 + 重发完整提示词/术语表/`[BR]` 断行规则**；重试耗尽后自动跳过该页（不渲染日文/白框图）继续处理整本。
- **自动清理浏览器旧标签页与旧会话**：每次新开会话以及整本翻译结束时，通过 Chrome/Edge CDP 精准删除本次任务创建的 Gemini 侧边栏会话并关闭旧标签页（`--delete-old-chat`，默认开启），绝不误删个人其他历史对话。
- **实用细节拉满**：
  - 自动译后清洗（OpenCC 简繁转换 + 去除句末多余句号）；
  - **分镜/格子感知阅读顺序**：通过 OpenCV 白边外轮廓识别漫画分镜格，使用递归 **XY-cut** 先按分镜格排 RTL、再在格内按动态横排容差排气泡（保留原 ID 写回，并按分镜跨度自适应格外部气泡归属阈值；无 `cv2` 或未检出多格时自动平滑降级）；
  - **译后 QA 质检**：流水线收尾自动扫描**空译文**（跳过纯标点源文本）与**残留日文假名**（排除中文人名间隔号 `・` 避免误报，`target_lang=JPN` 自动跳过假名检查），结果写入 `qa_report` 与 JSONL 日志，也可随时用 `manga-translator-ui-cli text qa [--strict]` 单独检查；
  - **环境自检 `doctor`**：一键排查 Python/Conda、仓库结构、依赖包、PyTorch/CUDA 与显存、CLI/桌面端配置、模型目录、脱敏 API 状态及 GemLatch 连通性；
  - **纯文本连贯性增强**（全通道通用）：默认采用内置 `dict/system_prompt_hq.yaml`、多轮/滑动上文回顾（`--context-size`，默认跟随 `config.json` 前 3 页）、跨气泡连句与说话人口吻约束，并关闭静态死缓存（全部台词均在完整语境下现翻）；
  - 语义 `[BR]` 智能断行（自动跟随 `config.json` 与 `dict/system_prompt_line_break.yaml`）；
  - 可选多模态视觉上下文（`--multimodal`，默认关闭；开启后附带 ≤1280px 压缩页图）；
  - 全流程实时 JSONL 日志（`result/cli_pipeline_*.jsonl`、`result/cli_gemlatch_*.jsonl`、`result/cli_worker_*.log`）与天然断点续跑。

### 2. 提示词与术语表 / 自动提取彻底解耦（CLI + 桌面端双端支持）
- **提示词只读不写**：`dict/*.yaml` / `dict/*.json` 仅提供翻译规则（`system_prompt`），不再混入旧术语表，也绝不会被自动提取写脏。
- **独立术语表目录**：统一存放在 `dict/glossaries/<名称>.yaml`（6 分类标准结构，已纳入 `.gitignore` 防止隐私泄露）。
- **默认阅后即焚 + 可选保存/加载**：
  - 开始翻译时可选加载某份独立术语表，不选则**默认为空**；
  - 翻译中自动提取的新人名/专有名词仅在本次会话内存中跨批次共享，保证整本译名一致；
  - 翻译结束后**默认自动销毁**；开启「保存术语表」开关（CLI `--save-glossary` / 桌面端开关）才会落盘保存。

### 3. 桌面端 Qt UI 零侵入增强插件（`local_plugins/custom_enhancements.py`）
- **输出到 `<原图目录>/Chinese/` 开关**：一键切换输出路径，并自动防止文件夹递归扫描套娃；
- **常用字体 MRU 快捷菜单**：记录最近使用的字体（最多 10 个）并支持悬停实时预览，同时保留原生字体下拉框顺序；
- **字体净化磁盘缓存**：缓存带 `[toolbox]` 方括号的字体解析结果，大幅加快启动速度；
- **批量 6 属性样式复制粘贴**：在编辑器中 `Ctrl+C` / `Ctrl+V` 一键将字体、字号/颜色、描边颜色、描边宽度、行间距、字间距批量复制到多个文本框（支持单步撤销）；
- **扩展本地 OCR 模型**：零侵入挂载 `hayai_ocr_v2_7`（FP16 加速优化）与 `baberu_ocr`；
- **翻译主页独立术语表控制条**：与提示词解耦的术语表下拉框 + 保存开关 + 文件名输入框。

### 4. 已同步上游 MTU 最新特性（至 `f811b58b`）
- **全新检测器 `koharu_layout_highres`**：漫画版面实例分割检测、连体气泡凹口切弦与距离分水岭切缝、黑底气泡防外背景串入、倾斜文本旋转框估算、原图像素级字形拟合防切字扩框、基于字形投影估算行/列数适配 AI 断句；
- **Hayai OCR v2.7 Supernova**：升级 Hayai OCR 并重命名选项为 `hayai_ocr`，新增超大块分片识别、48px 测色优化及空白文本框防无限重试；
- **修图与稳定性**：逐块修复裁窗收敛到固定画布桶并按文本框合并、切换块尺寸清理 CUDA cuFFT 与分配器缓存；
- **翻译器与桌面端体验**：保留源语言改为统一按文字体系判定、修复切换提示词偶发卡顿与 `0xC0000005` 闪退、待翻译文件列表支持 `Ctrl+V` 粘贴文件与文件夹。

---

## 快速开始

> 完整部署步骤、GemLatch v0.8.0 配置、全部参数速查与排障请查看：**[CLI_DEPLOYMENT_AND_USAGE.md](CLI_DEPLOYMENT_AND_USAGE.md)**

### 1. 一键安装（推荐，Windows PowerShell）

```powershell
git clone https://github.com/KeeE-dor/manga-translator-ui-cli.git
cd manga-translator-ui-cli

# 自动创建/复用 Python 3.12 Conda 环境（无 Conda 自动回退 .venv）、走国内镜像、初始化配置并运行 doctor
.\install.ps1

# 可选参数示例：
.\install.ps1 -CudaVersion cpu -UseMirror:$false   # CPU 版，关闭国内镜像
.\install.ps1 -CliOnly                             # 仅安装轻量 CLI（不含 PyTorch/GPU 后端）
```

> 手动安装：
> ```powershell
> conda create -n manga-env python=3.12 -y
> conda activate manga-env
> pip install -r requirements.txt
> pip install -e ./agent-harness
> manga-translator-ui-cli doctor
> ```

### 2. 环境自检与译后 QA

```powershell
# 一键检查 Python/CUDA、依赖、配置、模型、API 与 GemLatch 状态（支持 --json）
manga-translator-ui-cli doctor

# 单独检查项目译文中的空译文与残留日文假名（--strict 有问题时返回退出码 2）
manga-translator-ui-cli --project "D:\manga\你的漫画目录\manga_translator_work\cli_project.json" text qa --strict
```

### 3. 一键翻译漫画（Agent 自翻译 / GemLatch 外包 / 直连 API）

```powershell
# 方式 A：Agent 自翻译模式（无需 GemLatch，GitHub 克隆后默认启用；与 --via gemlatch 互斥）
manga-translator-ui-cli --json pipeline run "D:\manga\你的漫画目录" --self-translate --batch-pages 5 --inpaint --preset chinese_png
# Agent 翻译完当前批 TSV 后提交，自动清洗写回 + 立刻修图渲染本批 + 领取下一批：
manga-translator-ui-cli --json --project "D:\manga\你的漫画目录\manga_translator_work\cli_project.json" translate agent-submit "<translated_batch.tsv>"

# 方式 B：GemLatch 并发外包模式（每批 5 页、遇风控降级逐页、单页重试 3 次、自动删旧会话/关旧标签页）
manga-translator-ui-cli --json pipeline run "D:\manga\你的漫画目录" --via gemlatch --inpaint --preset chinese_png

# 方式 C：直连 API 并发模式（100% 复用桌面端 .env / config.json / 多 Key 轮换，先自检再开跑）
manga-translator-ui-cli --json translate check-api
manga-translator-ui-cli --json pipeline run "D:\manga\你的漫画目录" --via api --inpaint --preset chinese_png

# 查看或修改本机 CLI 默认配置（config/cli_config.json）
manga-translator-ui-cli config cli-show
manga-translator-ui-cli config cli-set via gemlatch   # 或 agent
```

### 4. 接入 AI Agent（Antigravity / WorkBuddy / Claude Code）

将 `skills/manga-translator-ui-cli/SKILL.md` 复制到对应 Agent 的用户技能目录，重启或新开对话后直接对 Agent 说“帮我翻译 `<漫画目录>`”即可自动调用：
- Antigravity：`%USERPROFILE%\.gemini\config\skills\manga-translator-ui-cli\SKILL.md`
- WorkBuddy：`%USERPROFILE%\.workbuddy\skills\manga-translator-ui-cli\SKILL.md`
- 通用 `.agents`：`%USERPROFILE%\.agents\skills\manga-translator-ui-cli\SKILL.md`

### 5. 运行单元测试（已接入 GitHub Actions CI）

```powershell
python -m pytest agent-harness/cli_anything/manga_translator/tests/test_core.py -v
```

每次推送 `agent-harness/`、`local_plugins/`、`install.ps1` 或 CI 配置到 `main` 分支时，[`.github/workflows/cli-ci.yml`](.github/workflows/cli-ci.yml) 会自动在 `windows-latest` / Python 3.12 上运行全套轻量单测与 `doctor` 冒烟校验。

---

## 目录说明

- `agent-harness/`：PEP 420 规范的 `manga-translator-ui-cli` CLI 套件及 99 项核心单元测试
- `local_plugins/`：桌面端 Qt UI 零侵入增强插件（通过 `.pth` 自动挂载）
- `skills/`：可供各大 AI Agent 直接加载的 `SKILL.md`
- `install.ps1`：Windows 一键安装脚本（Conda/venv 自动检测、国内镜像、自检）
- `.github/workflows/cli-ci.yml`：CLI 轻量单测与冒烟 CI 工作流
- `CLI_DEPLOYMENT_AND_USAGE.md`：完整部署教程、GemLatch 配置与参数速查手册
- 其余目录：来自上游 [manga-translator-ui](https://github.com/hgmzhn/manga-translator-ui) 的核心检测/OCR/修图/渲染与 Qt 桌面端源码

---

## 致谢与协议

- 上游核心项目：[hgmzhn/manga-translator-ui](https://github.com/hgmzhn/manga-translator-ui)
- Web 委派网关：[DicSeek/gemlatch](https://github.com/DicSeek/gemlatch)
- CLI 架构参考：[HKUDS/CLI-Anything](https://github.com/HKUDS/CLI-Anything)
- 遵循上游项目的开源协议（详见 `LICENSE`）。
