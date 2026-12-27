<div align="center">

<img src="assets/app_icon.png" alt="PaperTranslator Logo" width="96" height="96" />

# 科研论文双语翻译工具 · PaperTranslator

**面向 Windows 的本地科研论文双语对照翻译桌面工具**  
原版式双栏排版 · 公式图表无损保护 · 扫描件离线 OCR · 专业术语表 · Zotero 7–10 / Mendeley 联动 · 应用内增量更新

[![Release](https://img.shields.io/github/v/release/876679875/PaperTranslator?style=flat-square&color=1f6feb)](https://github.com/876679875/PaperTranslator/releases)
[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078d4?style=flat-square)](https://github.com/876679875/PaperTranslator/releases)
[![Python](https://img.shields.io/badge/python-3.12-3776ab?style=flat-square)](https://www.python.org/)
[![Engine](https://img.shields.io/badge/engine-babeldoc%20%2B%20RapidOCR-0f766e?style=flat-square)](https://github.com/Byaidu/PDFMathTranslate)
[![License](https://img.shields.io/github/license/876679875/PaperTranslator?style=flat-square&color=d97706)](LICENSE)

</div>

---

## 核心特性

- **原版式双语对照，公式与图表不错位**
  - 基于 `babeldoc 0.7.1` 直连流式翻译内核，支持 **左右并排双语** 与 **逐页交替双语** 两种对照模式，同时可选保留纯中文译本。
  - 自动识别并保护数学公式、编号、图表区域与页眉；默认跳过参考文献并保留英文原文，显著提速省费且便于核对引文。
- **扫描版 PDF 三级自适应处理（内置离线 OCR）**
  - **原生电子版 PDF**：直连解析，不走 OCR，保证最高排版精度。
  - **双层扫描版 PDF**：自动识别并启用扫描件兼容排版模式。
  - **纯图片扫描版 PDF**：先调用内置离线 **RapidOCR（PP-OCRv6 ONNX）** 写入坐标对齐的不可见文字层，再自动完成双语翻译，无需单独安装外部 OCR 软件。
- **多模型引擎开箱即用，带限速与熔断保护**
  - 内置免 Key Google 翻译、国内直连免费大模型、高性价比商业大模型及本地 Ollama 断网方案，支持一键拉取 `/models` 列表与接口连通性测试。
  - 针对外网接口内置 5 秒硬超时快速预检；针对 Gemini 免费层内置平滑限速；遇到欠费（402）、密钥无效（401）、每日配额用尽（RPD）等错误自动熔断并输出通俗中文诊断。
- **自定义学科专业术语库**
  - 支持多套 CSV 术语表（`source,target,tgt_lng`）独立管理、勾选组合生效、表格可视化编辑与导入导出。
  - 安装版术语表保存在独立用户目录，**软件在线升级与重装不会覆盖任何自定义术语库**。
- **文献管理工具深度联动**
  - **Zotero 7–10**：附带专用插件（`.xpi`），支持在 Zotero 内右键论文一键发往桌面翻译，翻完自动将双语 PDF 挂回原条目；也支持在桌面端只读扫描 Zotero 分类目录批量入队。
  - **Mendeley**：支持自动探测本地 PDF 库、还原真实论文标题并批量入队，译文默认导出至「文档\Mendeley双语译文」。
- **应用内实时增量更新**
  - 启动自动静默检查更新，也可随时点击主窗口右上角 **「检查更新」** 手动核查。
  - 常规业务更新仅需拉取 **约 20 MB 的轻量增量包（`Update.exe`）**，同时更新主程序与翻译核心子进程；底层运行库或内置模型变动时自动切换完整安装包（`Setup.exe`）。
  - 下载过程支持多节点 256 KB 并发测速择优、4 线程动态分片、滑窗低速热切，以及下载后与启动安装前双重 SHA-256 强制校验。

---

## 下载、安装与在线升级

### 首次安装
1. 前往 [GitHub Releases](https://github.com/876679875/PaperTranslator/releases) 下载最新版的 **`PaperTranslator-vX.Y.Z-Setup.exe`**。
2. 双击运行安装向导（默认安装至 `C:\Program Files\PaperTranslator`）。安装包已内置离线 RapidOCR 模型、版面识别模型与 12 套核心科研中英文字体，首次翻译中英文无需额外下载大文件。
3. 安装完成后双击桌面 **「科研论文双语翻译工具」** 图标即可使用。

### 在线自动升级
- 在软件右上角点击 **「检查更新」**，发现新版本后点击 **「立即下载并安装」**，程序会自动测速下载、校验 SHA-256、退出旧进程、静默覆盖安装并重新启动新版。
- 如需手动指定国内加速节点，可在 **「4. 模型接口与设置 → 软件更新与下载加速 → 更新镜像源」** 填写自定义 HTTPS 加速前缀（留空时自动在内置镜像与 GitHub 官方直连之间测速择优）。

### 用户数据与术语库位置说明
- 安装版的用户配置（`config.json`）、所有自定义术语表（`glossaries/`）与运行缓存统一保存在：
  ```text
  %LOCALAPPDATA%\PaperTranslator
  ```
- **后续在线升级（不论增量包还是完整包）均不会修改或覆盖 `%LOCALAPPDATA%\PaperTranslator` 下的配置与术语库**。
- 若你之前使用的是早期免安装压缩包，首次改用安装版后，只需在「3. 专业术语表」点击「导入 CSV」导入旧术语表（或将旧目录 `data/glossaries/` 复制到 `%LOCALAPPDATA%\PaperTranslator\glossaries\`），此后升级将永久保留。

---

## 内置翻译引擎一览

可在 **「4. 模型接口与设置」** 自由切换或新建方案（API Key 仅保存在本机，且子进程运行时不暴露在系统命令行中）：

| 预设方案 | 默认模型 | 特点与适用场景 |
| --- | --- | --- |
| **Google 免费翻译** | `google-free` | 免 Key 开箱即用，适合快速预览（需可访问外网） |
| **DeepSeek（推荐首选）** | `deepseek-chat` | 国内直连，学术译文自然流畅，性价比极高 |
| **Anthropic Claude** | `claude-haiku-5-5` | 原生 `/v1/messages` 协议支持，长难句理解精准 |
| **Google Gemini（免费 / 付费）** | `gemini-3.5-flash-lite` / `gemini-3.8-flash` | 免费层自动平滑限速防 429，付费层支持高并发 |
| **OpenAI 官方 / 中转站** | `gpt-4o-mini` | 支持填写任意 OpenAI 兼容中转 Base URL |
| **阿里云百炼（通义千问）** | `qwen-plus` | 国内直连，支持 `qwen3.8-flash` 等新模型 |
| **月之暗面 Kimi** | `kimi-k3.1-pro-highspeed` | 国内直连，长上下文学术文本连贯度高 |
| **智谱 AI · BigModel（含免费）** | `glm-4-flash` | 国内直连免费额度，无外网代理时零成本首选 |
| **火山方舟（豆包）** | `doubao-seed-2-0-lite` | 国内直连，低延迟大吞吐 |
| **腾讯混元（Hunyuan）** | `hy4-flash` | 国内直连，多语言学术翻译稳定 |
| **OpenRouter（多模型聚合）** | `google/gemini-3.8-flash` | 一把 Key 自由切换全球主流模型 |
| **硅基流动（含免费）** | `Qwen/Qwen2.5-7B-Instruct` | 国内直连，注册即可免费调用 |
| **本机 Ollama / 自定义** | `qwen2.5:14b` | `http://127.0.0.1:11434/v1`，API Key 留空，完全断网离线翻译 |

---

## 文献管理软件联动

### Zotero（7–10）联动
1. 打开 Zotero，点击顶部菜单 **「工具 → 插件 → 右上角齿轮 → Install Add-on From File」**。
2. 选择安装目录下的 `zotero-plugin/paper-translator-zotero7.xpi` 完成安装。
3. 保持桌面工具运行，在 Zotero 中右键任意带 PDF 附件的论文点击 **「双语翻译 PDF（发送到桌面工具）」**，翻译完成后双语 PDF 自动挂载回原条目。
4. 也可以在桌面工具第 2 页 **「Zotero 文献库」** 只读扫描分类目录并勾选批量入队。

### Mendeley 联动
1. 切换到第 2 页 **「Mendeley 联动」**，点击 **「扫描 Mendeley PDF」** 自动探测本地库并还原真实论文标题。
2. 勾选论文批量加入翻译队列；双语译文默认输出到「文档\Mendeley双语译文」，避免污染 Mendeley 内部缓存目录。

---

## 常见问题（FAQ）

<details>
<summary><b>Q1：点击“检查更新”升级软件时，我自建的术语库和 API 配置会被覆盖吗？</b></summary>

不会。安装版的所有配置（`config.json`）与专业术语表（`glossaries/*.csv`）均独立存放在 `%LOCALAPPDATA%\PaperTranslator`，与程序安装目录 `C:\Program Files\PaperTranslator` 完全分离。无论增量更新还是完整覆盖安装，都不会改动你的个人术语表与 API 配置。
</details>

<details>
<summary><b>Q2：没有外网代理（梯子）能直接用吗？</b></summary>

可以。打开「4. 模型接口与设置」，切换至 **DeepSeek**、**智谱 AI（`glm-4-flash` 免费）**、**硅基流动**、**通义千问** 或本机 **Ollama** 均可国内直连使用。
</details>

<details>
<summary><b>Q3：老旧扫描版 PDF 能翻译吗？</b></summary>

可以。程序会自动区分原生电子版、双层扫描版与纯图片扫描版：纯图片扫描件会自动调用内置离线 RapidOCR（PP-OCRv6）先识别出坐标对齐的文字层，再完成双语对照排版。
</details>

<details>
<summary><b>Q4：应用内更新下载慢或连不上 GitHub 怎么办？</b></summary>

程序下载安装包前会自动并发测速内置国内加速节点与 GitHub 官方直连并择优启用，中段掉速还会自动热切线路。如果当前网络环境均不稳定，可在「4. 模型接口与设置 → 更新镜像源」填入你常用的 HTTPS 加速前缀，或点击更新弹窗中的「打开 Release 页」通过浏览器下载。
</details>

---

## 本地开发与自动化发版

### 从源码运行与测试
```powershell
# 1. 使用 uv 安装严格锁定的运行与开发依赖（Python 3.12）
uv sync --locked --group dev

# 2. 启动桌面端
uv run python app.py

# 3. 运行单元测试
uv run pytest tests/ -v
```

### 发布新版本

#### 方式一：GitHub Actions 全自动构建发布（推荐）
1. 同步更新 `src/config.py`（`APP_VERSION`）、`pyproject.toml`、`version_info.txt` 中的版本号，并在下方 `## 更新日志` 补写 `### vX.Y.Z` 条目（若底层依赖或内置模型变化，同步递增 `RUNTIME_REVISION`）。
2. 提交推送至 `main` 后打标签推送：
   ```powershell
   git tag -a v1.5.6 -m "PaperTranslator v1.5.6"
   git push origin v1.5.6
   ```
3. GitHub Actions（`windows-latest`）会自动完成单测、重建 Zotero XPI、拉取离线 RapidOCR 模型与 12 套中英文字体、通过 Inno Setup 6 编译 `Setup.exe` 与 `Update.exe`、发布 GitHub Release、回写 `latest.json` 到 `main` 分支并刷新 jsDelivr 缓存。

#### 方式二：本地打包
安装 [Inno Setup 6](https://jrsoftware.org/isinfo.php)（`winget install JRSoftware.InnoSetup`）后运行：

```powershell
uv run python build_release.py --version 1.5.6 --update-manifest
```

若仅需生成本地免安装压缩包，可追加 `--portable-zip` 参数。

---

## 更新日志

### v1.5.6

- **深度代码审计与稳定性全面加固（修复 47 项高/中/低风险隐患）**：
  - **数据与配置保护**：修复勾选「输出到 Mendeley 双语导出目录」后重启时在表单未加载完成前触发保存清空 API Key 的高危隐患；增强配置文件容错与异常备份；安装器覆盖升级改为唯一备份目录并在安装中断时自动回滚恢复旧运行库。
  - **专业术语表真正生效**：修复默认简体中文（`zh`）与 `BabelDOC`（`zh-CN`）语言代码不一致导致中文术语表被静默过滤的问题；兼容无表头 CSV 导入、路径含英文逗号，并隔离只读官方示例模板防止开发者编辑混入发布包。
  - **参考文献、页眉与扫描件 OCR 精修**：修复 `Results and Discussion` / `Materials and Methods` 章节标题被误判为作者页眉、正文单条 DOI 被误判为参考文献、页中通栏 `References` 顺序错乱等问题；在界面新增「跳过参考文献与页眉」开关；修复旋转 PDF 坐标错位与中文 OCR 写入乱码，混合文档含空白图片页不再阻断正常页面翻译；支持不同服务商同名模型缓存隔离与俄语等全 Unicode 译文校验。
  - **翻译队列、历史与 Zotero 联动加固**：严格按源文件名边界与目标语言匹配译文防跨论文误关联；密钥彻底与命令行参数分离；队列任务原子领取与单篇异常兜底防重复执行或卡死；修复翻译历史刷新残留选中行防误删、支持单语译文回退搜索；加固本地桥接防浏览器 CSRF / DNS 重绑定与任务枚举（100% 兼容现有 Zotero 插件）并校验 Zotero 附件路径边界。
  - **自动更新可靠性升级**：检查更新与测速改用守护线程防阻塞静默安装退出、强制校验等待官方 API 确认、跳过已死镜像、防止分片连续热切丢片、混源哈希失败保底官方源独立重试，并增加下载逐跳 HTTPS/内网地址校验与安装前真实 Worker PID 检测。

### v1.5.5

- **检查更新提速至 0.2~2 秒（告别 30+ 秒卡顿）**：
  - 将检查更新改为多官方受信任节点并发竞速（`cdn.jsdelivr.net`、`raw.githubusercontent.com`、`api.github.com`）并收紧单连接超时与总墙钟上限，彻底避免直连 `raw.githubusercontent.com` 多 IP 累加超时拖慢几十秒；全程不降低官方源安全校验等级。

### v1.5.4

- **极轻量秒级增量更新架构（常规更新包由 31.6 MB 缩减至约 1.2 MB）**：
  - 将应用纯业务源码独立拆分至 `_internal/app_code/`，后续常规小版本迭代仅需下发约 1.2 MB 增量补丁（不再重复传输 30 MB 第三方依赖字节码）。
  - 因本次调整了底层打包布局，`RUNTIME_REVISION` 递增至 `3`（旧版升级至 `v1.5.4` 将自动完成一次完整包迁移，之后所有小版本更新均为约 1.2 MB 秒更）。
- **大幅提速并加固应用内在线更新下载**：
  - 替换内置加速节点池为实测高速稳定节点（`edgeone.gh-proxy.org`、`cdn.gh-proxy.org`、`hk.gh-proxy.org`、`gh-proxy.com`），移除已失效的 `ghfast.top`。
  - 修复测速失败节点被误判为未测速备选线路、导致在唯一存活线路上触发低速切线而报错失败的缺陷，同时避免重复尝试已失败的热切节点。
- **静默最小化到系统托盘**：
  - 移除关闭窗口最小化到托盘时的 Windows 系统通知气泡提示，隐藏更清爽不打扰。

### v1.5.3

- **新增系统托盘常驻与最小化到托盘**：
  - 点击主窗口关闭按钮时默认隐藏到右下角系统托盘，保持后台批量翻译与 Zotero 插件本地桥接持续运行；单击或双击托盘图标恢复主界面，右键菜单支持打开主界面、检查更新与彻底退出。
  - 在「4. 模型接口与设置」中新增关闭行为开关，可自由选择关闭窗口时最小化到托盘或直接退出。
- **修复「5. 翻译历史」按钮点击误报并新增「打开原文」**：
  - 修复选中历史记录后点击「打开译文」「打开所在目录」「重新加入队列」「删除选中」错误提示“请先选中一条历史记录”的问题。
  - 工具栏新增独立的「打开原文」按钮，方便直接对照原版 PDF。
- **大幅改进参考文献与页眉跳过识别**：
  - 新增基于 PDF 版面坐标预扫描的参考文献与重复页眉/页脚识别机制，精准跳过数字点号格式（如 `1. Author A, ...`）、双栏跨页续段、无年份专利/标准文献以及无年份卷期页眉（如 `Roiser et al. 335`、`336 International J of Engine Research 25(2)`），同时不误伤正文与 `References` 标题本身。
- **修复 Mendeley 标题自动还原失效**：
  - 修复 `v1.5.2` 打包瘦身误排除主程序 `PyMuPDF` 依赖导致 Mendeley UUID 文件名无法提取真实论文标题的回归问题，并增强对 32 位无横线十六进制文件名的识别。
- **修复数字输入框增减箭头图标缺失**：
  - 为并发 QPS、单次请求超时与桥接端口的 `QSpinBox` 补全清晰抗锯齿上下箭头按钮与悬停/禁用态样式。

### v1.5.2

- **大幅瘦身安装包与增量更新包体积（保持快速解压体验不变）**：
  - 消除 PyInstaller 双入口重复打包：GUI 主程序不再冗余打入翻译内核与科学计算库字节码，主程序体积由 25.6 MB 缩减至数 MB，后续轻量增量更新包（`Update.exe`）体积同步显著缩小。
  - 移除 PDF 翻译不使用的 OpenCV FFmpeg 视频编解码库（节省约 39 MB 解压体积），保持图像处理与扫描件离线 OCR 零影响。
  - 精简内置字库至 12 套核心科研中英文字体（保留思源宋体/黑体与 Noto Serif/Sans 全族，移除霞鹜文楷与 GoNotoKurrent 节省约 53 MB），并将中英文 fallback 字体族重定向至内置字体，确保翻译中英文依然完全离线开箱即用。
  - 底层打包布局优化，`RUNTIME_REVISION` 递增至 `2`（已安装旧版点击「检查更新」将自动拉取瘦身后的完整安装包并清理旧运行库冗余文件）。

### v1.5.1

- **全面升级 API 服务商预设与参数控制（对齐 FormulaOCR 体验）**：
  - 新增 **Anthropic Claude**（原生 `/v1/messages` 协议支持）、**月之暗面 Kimi**、**火山方舟（豆包）**、**腾讯混元（Hunyuan）** 与 **OpenRouter** 预设，各服务商独立保存 API Key、Base URL、模型、思考强度、并发 QPS 与超时时间，切换互不覆盖；已配 Key 的服务商在下拉框直接标注 `✓ 已配 Key`。
  - 新增 **思考强度**（默认 / 关闭思考 / 低 / 中 / 高）与 **单次请求超时（10–300 秒）** 配置，按服务商规范注入思考参数，遇到不支持思考参数的模型自动降级回退不报 400 错误。
  - 升级连通性测试与模型检测：返回响应耗时（ms）与分类中文错误诊断（401 密钥无效、402 欠费、403 无权限、404 模型/地址错、429 限流等）。
- **新增「5. 翻译历史」本地持久化与展示页签**：
  - 使用本地 SQLite（`%LOCALAPPDATA%\PaperTranslator\history.db`）持久化每次论文翻译记录（时间、标题、来源、引擎/模型、状态、耗时、译文与原文件路径），在线升级绝不丢失。
  - 支持关键词实时搜索、状态筛选、多选删除、清理失败记录、双击直接打开双语译文或原版 PDF、右键打开所在目录以及一键「重新加入队列」。

### v1.5.0

- **新增应用内自动检查更新与轻量增量升级**：
  - 接入 GitHub Releases 实时版本检测（直连 GitHub Raw，自动回退 jsDelivr CDN 与 Releases API 兜底）。
  - 支持多节点 256 KB 并发测速择优、4 线程动态分片下载、低速自动切线及下载后与启动安装前双重 SHA-256 强制校验。
  - 双包分层升级：业务更新仅推送轻量增量包（同时覆盖主程序与 `_internal/pbt_worker.exe`），底层依赖或内置模型变动时通过 `RUNTIME_REVISION` 自动切换完整安装包。
- **安装目录与用户数据彻底解耦**：
  - 安装版默认部署至 `C:\Program Files\PaperTranslator`，用户配置、术语表与运行缓存独立保存于 `%LOCALAPPDATA%\PaperTranslator`，升级覆盖绝不丢失个人配置与自建术语库。
  - 内置 `babeldoc` 版面模型与 15 个常用中英文字体独立存放于只读预置缓存目录，首次运行按需原子补齐到用户可写目录。
- **安全加固与开源工程化**：
  - 翻译子进程 API Key 改由专用环境变量传递并即时清除，不再出现在系统进程命令行；接口检测禁止跨源重定向携带 `Authorization` 头；本地 Zotero 桥接移除通配 CORS 并拒绝 UNC 路径。
  - 新增 Inno Setup 6 完整安装与增量更新脚本、GitHub Actions 全自动构建发布流水线及 27 项自动化单元测试。

---

## 开源协议与致谢

本项目基于 [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE) 开源，与核心排版翻译引擎 `babeldoc` 许可条款保持一致。

感谢以下优秀开源项目：
- [babeldoc / PDFMathTranslate](https://github.com/Byaidu/PDFMathTranslate)（AGPL-3.0）
- [PySide6 / Qt for Python](https://www.qt.io/qt-for-python)（LGPL-3.0）
- [RapidOCR](https://github.com/RapidAI/RapidOCR)（Apache-2.0）
