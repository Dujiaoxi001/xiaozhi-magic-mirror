# 高 CPU / 卡顿归因与减负

## 归因原则

先分层采样，再决定在哪一层减负；不要一上来就换语言/拆进程。典型三层：

1. **后端原生计算库**：onnxruntime 推理、libopus 编解码、soxr 重采样。
2. **Python 封装层**：回调、状态判断、缓冲搬运、频谱/统计。
3. **前端渲染层**：Chromium 光栅/合成、labwc 合成器、页面 JS 定时器与动画。

树莓派 4B 仅 4 核，某核打满会传导为音频断续/画面掉帧。

## 后端采样方法

- **Python 栈采样**：`py-spy record --pid <PID> --duration 10 --rate 100 --format speedscope -o /tmp/spy.json`；解析叶子帧 + 线程名 + 栈聚合，过滤 IDLE 帧。
- **线程占用**：`top -H -p <pid>`，按线程 COMMAND 归类（KWS 解码线程、输入回调、播放主线程、输出回调、onnxruntime 线程池）。
- **进程占用**：`top -b -n 2 -d 2 -o %CPU`；以第二帧稳态为准，首帧未累计。
- 基线对照：暂停音乐采待机态，与播放态对比，区分常驻开销与音乐叠加开销。

### 已验证的后端结论

- 占 CPU 主体是原生 C / onnx / opus / soxr；这些原生调用一般释放 GIL。
- **拆多进程**不减少总计算量，反增 IPC 与内存拷贝；**换 Go/Rust/C 重写封装层**碰不到原生计算，提速有限。Python 层可挤的水分先挤干净。
- KWS `NUM_THREADS=1`；zh onnx 推理有固定单核开销，int8 量化在 ARM A72 + ort 1.18 上 int8 kernel 不全，提速有限，但内存带宽占用下降。
- 待机 LISTENING 态 `should_capture_audio()` 即 True，若未开上行通道仍无条件 Opus 编码会浪费 CPU；加编码门控后待机输入线程明显下降。

### 后端减负清单（已落地模式）

| 项 | 做法 |
|---|---|
| 转换器逐样本循环 | deque popleft 改 numpy 切片；缓冲改 `np.ndarray` 复用 |
| 声道浪费 | 设备枚举钳制 `min(channels,2)`，避免按 32 声道算输出回调 |
| 频谱计算 | 节流降帧；预计算 1024 点 Hanning 窗复用；播放循环先下混/转 float32 复用 |
| 待机空编码 | 通道未开/不应采集时跳过 Opus 编码 |
| KWS 模型 | fp32 → 官方同结构 int8 变体；原版备份可回滚 |
| 音频缓冲 | 加厚音乐背压水位，减少见底填静音导致的断续 |

## 前端渲染层归因

- **JS CPU profile**：CDP 连 renderer，抓数秒 Runtime/Profiler 热点聚合。若 profile 大部分 idle、`(program)` 占比高、自研定时器函数占比很低，说明开销不在页面 JS，而在软件光栅/合成。
- **线程定位**：`top -H` 看 gpu-process 的 `VizComp`（viz compositor）、renderer 的 `Compositor`、labwc 合成器各自占用。
- **对照实验**（CDP 注入 CSS/DOM，逐项归因，不改文件）：
  - 全停：`animation:none; transition:none` + canvas 清空 1×1。
  - 单停 animation / 单停 transition / 单清 canvas。
  - 隐藏自研模块 → 隐藏所有 `.module`（空白黑窗）。
  - 哪一项隐藏后线程占用不降，就证明高占用与该内容/模块/定时器无关，是壳在该 Wayland 软件渲染环境的固有开销。

### 前端减负结论与手段

- **透明窗口是高占用根源**：`transparent=true` 迫使 labwc 与 Chromium 合成器每帧做 alpha 混合。魔镜背景纯黑时改 `transparent=false`，gpu VizComp、renderer Compositor、labwc 占用可大幅下降，画面无视觉损失。
- **常驻动画盘点**：可见 animation 列表、transition 列表、canvas 尺寸/可见性；transition 只在切换瞬间生效，稳态不计开销。
- 候选进一步手段（按边际收益评估，会影响观感，先留观察）：降低频谱 canvas 刷新率、静态封面替掉黑胶旋转、静止时停歌名滚动、精简装饰性色环动画。
- 其他开关方向：评估 gpu 进程实际绑定 VC4/V3D 硬件还是 llvmpipe/swrast 软件 GL；核对 `--use-gl`、`--disable-gpu-compositing`、`disableHardwareAcceleration` 之间是否矛盾。改动需重启 Electron 对照，会短暂黑屏。

## 已验证死路 / 注意事项

- 自制 `cpu_procs.py` 对 kworker 计数有偏差（误读累计 TIME 增量）；占用以 `top` 实测为准。
- 浏览器侧无 `pidstat`/`glxinfo`；判断 GL 后端读 gpu 进程 `/proc/<pid>/maps` 加载的 gallium/驱动库与 `/proc/<pid>/fd` 打开的 DRM 设备。
- 本地浏览器 python3 无 `websocket` 模块；**后端 venv 有 `websockets`**，CDP 脚本用 venv python 跑。
- CDP：`http://127.0.0.1:9222/json` 取 page `webSocketDebuggerUrl`；renderer 重启后 page id 会变，每次重新取。
- renderer RES 偏高（数百 MB）是否内存泄漏需另查，不要和 CPU 归因混在一起。
- 临时注入的 CDP 样式/清空只在当前 renderer 会话有效，重启即恢复原状；验证完确认页面回到原状。
