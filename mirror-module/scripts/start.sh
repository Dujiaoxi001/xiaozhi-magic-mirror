#!/bin/bash
# MagicMirror² + XiaoZhi 启动脚本（项目自包含版）
#
# 目录约定（复制这两个文件夹即可复刻）：
#   <项目根>/MagicMirror          显示层
#   <项目根>/py-xiaozhi           语音层（含 .venv 与 userdata）
#
# 本脚本位于 <项目根>/MagicMirror/modules/MMM-XiaoZhi/scripts/start.sh
# 换机器后先跑一次同目录的 install.sh 重建软链与开机自启。

set +e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MM_MODULE_DIR="$(dirname "$SCRIPT_DIR")"
MIRROR_DIR="$(dirname "$(dirname "$MM_MODULE_DIR")")"
PROJECT_ROOT="$(dirname "$MIRROR_DIR")"
XZ_HOME="$PROJECT_ROOT/py-xiaozhi"

# py-xiaozhi 的运行时数据与解释器全部落在项目内，跟着文件夹走
export XIAOZHI_HOME="$XZ_HOME"
export XIAOZHI_DATA_DIR="$XZ_HOME/userdata"
export XIAOZHI_LOG_DIR="$XZ_HOME/userdata/logs"
export XIAOZHI_PYTHON="$XZ_HOME/.venv/bin/python"

# 日志级别：代码默认按 DEVELOPMENT 环境强制 DEBUG，会产生大量调试日志写盘。
# LOG_LEVEL 环境变量优先级最高，锁到 INFO 去掉 DEBUG 洪流、保留状态/心跳便于排障。
# 想进一步省盘可改 WARNING；临时排障可临时删掉这一行恢复 DEBUG。
export LOG_LEVEL=INFO

mkdir -p "$XIAOZHI_DATA_DIR" "$XIAOZHI_LOG_DIR"

# 麦克风采集增益：取 -6dB（108/120）折中。0dB 满档在喇叭贴近麦时易让
# 前置级过载、板载 DSP 抽吸；-12dB（96）远场语音又偏弱。弱信号由输入 AGC 补偿。
amixer -c 3 sset Mic 108 >/dev/null 2>&1 || true

# Node 走 nvm 的 v26.2.0（满足 MagicMirror 2.37 的引擎要求）
export NVM_DIR="$HOME/.nvm"
export ELECTRON_ENABLE_GPU=1
[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"
nvm use v26.2.0 >/dev/null 2>&1

# 图形 / 音频会话环境
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/1000}"
export PULSE_RUNTIME_PATH="${PULSE_RUNTIME_PATH:-/run/user/1000/pulse}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
export QT_QPA_PLATFORM="wayland;xcb"

cd "$MIRROR_DIR" || exit 1
exec npm start
