# MMM-XiaoZhi — MagicMirror² × py-xiaozhi 集成模块

将 [py-xiaozhi](https://github.com/huangjunsen0406/py-xiaozhi) AI 语音助手作为 **MagicMirror²** 的一个原生模块运行。
树莓派开机自动进入魔镜界面，屏幕实时显示小智状态与对话字幕，语音唤醒即可交流，
AI 通过 MCP 工具自动切换魔镜视图（音乐/天气/日历等）。

## 架构总览

```
┌─────────────────────────────────────────────────────────────┐
│                   MagicMirror² (Electron)                    │
│  ┌───────────────────────────────────────────────────────┐  │
│  │  MMM-XiaoZhi.js  (前端模块)                            │  │
│  │  ├─ 状态指示器 (idle/listening/speaking)               │  │
│  │  ├─ 实时对话字幕面板                                    │  │
│  │  └─ 音乐播放面板 (封面/歌词/进度)                       │  │
│  └──────────────────────┬────────────────────────────────┘  │
│                         │ SocketNotification (IPC)           │
│  ┌──────────────────────▼────────────────────────────────┐  │
│  │  node_helper.js  (后端桥接)                            │  │
│  │  ├─ 管理 Python 子进程 (py-xiaozhi)                    │  │
│  │  ├─ 解析 stdout JSON → SocketNotification              │  │
│  │  └─ 转发前端指令 → stdin JSON                          │  │
│  └──────────────────────┬────────────────────────────────┘  │
└─────────────────────────│───────────────────────────────────┘
                          │ stdin/stdout (JSON Lines)
┌─────────────────────────▼───────────────────────────────────┐
│              py-xiaozhi (Python asyncio)                     │
│  ├─ Wake Word Detection  (Sherpa-ONNX)                      │
│  ├─ Audio Pipeline        (Opus + AEC + VAD)                 │
│  ├─ WebSocket Protocol   (AI 服务端)                         │
│  ├─ MCP Server          (music/weather/screenshot/...)      │
│  └─ EventBus            (状态/字幕/工具调用事件)             │
└───────────────────────────────────────────────────────────────┘
```

## 快速安装

```bash
# 1. 安装 MagicMirror² (如尚未安装)
cd ~
git clone https://github.com/MagicMirrorOrg/MagicMirror.git
cd MagicMirror && npm install

# 2. 安装 py-xiaozhi
cd ~
git clone https://github.com/huangjunsen0406/py-xiaozhi.git
cd py-xiaozhi
uv sync --extra gui   # 或 pip install -e '.[gui]'

# 3. 安装本模块
cd ~/MagicMirror/modules
git clone <this-repo> MMM-XiaoZhi

# 4. 安装 Python 依赖到 MM 环境
cd ~/MagicMirror
pip install -r ../modules/MMM-XiaoZhi/requirements.txt

# 5. 配置 config.js — 添加模块
# 6. 配置 MMM-XiaoZhi/config.json — 指向 py-xiaozhi 路径
# 7. 运行
npm start
```

## 配置

### config.js (MagicMirror²)

```js
{
    module: "MMM-XiaoZhi",
    position: "fullscreen_above",  // 全屏覆盖层
    config: {
        pyXiaozhiPath: "/home/pi/py-xiaozhi",
        pythonExecutable: "/home/pi/py-xiaozhi/.venv/bin/python",
        showSubtitles: true,
        showMusicPanel: true,
        autoHideTimeout: 15000,
        wakeWord: "小智小智"
    }
}
```

### config.json (MMM-XiaoZhi)

```json
{
    "py_xiaozhi_path": "/home/pi/py-xiaozhi",
    "python_executable": "/home/pi/py-xiaozhi/.venv/bin/python",
    "xiaozhi_config_override": {
        "WAKE_WORD_OPTIONS": {
            "WAKE_WORD": "小智小智",
            "WAKE_WORD_LANG": "zh"
        }
    },
    "mcp_mirror_tools": {
        "enabled": true,
        "auto_switch_view": true
    }
}
```

## MCP 工具（AI → 魔镜界面控制）

| 工具名 | 功能 | 触发示例 |
|--------|------|----------|
| `mirror_switch_view` | 切换魔镜视图 | "显示天气" → 切到天气模块 |
| `mirror_play_music` | 播放音乐+切界面 | "播放周杰伦" → 音乐面板 |
| `mirror_show_message` | 屏幕弹通知 | "提醒我喝水" |
| `mirror_set_brightness` | 调节亮度 | "调暗屏幕" |
| `mirror_show_weather` | 显示天气详情 | "今天天气怎么样" |

## 开机自启

```bash
sudo cp ~/MagicMirror/modules/MMM-XiaoZhi/scripts/magicmirror.service /etc/systemd/system/
sudo systemctl enable magicmirror.service
sudo reboot
```

## 目录结构

```
MMM-XiaoZhi/
├── MMM-XiaoZhi.js        # 前端模块 (DOM渲染 + Socket通信)
├── node_helper.js         # 后端桥接 (Python子进程管理)
├── README.md
├── package.json
├── requirements.txt       # Python 依赖
├── config.json            # 模块配置
├── scripts/
│   ├── magicmirror.service   # systemd 服务
│   └── install.sh            # 一键安装
├── styles/
│   └── MMM-XiaoZhi.css   # 样式
├── public/
│   └── (静态资源)
└── python_bridge/
    ├── __init__.py
    ├── bridge.py          # py-xiaozhi EventBus 桥接器
    ├── mirror_mcp_tools.py  # 魔镜 MCP 工具定义
    └── launcher.py        # 启动器 (加载 py-xiaozhi + 注入桥接)
```

## 工作原理

1. **MagicMirror² 启动** → 加载 MMM-XiaoZhi 模块
2. **node_helper.js** 派生 Python 进程，运行 `python_bridge/launcher.py`
3. **launcher.py** 导入 py-xiaozhi 的 ServiceContainer，启动所有插件
4. **bridge.py** 订阅 py-xiaozhi 的 EventBus 事件：
   - `device_state_changed` → 状态变化 (idle→listening→speaking)
   - `stt_text` → 用户语音识别文本
   - `tts_text` → AI 回复文本 (流式)
   - `mcp_tool_call` → MCP 工具调用请求
5. 事件通过 **stdout JSON** 发送给 node_helper.js
6. node_helper.js 通过 **SocketNotification** 转发给前端 MMM-XiaoZhi.js
7. 前端更新 DOM：状态指示器、字幕面板、音乐面板

## 删除的多余功能

py-xiaozhi 原有三个 UI 模式 (GUI/CLI/GPIO)，本方案全部跳过：
- ❌ `src/ui/gui/` — PySide6 + QML 界面（魔镜自带 Electron 界面）
- ❌ `src/ui/cli/` — 命令行界面
- ❌ `src/ui/gpio/` — GPIO 按钮控制
- ❌ `src/plugins/ui.py` — 原 UI 插件（被桥接器替代）
- ❌ 快捷键插件 — 魔镜有自己的输入处理

只保留核心：**唤醒词 + 音频管线 + WebSocket 协议 + MCP 工具 + EventBus**
