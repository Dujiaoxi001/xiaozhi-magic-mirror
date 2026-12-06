# 架构、目录与启动链路

## 硬件与系统

- 树莓派 4B，4 核 Cortex-A72，4GB 内存；4 核调度，单线程瓶颈会直接表现为某核打满。
- 桌面会话：labwc（wlr 系 Wayland 合成器），`WAYLAND_DISPLAY=wayland-0`，`XDG_RUNTIME_DIR=/run/user/1000`。
- 音频输出：蓝牙 A2DP 音箱（sbc 48000Hz 2ch）；另有 HDMI、板载 mailbox 备用 sink。
- 后端运行时：venv Python 3.11.2；onnxruntime 1.18.0（仅 CPU provider），sherpa-onnx 1.13.3。

## 目录结构

```
~/                                    # 部署用户的家目录；目录/模块名按自己项目对应替换
├── MagicMirror/                      # 前端
│   ├── config/config.js              # 模块注册、electronSwitches、timeFormat/units
│   ├── js/electron.js                # BrowserWindow 选项、硬件加速开关
│   ├── modules/MMM-XiaoZhi/          # 自研魔镜模块
│   │   ├── MMM-XiaoZhi.js            # 前端逻辑：频谱/轮播/提醒/歌词/封面/蓝牙卡片
│   │   ├── MMM-XiaoZhi.css
│   │   ├── node_helper.js            # 后端守护：spawn launcher.py，退出 5s 重启
│   │   ├── python_bridge/launcher.py # 后端进程入口
│   │   ├── scripts/start.sh          # 启动环境注入 + npm start
│   │   ├── sounds/  styles/  tests/
│   └── defaultmodules/weather/providers/
├── py-xiaozhi/
│   ├── .venv/                        # Python 3.11.2，含 websockets
│   ├── src/
│   │   ├── audio_codecs/             # 编解码、转换器、混音、缓冲水位
│   │   ├── audio_processing/         # 唤醒词检测 KWS
│   │   ├── mcp/tools/                # music / volume 等 MCP 工具
│   │   ├── plugins/                  # audio / ui / ui_session / shortcuts
│   │   ├── core/  protocols/  activation/  bootstrap/
│   │   ├── ui/  utils/  webpanel/  constants/  logging/
│   ├── models/zh/                    # KWS 模型 encoder/decoder/joiner.onnx + tokens
│   └── userdata/
│       ├── config/config.json        # 运行配置（音频/唤醒/AEC/路径）
│       └── logs/app.log
└── release/xiaozhi-magic-mirror/     # 干净开源发布树
```

## 进程与端口

| 角色 | 进程 | 端口 | 说明 |
|---|---|---|---|
| MM web | Electron 主进程 | 8080 (0.0.0.0) | 前端页面服务 |
| 远程调试 | Electron renderer/gpu | 9222 (127.0.0.1) | CDP，取 `/json` |
| 手机面板 | Python 后端 | 8180 (0.0.0.0) | 8180 控制面板 |
| node 主线程 | node MainThread | 3000 (127.0.0.1) | MM 内部总线 |
| 后端服务 | `python_bridge/launcher.py` | — | 由 node_helper 守护 |

Electron 子进程类型：主进程、`type=gpu-process`、`type=renderer`、`type=utility`（network/audio）、zygote、broker。采样时先按 `--type=` 归类，避免把 gpu/renderer/utility 混算。

## 启动链路

1. labwc 自启：`~/.config/labwc/autostart` → `nohup modules/MMM-XiaoZhi/scripts/start.sh >> mm-autostart.log 2>&1 &`。
2. `start.sh` 注入 `XIAOZHI_HOME / XIAOZHI_DATA_DIR / XIAOZHI_LOG_DIR / XIAOZHI_PYTHON`、`LOG_LEVEL=INFO`、nvm 目录与 node v26.2.0、Wayland 运行时；末尾 `exec npm start`。
3. `package.json` `start:wayland`：`electron js/electron.js --ozone-platform=wayland --autoplay-policy=no-user-gesture-required --remote-debugging-port=9222`。
4. `electron.js`：`ELECTRON_ENABLE_GPU !== "1"` 时 `app.disableHardwareAcceleration()`；BrowserWindow `transparent/frame/fullscreen/hasShadow`；webPreferences `contextIsolation:true, nodeIntegration:false`。
5. `node_helper.js` 启动后 spawn 后端 `python_bridge/launcher.py`；后端退出 5 秒后守护重启。

## 配置位置

- **后端**：`py-xiaozhi/userdata/config/config.json`；回落副本 `~/.local/share/py-xiaozhi/config/config.json`，改动后两处核对一致性。
  - `AUDIO_DEVICES`：input/output device `pulse`，44100Hz，输入 1ch、输出 2ch，opus 输出 24000Hz，帧长 20ms。
  - `WAKE_WORD_OPTIONS`：USE_WAKE_WORD、MODEL_PATH、NUM_THREADS=1、PROVIDER=cpu、MAX_ACTIVE_PATHS=2、KEYWORDS_SCORE/THRESHOLD、WAKE_WORD、WAKE_WORD_LANG。
  - `AEC_OPTIONS`：ENABLED、MUSIC_PARALLEL、FRAME_DELAY、ENABLE_PREPROCESS、BUFFER_MAX_LENGTH、FILTER_LENGTH_RATIO。
- **前端**：`MagicMirror/config/config.js` 的 `electronSwitches`（当前仅 autoplay-policy）、`modules[]` 注册。

## 守护与自愈

- 后端 launcher 由 node_helper 守护重启；另有空闲自检自愈模块处理唤醒检测器卡死等状态。
- 重启后端：`OLD=$(pgrep -f "python_bridge/launcher.py" | head -1); kill $OLD; sleep 8`。**禁止** `pkill -f launcher.py`（模式匹配到自身 shell，exit 128）。
- 前端重载/重启：杀 Electron 进程树后重新 `bash scripts/start.sh`；重启后 CDP page id 会变。

## 关键代码索引（后端）

| 关注点 | 文件 |
|---|---|
| 输入/输出回调、AGC、闪避、缓冲水位、混音 | `src/audio_codecs/audio_codec.py` |
| 下混/重采样转换器 | `src/audio_codecs/audio_converter.py` |
| 音乐流式解码 | `src/audio_codecs/music_decoder.py` |
| 播放循环、频谱、音乐写 FIFO | `src/mcp/tools/music/playback.py` |
| 唤醒检测线程/状态处理 | `src/audio_processing/wake_word_detect.py` |
| 上行编码门控、静音判断、系统音量 | `src/plugins/audio.py` |
| 设备枚举/声道钳制 | `src/utils/audio_device.py` |
| 音量工具注册/后端实现 | `src/mcp/tools/volume/` |
| 手机面板 | `src/webpanel/` |
