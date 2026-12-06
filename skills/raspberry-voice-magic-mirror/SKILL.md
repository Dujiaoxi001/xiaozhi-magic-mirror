---
name: raspberry-voice-magic-mirror
description: "树莓派（4B）语音智能魔镜的搭建、模块开发、音频链路与性能排障指南。基于 MagicMirror² 前端 + Python 小智(xiaozhi)语音后端 + 蓝牙 A2DP 音箱的双进程架构。当需要：①从零复刻/搭建同类语音魔镜；②开发天气/日历/提醒/新闻/音乐等前端卡片模块；③排查语音唤醒、上下行音频、混音闪避、音乐卡顿断续、电流背景噪音；④定位并降低高 CPU/内存占用；⑤接入多通道在线音乐源；⑥蓝牙配对连接与音量控制；⑦开源发布前敏感扫描时使用。"
---

# 树莓派语音智能魔镜

## 概述

一套跑在树莓派 4B（4 核 A72 / 4GB）上的语音智能魔镜：前端是 MagicMirror²（Electron + Chromium，Wayland 下由 labwc 合成），后端是 Python 小智语音服务（venv Python 3.11，onnxruntime / sherpa-onnx / Opus / soxr），输出走蓝牙 A2DP 音箱。前端 `node_helper.js` 守护并 spawn 后端 `launcher.py`，退出后自动重启。

本技能沉淀该项目从框架搭建、卡片模块、语音音频链路、音乐源接入、性能优化到开源发布的完整开发过程与踩坑结论。排障前先读对应 reference，不要凭记忆重推已验证的死路。

## 架构速览

- **双进程**：Electron 前端（MM web 8080、CDP 9222）＋ Python 后端（手机面板 8180、node 主进程 3000）。
- **前端自研模块**：`MMM-XiaoZhi/`（`MMM-XiaoZhi.js` / `.css` / `node_helper.js` / `python_bridge/` / `scripts/` / `sounds/`）。
- **后端源码**：`py-xiaozhi/src/`，目录含 `audio_codecs`、`audio_processing`、`mcp`、`plugins`、`core`、`webpanel`、`utils` 等。
- **启动链路**：labwc autostart → `scripts/start.sh`（注入环境变量、nvm node、Wayland 显示）→ `npm start` → Electron；后端由 `node_helper.js` 拉起。
- **配置**：`py-xiaozhi/userdata/config/config.json`（音频设备、唤醒词、AEC、音乐路径等）；前端 `MagicMirror/config/config.js`（模块注册、electronSwitches）。

详细目录、进程 PID 关系、端口与启动环境见 [references/architecture.md](references/architecture.md)。

## 开发阶段总览

### 阶段 1：前端信息卡片模块
搭建魔镜主屏的信息展示：天气（openmeteo，含日出日落/月相/紫外线/生活指数）、日历与生日纪念日、新闻 RSS（国内可用源）、提醒/闹钟、每日一句诗词轮播卡；卡片渐变切换、配色美化、分页控制器。前端模块按 MagicMirror 体系注册到 `config.js`，自研逻辑放在 `MMM-XiaoZhi`。详见 [references/build-release.md](references/build-release.md)。

### 阶段 2：语音交互与音频链路
唤醒词检测（sherpa-onnx + onnxruntime，中文唤醒词，模型可 int8 量化）；麦克风采集 → 下混/重采样 → Opus 编码 → 上行；TTS/提醒音下行与混音；AEC 回声消除；前置 AGC；状态机 LISTENING/SPEAKING；对话打断、误唤醒去重、唤醒卡死自愈。涉及缓冲水位背压、FIFO、声道钳制、重采样质量。详见 [references/audio-pipeline.md](references/audio-pipeline.md)。

### 阶段 3：多通道音乐源与流式播放
本地音乐库扫描；在线多通道（酷狗/酷我/网易云 API），下载器注入平台 Cookie，直链可播预检与不可播候选过滤；通道优先级递减。流式解码（ffmpeg → s16le 24000 mono）、音乐 FIFO 加厚、背压水位抗弱网抖动；续播去重、在线不落缓存；封面/艺术家/专辑元数据、歌词上墙、频谱 canvas、黑胶圆盘、歌名滚动；音乐响度对齐与对话期 sidechain 闪避。详见 [references/music-source.md](references/music-source.md)。

### 阶段 4：蓝牙外设与音量
蓝牙服务模块（扫描/配对/连接/状态机），用户入 bluetooth 组；A2DP sink（sbc 48kHz）。音量控制从绑死 ALSA 声卡号改为 Pulse/PipeWire 默认 sink 层；修复蓝牙连接后手机端音量失效；提示音渐强与音量持久化；电流背景噪音降噪（关输入 AGC、收敛输出音量，避免启动拉满）。详见 [references/audio-pipeline.md](references/audio-pipeline.md) 的音量与噪音小节、[references/build-release.md](references/build-release.md)。

### 阶段 5：性能归因与减负
高 CPU/卡顿先采样归因，再分后端原生库、Python 封装、前端渲染层分别处理。后端可挤的水分：转换器去逐样本循环、numpy 切片复用、声道钳制、频谱节流与窗函数预计算、待机跳过 Opus 编码、KWS int8。前端渲染层：CDP JS profile + `top -H` 线程定位；透明窗口的 alpha 混合是 labwc/Chromium 合成高占用根源，关透明显著减负。详见 [references/performance-debug.md](references/performance-debug.md)。

### 阶段 6：守护自愈与开源发布
空闲自检自愈、后端守护重启、日志链路；开源前目录侦察、敏感硬编码扫描（凭证/Cookie/密钥不外发）、README/LICENSE/配置示例、Git 仓库与认证（basic auth 失效后用 OAuth 设备流或 PAT）。详见 [references/build-release.md](references/build-release.md)。

## 关键操作约定

- **SSH 连接**：`plink -ssh -batch -pw <pw> <user>@<ip>`；复杂脚本先 `pscp` 上传 `/tmp`，`tr -d '\r'` 去 CRLF 再执行。
- **重启后端**：取 launcher PID 单独 `kill`，5 秒守护自动拉起；**不要** `pkill -f launcher.py`（会误杀自身 shell，exit 128）。
- **备份先行**：改任何后端/前端文件前先存 `.bak-<日期>-<用途>`，回滚直接覆盖。
- **日志**：后端 `py-xiaozhi/userdata/logs/app.log`；前端启动日志 `py-xiaozhi/userdata/logs/mm-autostart.log`。
- **采样工具**：`py-spy record --pid <PID> --duration 10 --rate 100`；进程/线程占用以 `top -b -n 2 -d 2` 和 `top -H -p <pid>` 为准（自制计数脚本对 kworker 有偏差）。
- **CDP**：`http://127.0.0.1:9222/json` 取 page 的 `webSocketDebuggerUrl`，用后端 venv 的 `websockets` 库连；renderer 重启后 page id 会变，每次重新取。

## Reference 导航

| 需求 | 读哪个 |
|---|---|
| 目录/进程/端口/启动环境/配置位置 | [references/architecture.md](references/architecture.md) |
| 唤醒、上下行音频、AGC/AEC、混音闪避、缓冲水位、音量与噪音 | [references/audio-pipeline.md](references/audio-pipeline.md) |
| 多通道音乐源、直链预检、流式缓冲、元数据/歌词/频谱 | [references/music-source.md](references/music-source.md) |
| CPU/内存归因方法、后端减负清单、前端渲染减负、已验证死路 | [references/performance-debug.md](references/performance-debug.md) |
| 前端卡片模块、蓝牙外设、守护自愈、开源发布扫描 | [references/build-release.md](references/build-release.md) |
