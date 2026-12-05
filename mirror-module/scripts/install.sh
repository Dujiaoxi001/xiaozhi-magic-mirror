#!/bin/bash
# 在新机器上重建项目所需的外部链接与开机自启。
#
# 项目本身是自包含的（MagicMirror + py-xiaozhi 两个文件夹），
# 系统里只多出这几处兼容软链，方便老脚本按老路径访问。
#
#   scripts/install.sh                 建立软链 + 写 labwc 自启
#   scripts/install.sh --no-autostart  只建软链

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MM_MODULE_DIR="$(dirname "$SCRIPT_DIR")"
MIRROR_DIR="$(dirname "$(dirname "$MM_MODULE_DIR")")"
PROJECT_ROOT="$(dirname "$MIRROR_DIR")"
XZ_HOME="$PROJECT_ROOT/py-xiaozhi"

echo "项目根:   $PROJECT_ROOT"
echo "语音目录: $XZ_HOME"
echo

# 1. 兼容软链：老代码 / 老脚本里写死的路径继续有效
mkdir -p "$HOME/.local/share"
ln -sfn "$XZ_HOME/.venv" "$HOME/venv"
ln -sfn "$XZ_HOME/userdata" "$HOME/.local/share/py-xiaozhi"
ln -sfn "$SCRIPT_DIR/start.sh" "$HOME/start-magicmirror.sh"
echo "软链已更新："
echo "  ~/venv                        -> $XZ_HOME/.venv"
echo "  ~/.local/share/py-xiaozhi     -> $XZ_HOME/userdata"
echo "  ~/start-magicmirror.sh        -> $SCRIPT_DIR/start.sh"
echo

# 2. 依赖检查（只提示，不自动安装）
[ -x "$XZ_HOME/.venv/bin/python" ] || echo "提示: 缺少 .venv —— 执行  python3 -m venv $XZ_HOME/.venv && $XZ_HOME/.venv/bin/pip install -r $XZ_HOME/requirements.txt"
[ -d "$XZ_HOME/userdata/config" ] || echo "提示: 缺少 userdata/config —— 首次部署需放入 config.json 并完成设备激活"
[ -d "$MIRROR_DIR/node_modules" ] || echo "提示: 缺少 node_modules —— 在 $MIRROR_DIR 下执行 npm install"

# 3. labwc 开机自启
if [ "${1:-}" != "--no-autostart" ]; then
    AUTO="$HOME/.config/labwc/autostart"
    mkdir -p "$(dirname "$AUTO")"
    if [ -f "$AUTO" ] && ! grep -q "MMM-XiaoZhi/scripts/start.sh" "$AUTO"; then
        cp -f "$AUTO" "$AUTO.bak-$(date +%Y%m%d%H%M%S)"
    fi
    cat > "$AUTO" <<EOF
#!/bin/bash
# labwc 会话自启：拉起 MagicMirror²（由 MMM-XiaoZhi/scripts/install.sh 生成）

export WAYLAND_DISPLAY="\${WAYLAND_DISPLAY:-wayland-0}"
# 屏幕逆时针旋转 90°（wlroots transform 270，等同 xrandr left）
(sleep 2; wlr-randr --output HDMI-A-2 --transform 270) &

nohup "$SCRIPT_DIR/start.sh" > "$XZ_HOME/userdata/logs/mm-autostart.log" 2>&1 &
EOF
    chmod +x "$AUTO"
    echo
    echo "已写入开机自启: $AUTO"
fi

chmod +x "$SCRIPT_DIR/start.sh" 2>/dev/null
echo "完成。"
