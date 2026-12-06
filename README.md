# xiaozhi-magic-mirror

基于 [py-xiaozhi](https://github.com/huangjunsen0406/py-xiaozhi) 语音客户端，在树莓派（4B 实测）上搭建的 **语音智能魔镜**：语音唤醒 / 对话，屏幕展示天气、新闻、日程待办、纪念日、每日一句、歌词与音乐面板，并支持在线音乐播放、蓝牙音箱语音配对、手机 Web 控制面板与 Home Assistant 对接。

> 本仓库为在上游底座上的魔镜定制整包。后端底座版权归上游作者所有，详见 [LICENSE](LICENSE)。

## 功能

- **语音交互**：唤醒词「小智小智」本地唤醒（sherpa-onnx KWS），对话走云端大模型 + TTS；唤醒检测在独立守护线程运行，避免解码长尾阻塞音频实时回调。
- **魔镜屏显**：天气与生活指数、RSS 新闻聚合、日程待办 / 生日纪念日、每日一句 / 诗词、歌词上墙、音乐面板与音频频谱。
- **音乐**：酷狗 / 酷我双通道搜索，在线续播去重、当前首缓冲加厚、人声在场自动闪避音乐；歌词拉取。
- **蓝牙音频**：语音指令扫描 / 配对 / 连接蓝牙音箱，并跟随系统默认输出设备。
- **手机控制面板**：后端 `8180` 端口提供 Web 面板，可控制音乐、音量与查看状态。
- **提醒 / 闹钟**：日程提醒与闹钟铃声（支持本地曲目）。
- **Home Assistant**：可选接入家居状态与控制（需自行填写 HA 地址与长期访问令牌）。

## 界面预览

竖屏魔镜主屏：左上日期时间与日历，右侧天气与生活指数，左侧提醒闹钟与纪念日，底部为音乐卡片（封面、音频频谱、进度条）与语音唤醒提示。

![魔镜主屏界面](docs/screenshots/main-screen.png)

## 目录结构

```
xiaozhi-magic-mirror/
├── backend/                # py-xiaozhi 语音后端（含自研 MCP 工具）
│   ├── src/
│   │   ├── mcp/tools/     # 自研工具：music / weather / reminder / bluetooth /
│   │   │                  #   volume / screen / mirror / app / camera / screenshot
│   │   ├── plugins/       # 音频、会话、唤醒、UI 会话等插件
│   │   ├── audio_processing/  # 唤醒词检测（线程化）
│   │   └── webpanel/      # 手机 Web 面板后端
│   └── third_party/KuGouMusicApi/  # 第三方音乐解析服务（MIT, MakcRe）
├── mirror-module/          # MagicMirror² 前端模块 MMM-XiaoZhi
│   ├── MMM-XiaoZhi.js / .css
│   ├── node_helper.js
│   ├── python_bridge/      # 桥接后端 launcher
│   ├── scripts/ styles/ tests/ sounds/
├── config.example.json     # 后端配置模板（复制为 config.json 后填凭证）
├── skills/                 # 给 AI Agent 复用的开发/排障技能（见下节）
├── docs/screenshots/       # 界面截图
└── LICENSE
```

## 快速开始

### 1. 后端

要求 Python 3.10+、树莓派 ARM64（或 x86 Linux / macOS / Windows）。

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

**准备唤醒词模型**：仓库不含 `.onnx` 模型二进制。按 `backend/models/zh/README.md`
与 `backend/models/en/README.md` 放置 sherpa-onnx 中文 / 英文模型文件
（`encoder.onnx`、`decoder.onnx`、`joiner.onnx`、`tokens.txt` 等）。

**填写配置**：

```bash
mkdir -p userdata/config
cp ../config.example.json userdata/config/config.json
# 编辑 config.json，填入你的云端凭证、音乐 Cookie、HA 令牌等（见下节）
```

启动入口参考 `backend/main.py` 与 `backend/run_xiaozhi_for_mirror.py`。

### 2. 前端模块

在已安装 [MagicMirror²](https://github.com/MagicMirrorOrg/MagicMirror) 的环境中：

```bash
cp -r mirror-module <MagicMirror>/modules/MMM-XiaoZhi
```

按 `mirror-module/config.json` 中的注释，把 `py_xiaozhi_path`、`python_executable`
改为你本机后端与虚拟环境的实际路径；在 MagicMirror 的 `config.js` 中注册该模块。

### 3. 第三方音乐解析服务（可选）

`backend/third_party/KuGouMusicApi` 为独立第三方服务：

```bash
cd backend/third_party/KuGouMusicApi
npm install
cp .env.example .env   # 按需填写 platform / PORT / 设备标识等
# 按其 README 启动本地服务
```

## AI 辅助技能（skills/）

`skills/raspberry-voice-magic-mirror/` 是一套可复用的 Agent 技能，沉淀了本魔镜从搭建、模块开发、音频链路、音乐源接入、性能归因到开源发布的完整流程与踩坑结论。它不参与魔镜运行，仅供 AI 助手在复刻同类项目或排障时调用。

- **结构**：`SKILL.md`（总览、开发阶段、操作约定、参考导航）+ `references/`（架构目录、音频链路、音乐源、性能排障、构建发布五份参考）。
- **安装到自己的 Agent**：把 `skills/raspberry-voice-magic-mirror/` 整个文件夹复制到 Agent 工作区的 `.user_skills/` 目录下（即 `.user_skills/raspberry-voice-magic-mirror/`），重启/刷新会话后即可按描述自动触发。
- **触发场景**：从零搭建语音魔镜、开发天气/日历/提醒/新闻/音乐卡片、排查唤醒与上下行音频、混音闪避、音乐卡顿断续、电流背景噪音、高 CPU 占用、接入多通道音乐源、蓝牙配对与音量控制、发布前敏感扫描。
- 技能内不含任何账号、凭证、内网地址或硬件 MAC；路径均为通用占位说明。

## 需要自行填写的凭证（仓库不含任何账号信息）

`userdata/config/config.json` 中以下字段为敏感信息，**不会**进入公开仓库，需本机填写：

| 字段 | 说明 |
| --- | --- |
| `SYSTEM_OPTIONS.NETWORK.*` | 云端 WebSocket / MQTT 接入地址、访问令牌、账号密码、设备 ID |
| `CAMERA.VLapi_key` | 视觉大模型 API Key（不用视觉可留空） |
| `MUSIC.CREDENTIALS.kg.cookie` / `kw.cookie` | 酷狗 / 酷我登录 Cookie |
| `WEBPANEL.ACCESS_CODE` | 手机面板访问码（建议设置） |
| `WEBPANEL.HA_BASE_URL` / `HA_TOKEN` | Home Assistant 地址与长期访问令牌 |

> 复制配置时请确认只保留本机使用的 `config.json`；`config.example.json` 仅为模板。

## 上游与致谢

- 后端底座 [huangjunsen0406/py-xiaozhi](https://github.com/huangjunsen0406/py-xiaozhi) — MIT, Copyright (c) 2025 Junsen
- 音乐解析 [MakcRe/KuGouMusicApi](https://github.com/MakcRe/KuGouMusicApi) — MIT, Copyright (c) 2023 MakcRe
- 桌面框架 [MagicMirror²](https://github.com/MagicMirrorOrg/MagicMirror) — MIT
- 唤醒 / 语音识别运行时 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) — 以其官方许可证为准

## 协议

见 [LICENSE](LICENSE)。上游后端底座按 MIT 发布；魔镜自研模块同样按 MIT 发布；
第三方组件保留其各自目录内的 LICENSE。

## 免责声明

本项目仅供个人学习、研究与自用。在线音乐解析相关功能请遵守对应平台的服务条款、
版权规定与当地法律；**不得用于商用，不得用于绕过付费墙或 DRM 保护**。因使用本项目
产生的版权、账号或合规责任由使用者自行承担。
