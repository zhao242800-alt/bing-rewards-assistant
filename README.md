# Bing Rewards 自动化助手（Windows 国区轻量版）

[![Python](https://img.shields.io/badge/Python-3.13%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Runtime%20Deps-Zero%20(Stdlib%20Only)-107C10)](#核心特性)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?logo=windows&logoColor=white)](#环境要求)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](app/LICENSE)

一个面向 Windows 桌面端、**零第三方运行依赖（100% Python 标准库）** 的 Microsoft / Bing Rewards 自动化任务助手。  
通过原生 Chrome DevTools Protocol (CDP) 驱动本机已安装的 Microsoft Edge 独立配置目录，结合微软移动端 Rewards 接口与 Windows 原生系统托盘，实现**不抢键鼠、后台静默、支持锁屏持续运行、低风控拟人节奏**的日常积分任务闭环。

---

## 目录

- [核心特性](#核心特性)
- [支持任务一览](#支持任务一览)
- [环境要求](#环境要求)
- [快速开始（使用说明书）](#快速开始使用说明书)
- [版本更新与保留数据（免重新登录）](#版本更新与保留数据免重新登录)
- [界面与功能详解](#界面与功能详解)
- [参数设置说明](#参数设置说明)
- [防风控与锁屏运行建议](#防风控与锁屏运行建议)
- [隐私与本地安全](#隐私与本地安全)
- [项目目录结构](#项目目录结构)
- [常见问题 (FAQ)](#常见问题-faq)
- [开发与测试](#开发与测试)
- [免责声明](#免责声明)

---

## 核心特性

1. **零第三方运行依赖，极致轻巧**
   - 无需 `.venv`、无需 Playwright / Selenium / Node.js、无需 Pillow / pystray / requests。
   - 仅依赖系统自带的 Python 3.13+ 标准库与本机 Microsoft Edge，源码整体不足 250 KB。
   - 专属 Edge 关闭时自动清理临时 HTTP/GPU/遥测缓存（保留微软登录态 Cookie），长期使用不膨胀。
2. **后台运行不打扰工作，支持锁屏（`Win+L`）继续执行**
   - 默认以 **最小化后台不抢焦点模式（`minimized`）** 启动独立 Edge 窗口，也可在设置中切换为 **右下角小窗口（`small_corner`）** 或 **正常窗口（`normal`）**。
   - 内置 CDP 焦点模拟与 Chromium 防遮挡/防后台降频参数，锁屏状态下仍可正常输入与翻页；遇到需要人工登录或安全验证时自动恢复正常窗口并托盘弹窗提醒。
   - 不会擅自修改你的 Windows 系统电源或睡眠设置。
3. **拟人化搜索与自适应冷却防风控**
   - 自动抓取多源中文热榜（今日头条、百度热搜、腾讯新闻），清洗为 4–12 字自然搜索短语，配合 SQLite 30 天跨天去重 + 120 条本地生活科普词库兜底。
   - 模拟真实拼音输入节拍（1–2 字分段提交）、平滑鼠标轨迹、随机上下滚动、按概率真实点击自然搜索结果（保留正常 `Referer`）。
   - **页面内零请求读余额**：搜索间隙直接从必应页面 DOM 读取总积分变化，避免高频轮询接口。
   - **自适应冷却（默认 5–8 分钟）**：连续 2 次搜索未加分自动进入 5–8 分钟随机休眠，状态持久化至 SQLite，当天重开可断点续跑。
4. **异常与人机验证安全保护**
   - 检测到登录失效、OAuth 过期、账号限制提示或人机验证组件时立即暂停，绝不尝试绕过验证，保留可见窗口等待人工处理后继续。
5. **独立日志中心与可调容量上限**
   - 内置可自定义的日志总容量上限（默认 10 MB，可在设置页自由选择 2/5/10/20/50/100 MB 或输入 1–500 MB，超出自动滚动清理旧日志），图形界面提供按级别过滤、关键词高亮、一键导出、近 30 天每日记录总览与 CSV 导出。

---

## 支持任务一览

| 任务模块 | 默认开关 | 说明 |
| --- | :---: | --- |
| **PC 必应搜索** | 开启 | 实时读取官方上限（国区通常 60 分 / 20 次），缺多少搜多少，满额即停；支持“随机留白”偶尔少搜 1–2 次 |
| **每日任务卡片 (Daily Set)** | 开启 | 自动识别当日 3 张每日集卡片（30 分），在必应同域积分面板中原生点击浏览并复核入账 |
| **更多活动 (More Activities)** | 开启 | 自动发现带正积分的点击类活动（如拼图、问答跳转等，自动跳过 0 分广告/邀请卡片）并依次点击 |
| **电脑端桌面奖励任务** | 开启 | 临时注入桌面应用标识访问 `/earn` 与系列任务页，自动检查并完成每周专属与日常积分卡片 |
| **每日免费即时抽奖** | 开启 | 搜索后自动访问 `rewards.bing.com/sweeps/v5/bonus` 点击免费即时抽奖机会（绝不花积分）；若中奖每隔 20 秒发系统通知直至点击通知或进入脚本 |
| **每日 Edge 浏览 30 分钟** | 关闭（可选） | 复用搜索时段累计活跃时长并在不足时自动补足，同时读取 Edge 原生计时器；需前台激活窗口计入，可在参数设置按需手动开启 |
| **移动端每日签到** | 开启 | 通过微软移动端 OAuth 接口完成每日签到，并严格复查服务端入账状态后才标记完成 |
| **移动端阅读 (10 次)** | 开启 | 通过移动端接口模拟阅读 10 篇文章（30 分），18–35 秒随机间隔 |

---

## 环境要求

- **操作系统**：Windows 10 / Windows 11
- **Python**：**已内置便携精简版 Python 3.13 运行时（`app/runtime/python/`，含标准库与 Tkinter）**，开箱即用，无需本机额外安装 Python 或 `pip install` 任何包（若删除 `app/runtime/` 也可自动回退使用系统已安装的 Python 3.12+）
- **浏览器**：本机已安装 Microsoft Edge（自动检测默认安装路径，也可在设置页手动指定 `msedge.exe`）
- **网络**：默认面向 `cn.bing.com` 国内直连（绕过系统代理，可在设置页关闭）

---

## 快速开始（使用说明书）

### 第 1 步：获取项目

```bash
git clone https://github.com/zhao242800-alt/bing-rewards-assistant.git
cd bing-rewards-assistant
```

或直接点击 GitHub 页面的 **Code → Download ZIP** 解压到本地目录。

### 第 2 步：启动助手

- **日常使用（推荐，免装 Python）**：直接双击根目录中的 `启动助手.vbs`（由系统签名 `wscript.exe` 无黑框静默启动，零报毒，优先调用系统 Python 3.13+，未安装时自动使用内置 `app/runtime/python/pythonw.exe`）。
- **排查问题 / 看终端输出**：可在命令行运行 `python app/app.py` 或 `app\runtime\python\python.exe app/app.py`，也可直接在软件「日志中心」查看 `launcher_vbs.log`、`updater.log` 与 `startup_trace.log`。

### 第 3 步：首次登录专属 Edge（仅需一次）

1. 在主控台点击 **「登录专属 Edge」**，程序会弹出一个使用独立配置目录（`data/edge_profile`）的 Edge 窗口并打开 `cn.bing.com`。
2. 在页面右上角登录你的 Microsoft 账号（登录态与你日常使用的 Edge 完全隔离，互不干扰）。
3. 确认右上角显示你的头像与积分后，直接关闭该 Edge 窗口即可自动保存登录态。

### 第 4 步：首次授权移动端 OAuth（仅需一次）

1. 在主控台点击 **「授权移动端 OAuth」**，在弹出的 Edge 窗口中确认登录你的 Microsoft 账号。
2. 授权成功后，刷新令牌会自动通过 **Windows DPAPI**（绑定当前 Windows 用户）加密保存至 `data/oauth_token.bin`，后续会自动静默续期。
3. 授权完成后点击 **「刷新全部积分」**（之后每次打开主窗口或从托盘唤出都会自动刷新），即可看到实时总积分与各项任务进度。

### 第 5 步：开始运行或配置定时

- 点击 **「开始执行」** 立即运行今日未完成的任务（已达标项会自动跳过，全部达标时不启动浏览器）。
- 如需无人值守，可在 **「参数设置」** 中开启 **「每日随机时段自动运行」** 与 **「随 Windows 开机自启（启动后静默托盘）」**。

---

## 版本更新与保留数据（支持软件内一键热更新，零报毒免重新登录）

本项目采用 **「系统原生 `.vbs` 入口 + 纯 Python 轻量源码热更新」** 架构（无任何未签名自编译 `.exe`，不触发杀软误报），所有个人配置、搜索去重库与账号登录凭据均保存在根目录 `data/` 文件夹内（**发布压缩包与热更新包均不含 `data/` 和 `logs/`**），更新全程无需重新登录：

### 方式 1：软件内一键在线热更新（推荐，仅 ~80 KB 秒级更新）
1. 点击主控台右上角 **「检查更新」**（也可在「参数设置」保持开启「启动时自动检查更新」）；
2. 检测到 GitHub Releases 新版本后，确认升级即自动下载约 **80 KB** 的源码热更新包（`bing-rewards-src-vX.Y.Z.zip`）；
3. 程序完成 **SHA-256 哈希校验 + 路径白名单检查** 后，自动安全关闭 Edge 并交由纯 Python 更新器 `app/apply_update.py` 备份旧代码、替换 `app/app.py` 与 `app/src/` 并重启（若新版启动异常，会自动回滚到旧版）；
4. 如本机访问 GitHub 较慢，可在 **「参数设置 → 更新镜像/代理」** 填入镜像前缀（如 `https://gh-proxy.com/`）或本地代理（如 `http://127.0.0.1:7890`），该配置**仅用于软件更新，不影响必应搜索的国内直连防风控策略**。

### 方式 2：手动覆盖压缩包更新（保留 `data/`）
1. 先在右下角系统托盘图标上右键点击 **「彻底退出」**（并确认专属 Edge 已关闭）；
2. 下载最新压缩包解压后，直接把 `启动助手.vbs`、`README.md`、`app/` **复制替换**到原文件夹即可（原目录中的 `data/` 与 `logs/` 自动完整保留）；
3. 直接双击 `启动助手.vbs` 启动，原有配置、Edge 登录态与移动端 OAuth 令牌全部自动沿用。

> **维护者发版说明**：修改 `app/src/version.py` 中的 `APP_VERSION` 并推送版本标签（如 `git tag v1.0.1 && git push origin v1.0.1`），GitHub Actions 会自动运行单测、生成 `bing-rewards-src-v1.0.1.zip`（热更新包）、完整便携包与 `sha256sums.txt` 并发布到 GitHub Releases。

> **注意**：`data/oauth_token.bin` 使用 **Windows DPAPI** 加密，与当前电脑和当前 Windows 登录用户绑定。若复制到**另一台电脑或不同 Windows 账号**下，配置与去重库仍可复用，但需在新电脑重新点击一次 **「登录专属 Edge」** 与 **「授权移动端 OAuth」**。

---

## 界面与功能详解

主窗口包含三个标签页：

### 1. 主控台
- **顶部状态栏**：显示运行状态（空闲 / 运行中 / 冷却休眠中 / 已暂停 / 等待人工处理 / 今日已完成）、今日随机计划时间与实时总积分余额。
- **四宫格进度卡片**：
  - `PC 搜索进度`（当前积分 / 今日目标 / 官方上限 / 已搜次数）
  - `每日任务与更多活动`（合并展示每日集与更多活动完成数及积分）
  - `移动端每日签到`（今日签到状态、连签天数、OAuth 授权状态）
  - `移动端阅读 (10次)`（已完成篇数与积分）
- **控制按钮**：开始执行 / 暂停 / 停止 / 登录专属 Edge / 授权移动端 OAuth / 刷新全部积分 / 最小化到托盘。
- **实时运行日志**：按级别着色显示每一步动作与加分核验结果。

### 2. 日志中心
- **运行日志**：切换查看当前日志与历史轮转文件（`bing_rewards.log.1` ~ `.5`），支持按 `ALL / INFO / WARNING / ERROR` 过滤、关键词高亮检索、复制、导出 `.log` 文件、清空显示与一键打开日志目录。
- **每日记录 (近30天)**：表格汇总每日完成状态、PC 积分、搜索次数、每日任务与更多活动、移动端签到与阅读进度，支持一键导出 UTF-8 CSV 报表。

### 3. 参数设置
所有修改点击 **「保存设置」** 后立即生效并持久化至本地 `data/config.json`。

---

## 参数设置说明

| 分类 | 配置项 | 默认值 | 说明 |
| --- | --- | --- | --- |
| **任务范围** | 启用 PC 搜索 / 每日任务 / 更多活动 / 桌面端奖励任务 / 移动端签到 / 移动端阅读 | 全部开启 | 按需自由勾选 |
| **目标上限** | PC 目标上限积分 | `0`（自动） | `0` 表示自动采用官方上限（国区一般 60 分）；可手动填更低数值 |
| **防风控留白** | 开启随机留白 | 关闭 | 开启后按概率（25%）当天少搜 1–2 次，避免每天机械拉满 |
| **冷却模式** | `adaptive` / `fixed_batch` | `adaptive` | `adaptive`=连续不加分触发冷却；`fixed_batch`=每搜固定次数后冷却 |
| **自动休眠时长** | 冷却最小 / 最大分钟数 | `5` ~ `8` 分钟 | 每次冷却在此区间内随机取值 |
| **触发阈值** | 连续不加分阈值 / 固定每批次数 | `2` 次 / `4` 次 | 自适应模式下连续 2 次不加分即自动休眠 |
| **操作节拍** | PC 搜索间隔 / 点击结果概率 | `12–25` 秒 / `0.35` | 模拟自然阅读与偶尔点击搜索结果停留 |
| **定时计划** | 每日随机窗口 | `09:00` – `11:30` | 每天在窗口内随机挑选一个时刻自动启动 |
| **晚开机补跑** | 晚于窗口自动补跑 | 开启（延迟 `3` 分钟） | 若开机时间已过当日窗口且任务未完，延迟数分钟后自动补跑 |
| **系统集成** | 开机自启 / 关闭最小化到托盘 / 运行完退出软件 / 启动自动检查更新 | 关闭 / 开启 / 关闭 / 开启 | 开机自启写入 `HKCU\...\Run`；开启「运行完退出软件」后每日任务全部完成自动退出 |
| **日志容量** | 日志总容量上限 (MB) | `10` MB | 支持下拉选择 `2 / 5 / 10 / 20 / 50 / 100` MB 或自定义输入 `1–500` MB，保存后立即生效并自动清理超额历史日志 |
| **更新加速** | 更新镜像 / 代理 | 空（自动） | 可选填 GitHub 镜像前缀（如 `https://gh-proxy.com/`）或本地代理（如 `http://127.0.0.1:7890`），仅用于检查与下载更新，不影响必应国内直连 |
| **浏览器与网络** | Edge 窗口模式 | `minimized` | `minimized`（后台最小化）/ `small_corner`（右下角小窗）/ `normal`（正常大窗） |
| **网络直连** | 强制国内直连（绕过代理） | 开启 | 避免代理导致账号跨区风控 |
| **自定义词库** | 自定义关键词列表 | 空 | 每行一个词，优先与热榜词库混合使用 |

---

## 防风控与锁屏运行建议

- **保持单一区域直连**：建议始终保持 **“强制国内直连（绕过系统代理）”** 开启，避免短时间内 IP 跨区跳变触发 Rewards 限制。
- **不要过度压缩间隔**：建议搜索间隔保持在 `12–25` 秒以上，冷却时长保持 `5–8` 分钟。
- **锁屏运行注意事项**：
  - 锁屏（`Win+L`）后屏幕关闭时，脚本仍可借助 Chromium 防后台降频参数持续工作；
  - 若需要锁屏长时间自动跑完，请在 Windows 电源设置中关闭“自动睡眠/休眠”（本程序不会修改系统电源策略）。
- **遇到验证切勿强跑**：一旦弹出托盘提醒提示登录过期或出现人机验证，请在自动弹出的 Edge 窗口中人工处理后再点“已处理，继续执行”。

---

## 隐私与本地安全

- **100% 本地运行**：本项目不连接任何第三方统计、遥测或中转服务器，仅与必应/微软官方接口及中文公开热榜通信。
- **敏感数据完全本地隔离**：
  - 所有个人运行数据均保存在本地 `data/` 与 `logs/` 目录，已通过 `.gitignore` 严格排除，不会进入版本库：
    - `data/edge_profile/`：专属 Edge 独立配置目录与 Cookie
    - `data/oauth_token.bin`：使用 Windows DPAPI（`CryptProtectData`）加密的 OAuth 令牌，仅当前 Windows 账号可解密
    - `data/state.db`：SQLite 本地搜索去重记录与每日进度
    - `data/config.json`：个人配置与自定义关键词
    - `logs/`：本地轮转运行日志
- **如果自行 Fork / 二次开发**：切勿手动将 `data/` 或 `logs/` 强制提交到任何公开仓库。

---

## 项目目录结构

```text
bing-rewards-assistant/
├── 启动助手.vbs                   # 根目录唯一启动入口（系统 wscript.exe 无黑框启动，零报毒）
├── README.md                     # 本使用说明书
├── app/                          # 程序核心目录
│   ├── app.py                    # 程序入口（单实例互斥锁 + 启动参数）
│   ├── apply_update.py           # 纯 Python 热更新应用器（SHA-256 校验、自动备份与崩溃回滚）
│   ├── make_release_bundle.py    # 轻量源码更新包与便携包构建脚本
│   ├── requirements.txt          # 零第三方运行依赖说明
│   ├── LICENSE                   # MIT 开源许可证
│   ├── runtime/
│   │   └── python/               # 内置独立精简版 Python 3.13 运行时（含 Tkinter，免装 Python）
│   ├── src/
│   │   ├── version.py            # 版本号与 GitHub Releases 仓库定义
│   │   ├── updater.py            # 轻量源码热更新引擎（SHA-256 校验、白名单检查、代理/镜像回退）
│   │   ├── paths.py              # 运行目录与本地 Edge 自动探测
│   │   ├── config.py             # 配置模型与校验持久化
│   │   ├── http_client.py        # 纯标准库 HTTP 客户端（支持绕过代理）
│   │   ├── cdp_client.py         # 纯标准库 RFC6455 WebSocket + CDP 客户端
│   │   ├── win_tray.py           # 纯 ctypes Windows 原生系统托盘与通知
│   │   ├── logging_setup.py      # 自动轮转日志与日志中心查询/导出
│   │   ├── token_store.py        # Windows DPAPI 加密令牌存储
│   │   ├── state_store.py        # SQLite 去重与断点续跑存储
│   │   ├── query_provider.py     # 多源中文热榜清洗与兜底词库
│   │   ├── mobile_rewards.py     # 移动端 OAuth、签到、阅读与实时进度解析
│   │   ├── pc_search.py          # 原生 CDP 拟人搜索、积分面板卡片点击与缓存清理
│   │   ├── orchestrator.py       # 核心编排器（冷却、续跑、异常暂停）
│   │   ├── scheduler.py          # 每日随机时段定时与晚开机补跑
│   │   ├── autostart.py          # HKCU 开机自启管理与旧路径自动迁移
│   │   ├── exceptions.py         # 统一异常定义
│   │   └── gui.py                # Tkinter 桌面端主界面、日志中心与一键热更新
│   └── tests/
│       └── test_core.py          # 核心模块与热更新端到端测试
├── data/                         # （运行后自动生成，不入库）配置、去重库、Edge 登录态、OAuth 令牌与热更新缓存
└── logs/                         # （运行后自动生成，不入库）本地轮转运行日志与热更新日志
```

---

## 常见问题 (FAQ)

<details>
<summary><b>1. 双击 <code>启动助手.vbs</code> 没反应、闪退或报错找不到文件？</b></summary>

现在每次启动都会在 `logs/` 下记录完整启动诊断日志，方便一秒定位问题：
- `logs/launcher_vbs.log`：记录 `.vbs` 探测系统 Python 与内置 `app/runtime/python/`、拉起 `app/app.py` 的全过程；
- `logs/updater.log`：记录一键热更新与自动回滚过程；
- `logs/startup_trace.log` / `logs/startup_error.log`：记录 `app/app.py` 入口参数及初始化阶段任何未捕获报错（弹窗同时给出完整报错堆栈）；
- 也可以在命令行运行 `python app/app.py` 或 `app\runtime\python\python.exe app/app.py` 直接查看终端输出；
- 确认下载解压后的目录里完整包含 `app/runtime/python/pythonw.exe` 与 `python313.dll` 等文件（未被杀软隔离），且目录具有正常读写权限。
</details>

<details>
<summary><b>2. 为什么 Edge 在后台跑时不会弹出黑框，也不会抢占当前窗口？</b></summary>

程序默认使用 `minimized` 模式（`SW_SHOWMINNOACTIVE` + CDP `Browser.setWindowBounds(minimized)` + `Emulation.setFocusEmulationEnabled`），可以在最小化状态下向必应搜索框正常输入和提交。如果你想直观看到执行过程，可在 **参数设置 → Edge 窗口模式** 改为 `small_corner`（右下角小窗口）或 `normal`。
</details>

<details>
<summary><b>3. 提示“需要重新授权移动端 OAuth”怎么办？</b></summary>

微软刷新令牌长期未使用或修改密码后可能失效，在主控台重新点击一次 **「授权移动端 OAuth」** 完成登录即可。
</details>

<details>
<summary><b>4. 连续多次 PC 搜索未加分，进入 5–8 分钟冷却正常吗？</b></summary>

正常。微软 Rewards 对部分账号会实施临时搜索冷却（例如每搜索 3–4 次后冷却数分钟），自适应冷却机制会在检测到连续 2 次不加分时自动休眠 5–8 分钟后再继续，避免无效高频请求。
</details>

---

## 开发与测试

无需安装任何运行依赖；如需运行单元测试，仅需安装 `pytest`：

```bash
pip install pytest
pytest app/tests/test_core.py -v
```

---

## 更新日志

### 2026-12-26 (v1.0.3)
- **适配 Windows 高 DPI（Per-Monitor V2），彻底修复 1080p/高分屏笔记本字体模糊问题**：
  - 在 [win_tray.py](app/src/win_tray.py) 新增 `enable_windows_dpi_awareness()` 与 `get_window_dpi()`，并在 [app.py](app/app.py) 入口及 `tk.Tk()` 创建前声明 `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2`（兼容回退 `SetProcessDpiAwareness` / `SetProcessDPIAware`），消除 125% / 150% / 200% 系统缩放下的位图拉伸模糊；
  - 在 [gui.py](app/src/gui.py) 统一将 `tk scaling` 对齐至当前显示器真实逻辑 DPI，配置全部标准命名字体为原生清晰 `Microsoft YaHei UI 9pt`，并按 DPI 比例自适应缩放初始窗口、最小窗口、内边距、动态换行宽度及「日志中心」`Treeview` 行高与列宽。
- **消除程序启动与托盘还原时的瞬间黑屏闪烁**：
  - 创建 `tk.Tk()` 后全程先隐藏（`withdraw()`），等 DPI 测算、控件构建、数据填充与窗口图标绑定全部就绪后再通过 `_reveal_window_smoothly()` 无闪烁预绘显示，首帧即完整呈现。

### 2026-12-25 (v1.0.2)
- **新增每日免费即时抽奖任务与中奖循环提醒**：
  - 在 PC 搜索完成后自动打开官方活动入口 `https://aka.ms/win-HVA`（跳转 `rewards.bing.com/sweeps/v5/bonus`），严格仅点击 `section#instantwin` 内的免费抽奖按钮，绝不消耗账户积分；同时通过 DAPI `type=2200` 自动识别当日已抽状态；
  - 新增中奖判定防误报与 **每 20 秒循环 Windows 告警通知**（`NIIF_WARNING`）：一旦检测到中奖立即持续提醒，并在主控台展示带「打开领奖页面」按钮的中奖横幅，直到用户**点击通知进入**（`NIN_BALLOONUSERCLICK`）或**直接进入脚本窗口**才自动停止提醒；中奖未确认时自动暂缓「运行完退出软件」。
- **新增「每日 Edge 浏览 30 分钟」可选任务（默认关闭）**：
  - 支持在「参数设置」按需开启并自定义目标时长（5–120 分钟），复用 PC 搜索时段累计活跃浏览并在不足时低频补足；开启时自动使用右下角小窗（`small_corner`）、保留 Edge 侧栏与内置扩展并放开 Edge 统计；
  - 直接读取专属 Edge `Local State` 中的原生计数 `edge_rewards_usage_reporter.daily_usage_minutes`，在主控台 3×2 独立卡片中实时显示本地运行进度与官方计分钟数（含 0 计数前台提示）。
- **主控台与日志中心增强**：主控台升级为 3×2 进度卡片布局（新增独立的「Edge 使用时长任务」进度条卡片与「桌面奖励与免费抽奖」卡片），日志中心「每日记录」表格与 CSV 导出同步新增两项记录与中奖标记。

### 2026-12-23 (v1.0.1)
- **修复窗口缩小时文字裁切与拉伸窗口卡顿问题**：
  - **全页面自适应防裁切**：将「参数设置」中的长说明（冷却模式、日志容量上限、Edge 窗口模式、更新镜像/代理）拆至控件下方并支持随窗口宽度动态自动换行；开关项调整为 2 列网格；「主控台」按钮栏拆为紧凑两行、顶部状态与进度卡片支持自动换行；「日志中心 → 每日记录」新增横向滚动条；窗口默认尺寸 `860×640`，最小可缩至 `680×520` 且无任何文字截断；
  - **彻底消除拖拽拉伸卡顿**：引入单层 `_body_host` 容器配合原生鼠标主按键检测（[win_tray.py](app/src/win_tray.py) `is_primary_mouse_button_down()`），拖拽窗口边框期间（无论快拖慢拖）零同步重排，松手后 ≤25ms 一次贴合到位；
  - **优化中文日志渲染与切换速度**：主控台与日志中心文本框统一使用 `Microsoft YaHei UI` 消除 `Consolas` 渲染中文的 Win32 GDI 字体回退开销；「日志中心」改为按需懒加载与单次批量插入，不在后台页时跳过隐藏页追加，拖拽单帧耗时从 33–39 ms 降至 4–6 ms。

### 2026-12-23 (v1.0.0)
- **软件内一键轻量源码热更新（~80 KB 秒级更新、零报毒、自动回滚、免重新登录）**：
  - 新增 [version.py](app/src/version.py)、[updater.py](app/src/updater.py) 与纯 Python 热更新执行器 [apply_update.py](app/apply_update.py)（由官方签名 `pythonw.exe` 执行，无任何未签名自编译 `.exe`，杜绝杀软误报与低完整性托盘 `err=5` 问题）；
  - 主控台右上角新增 **「检查更新」** 按钮，参数设置新增「启动时自动检查更新」与「更新镜像/代理」（与必应搜索国内直连隔离）；支持从 GitHub Releases 下载 ~80 KB 源码更新包，经双重 SHA-256 校验与白名单路径安全检查后备份旧代码、原子替换并重启，若新版启动异常则自动回滚至旧版，全程保留 `data/` 登录态；
  - 新增 GitHub Actions 自动发版工作流 [release.yml](.github/workflows/release.yml) 与本地打包脚本 [make_release_bundle.py](app/make_release_bundle.py)，推送 `v*` 标签后自动运行单测并发布热更新包、完整便携包与 `sha256sums.txt`。
- **精简启动脚本与整理目录结构**：移除带黑框 `.bat` 启动脚本，根目录仅保留 `启动助手.vbs` 与 `README.md`，其余程序源码、内置 Python 运行时与测试全部收纳至 `app/`，`data/` 与 `logs/` 留在根目录；开机自启自动将旧路径迁移至 `启动助手.vbs`。
- **新增「运行完退出软件」与「日志总容量上限」设置项**：
  - 在「参数设置 → 每日随机窗口定时与系统托盘」新增 `运行完退出软件` 开关（默认关闭，`exit_after_run`），每日任务全部完成且专属 Edge 关闭清理完毕 3 秒后自动安全退出；
  - 新增 `日志总容量上限 (MB)` 选择项（默认 10 MB，可下拉 2/5/10/20/50/100 MB 或手动输入 1–500 MB，`log_max_total_mb`），保存后实时生效并自动清理超出上限的历史轮转日志。

### 2026-12-22
- **修复电脑端 Rewards 桌面应用每周专属任务与高分活动卡片漏识别/误匹配问题**：
  - **移除对 `rnoreward=1` 参数的误过滤**：微软官方会为桌面端每周专属任务（+10 分）及 `/earn` 独立高分卡片（如 +15 分）的跳转链接自动附加 `&rnoreward=1`（用于防止重复发放 +3 分 PC 搜索积分）；此前 [pc_search.py](app/src/pc_search.py) 在 `_complete_desktop_quest_page()` 与 `_discover_desktop_earn_items()` 中将其当作无奖励链接过滤，导致已解锁子项与高分卡片被跳过，现已取消该过滤；
  - **修复 `cursor-pointer` 样式名导致的 0 分推广卡片误匹配**：将 `hasPointBadge` 中的 `[class*="point" i]` 精确调整为 `[class*="coin" i]` 及积分 `aria-label`/文本匹配，避免把 Tailwind `cursor-pointer` 类名的 0 分导流卡片误判为积分任务；
  - 新增对应回归单元测试（[test_core.py](app/tests/test_core.py)，33/33 通过），并在实机自动运行中验证成功完成每周专属任务子项与 +15 分桌面端卡片。

### 2026-12-19
- **瘦身防膨胀：阻止 Edge 下载数百 MB 后台组件并自动清理冗余缓存**：
  - 在 Edge 启动参数增加 `--disable-component-update` 与 `--disable-extensions`，防止运行期间在 `data/edge_profile/` 自动下载 `component_crx_cache`、`ProvenanceData` 等数百 MB 组件与模型包；
  - 扩展 `_DISPOSABLE_PROFILE_PATHS` 自动清理清单，退出时一并清理 `component_crx_cache`、`ProvenanceData`、`Edge Wallet`、`Edge Shopping`、`Default/Extensions` 等非登录必需目录（严格保留 `Cookies` 与账号登录态）。
- **新增电脑端 Microsoft Rewards 桌面应用专属任务支持（`https://rewards.bing.com/earn`）**：
  - 在「任务范围与每日目标」新增 **「启用桌面端奖励任务」** 开关（默认开启，并持久化每日完成状态 `desktop_rewards_done` 至 `state.db`）；
  - 执行阶段临时注入官方桌面应用标识（`MSRewards/Desktop/1.25.0` `User-Agent` 后缀与 `X-Rewards-Source: msrewards-desktop` 请求头），自动检查并完成「桌面奖励应用每周专属任务」及月度探索系列等未完成 `/earn/quest/` 任务，同时扫描并完成 `/earn` 页面「日常任务」中独立的高分活动卡片；完成后自动恢复正常浏览器 UA/请求头再执行 PC 搜索；
  - 增强 `_MINIMIZED_SAME_TAB_GUARD_JS` 对 React Aria `[role="link"][href]` 控件的同页拦截支持。

### 2026-12-18
- **修复移动端接口网络超时导致每日任务直接中断的问题**：
  - 为 [http_client.py](app/src/http_client.py) 增加瞬态网络错误（`TimeoutError` / `URLError` / `HTTPException`）自动重试机制；
  - 将 [mobile_rewards.py](app/src/mobile_rewards.py) 请求超时放宽至 `25s` 并默认开启自动重连重试（查询与令牌刷新最多重试 `2` 次，活动提交保留幂等 `id` 重试 `1` 次）；
  - 为 [orchestrator.py](app/src/orchestrator.py) 的移动端进度查询、每日签到与文章阅读循环增加超时容错：单篇阅读超时后会自动等待并复查服务端进度，连续 `3` 次超时后优雅跳过剩余移动端阅读并继续执行每日任务与 PC 搜索，避免因单次网络抖动导致全天任务报错中断。

### 2026-12-16
- **彻底修复后台最小化模式下搜索与点击偶发弹出 Edge 窗口的所有已知路径**：
  - **拦截网站权限与崩溃恢复弹窗**：启动前自动写入专属 Profile 安全偏好（重置 `exit_type=Normal` 防止崩溃恢复气泡，默认拒绝 `local_network_access`、`notifications`、`popups`、`geolocation` 等权限，彻底消除类似腾讯新闻等站点触发的 `edge://permission-request-dialog/` 权限窗口）；
  - **启动零闪屏 + Win32 后台守护**：在 `minimized` 模式下增加 `--window-position=-32000,-32000 --start-minimized --disable-notifications --disable-session-crashed-bubble --hide-crash-restore-bubble` 启动参数，并启用低开销 Win32 守护线程监控窗口最小化状态（仅在需要人工登录/OAuth/验证调用 `restore_window()` 时暂停并两步居中恢复到屏幕内）；
  - **文档级全阶段同页守卫**：通过 `Page.addScriptToEvaluateOnNewDocument` 在页面脚本执行前注入守卫，同时覆盖事件捕获与冒泡阶段、Shadow DOM `composedPath()`、自定义协议拦截（`zhihu://`/`bilibili://` 等）、直接下载后缀过滤、隐藏搜索提交按钮误判修复及点击后即时靶页轮询关闭。

### 2026-12-15
- **新增首次使用专属 15 分钟详细运行诊断日志（`logs/first_run_diag.log`）**：
  - 仅在首次打开软件（`logs/first_run_diag.log` 尚不存在）时自动开启一次，记录打开后 **15 分钟内全部 `DEBUG` + `INFO` 运行细节**（含系统环境快照、托盘图标注册结果、Edge 启动参数、自动刷新积分与脱敏后的 OAuth 页面跳转轨迹），后续正常启动不再重复写入，保持轻量；如需再次排查问题，删除该文件或带 `--diag` 启动即可重新记录一次；
  - `logs/bing_rewards.log` 与主界面实时日志区仍保持简洁 `INFO+` 输出，且在 **「日志中心」** 下拉框可直接切换查看与导出 `first_run_diag.log`、`startup_trace.log`、`launcher_vbs.log` 等诊断日志。
- **新增无黑框/控制台启动诊断日志与早期崩溃捕获**：
  - 为 `启动助手(无黑框).vbs` 新增全程日志 `logs/launcher_vbs.log` 与 `4 秒` 启动握手检测（校验 `runtime/python/` 关键文件、记录候选 Python 探测过程；若 `pythonw.exe` 未能进入 `app.py` 会自动执行隐式诊断 `logs/launcher_vbs_diag.log` 并弹窗指引）；
  - 为 [app.py](app/app.py) 增加入口追踪 `logs/startup_trace.log`、早期异常捕获 `logs/startup_error.log` 及原生报错弹窗（即便 `tkinter` 导入失败也可正常提示）；
  - 为 `启动助手(带控制台日志).bat` 增加 `logs/launcher_bat.log` 日志记录，并在 `.gitattributes` 中强制 `.bat` / `.vbs` 保持 Windows CRLF 换行，防止批处理执行出现命令截断报错。

### 2026-12-14
- **开机自启托盘显示、UIPI 权限隔离与重复双击唤起修复**：
  - 修复在部分受沙箱/低完整性标记目录下优先调用 `runtime/python/pythonw.exe` 导致 `Shell_NotifyIconW` 触发 UIPI `ERROR_ACCESS_DENIED (5)`、托盘图标无法显示的问题：调整 `.vbs`/`.bat` 优先使用系统 Python 3.13+，未安装时自动回退内置 `runtime/python/`；
  - 修复刚开机登录桌面、任务栏尚未就绪时托盘图标可能注册失败的问题：为 [win_tray.py](app/src/win_tray.py) 增加失败日志记录、自动重试定时器及 `TaskbarCreated` 广播监听（Explorer 就绪或重启后自动补挂图标），并为主窗口标题栏/任务栏应用同款图标；
  - 当后台已有开机自启的静默实例运行时，再次双击 `启动助手(无黑框).vbs` 将直接把隐藏的主窗口唤起到前台，而不是仅弹窗提示；
  - 保存开机自启配置时同步重置 `StartupApproved\Run` 启用标记，防止曾在任务管理器禁用过导致自启失效。

### 2026-12-13
- **内置独立便携 Python 3.13 运行时（开箱即用，无需本机预先安装 Python）**：
  - 新增 `runtime/python/`（精简提取标准库 `python313.zip`、`Tkinter/Tcl`、`SSL`、`SQLite3`、`ctypes` 与最小 DLL 集，总计约 25 MB），解决在未安装 Python 或缺少 `pyw` 启动器的电脑上双击 `.vbs` 报错 `80070002` 的问题；
  - 升级 `启动助手(无黑框).vbs` 与 `启动助手(带控制台日志).bat`，按「项目内置运行时 → 系统多版本 Python → PATH」顺序自动探测，全部缺失时给出清晰中文弹窗提示。
- **修复「参数设置」页面无法使用鼠标滚轮滚动的问题**：
  - 为设置页画布与各子控件绑定 `<MouseWheel>` 事件并防下拉框误改选项，同时将底部「保存配置 / 恢复默认配置」按钮栏固定显示。

### 2026-12-11
- **修复后台最小化模式下 Edge 偶发弹到最顶层的问题**：
  - 点击搜索结果与积分面板卡片时在 `minimized` 模式下强制当前标签页跳转（设置 `target="_self"`、挂载 `click` 捕获防 `mousedown` 重写、重定向 `window.open`），避免新建标签页触发 Windows 还原窗口并抢占焦点；
  - 拟人浏览自动过滤视频站链接，避免视频卡片弹窗与外放音频，并在 `minimized` 模式自动启用 `--mute-audio` 静音保护。
- **修复移动端每日签到跨日误判“已完成”的问题**：
  - 移除对跨日持续为 `True` 的 `hva_dailystreaks_mobile_progress` 字段的误判，严格依据带当日日期后缀的 `DailyCheckIn_SapphireYYYYMMDD` 计数器与当日 `type=103` 积分记录判断当日是否已签到。

---

## 免责声明

本项目仅供 **个人学习交流与自动化技术研究**（CDP 协议、Windows DPAPI、原生系统托盘、桌面调度器设计等）使用。使用任何自动化工具访问第三方平台均可能存在违反服务条款或账号受限的风险，请自行评估并合理控制频率，由此产生的一切后果由使用者自行承担。
