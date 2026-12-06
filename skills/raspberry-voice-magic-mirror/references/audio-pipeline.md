# 语音音频链路：上下行、AGC/AEC、混音闪避、音量与噪音

## 上行链路（麦克风 → 云端）

`_input_callback`（`audio_codec.py`）：

1. 设备采集 → 转换器 `convert_input`：多声道下混为 mono，重采样到输入采样率。
2. AEC（若启用且 active）：以播放回调抽取的 far 参考消回声；旁路时原样返回。
3. 输入前置 AGC `_apply_input_agc`：按帧 RMS 把偏弱语音抬向目标幅度；高电平平滑旁路，避免增益抽吸切碎唤醒词。
4. 编码门控：仅在通道已开且应采集时才做 Opus 编码；待机 LISTENING 态未开上行通道时跳过编码，避免空编码浪费 CPU。
5. 编码后异步发送；先判 `is_audio_channel_opened()`，再 `_should_send_microphone_audio()`（静音期 + `should_capture_audio()`）。

采样/帧：输入 16000Hz 1ch，帧大小 320 样本（20ms）；设备采集 44100Hz 1ch。

## 下行链路（云端/本地 → 音箱）

`_output_callback` → `_pull_mixed`：

1. 分别从 TTS FIFO、提醒音 FIFO、音乐 FIFO 取 n 样本。
2. 状态机读当前状态，定闪避目标增益。
3. 平滑逼近目标（压低快 attack、恢复慢 release），人声在场刷新尾音保持计数。
4. voice = TTS（或 alert，混合后 clip）；`music = music * duck_gain * music_boost`；混音后 clip 到 [-1,1]。
5. 转换器 `convert_output`：重采样到输出采样率、上混到 2ch，写设备。

输出设备 44100Hz 2ch；Opus 输出 24000Hz；音乐解码 24000Hz mono。

## 混音闪避（sidechain ducking）

对话/播报时把音乐退到背景，人声优先，不暂停音乐：

- `_DUCK_GAIN_IDLE = 1.00` 空闲正常。
- `_DUCK_GAIN_LISTENING = 0.30` 唤醒后听用户说话，保留一点背景。
- `_DUCK_GAIN_SPEAKING = 0.18` 小智播报，音乐退到很轻。
- `_DUCK_ATTACK_K = 0.35`（约 60ms 到位压低）；`_DUCK_RELEASE_K = 0.06`（约 400ms 缓回升）；尾音保持 `_DUCK_TAIL_CHUNKS = 12`（约 240ms），防人声尾音后音乐突兀回弹。

## 缓冲与水位（抗弱网/抗抖动）

- TTS FIFO 上限 10.0s；音乐 FIFO 上限 4.0s。
- 音乐背压目标水位 `_MUSIC_BACKLOG_TARGET_S`：过薄（0.30s）会稳定后仍周期性三路全空填静音，表现为断续/打颤；加厚到 1.20s 后稳定水位约 1.17s、零见底回调，CPU 不增加，起播填满约 4~5 秒。
- 混音块 `_mix_chunk = 20ms`。

## 输入前置 AGC

常量（`audio_codec.py` 顶部）：

- `_INPUT_AGC_ENABLED`：总开关。
- `_INPUT_AGC_TARGET_RMS = 0.10`；`_INPUT_AGC_MAX_GAIN = 11.0`；`_INPUT_AGC_MIN_RMS = 0.001`。
- `_INPUT_AGC_ATTACK = 0.70`；`_INPUT_AGC_RELEASE = 0.05`。
- `_INPUT_AGC_BYPASS_RMS = 0.12`；`_INPUT_AGC_BYPASS_RELAX = 0.08`。

**结论**：max 11 倍自动放大容易把麦克风底噪/电路电流声一并抬出。蓝牙音箱对话出现电流背景噪音时，先关 AGC（`ENABLED=False`）做对照；若远场唤醒/说话变迟钝，再改轻增益（压上限到 3 倍左右）而不是彻底关。备份 `.bak-<日期>-gain`。

## AEC

`AEC_OPTIONS.ENABLED` 控制是否创建 AEC 引擎；引擎 `active=False` 时旁路。AEC 以本设备自播放为 far 参考。当前部署 AEC 为关闭状态；若开 AEC，注意 far 帧延迟 `FRAME_DELAY` 与缓冲长度比例 `FILTER_LENGTH_RATIO`。

## 系统音量链路

音量走 Pulse/PipeWire **默认 sink 层**，不绑死 ALSA 声卡编号；换出声设备（USB/蓝牙/3.5mm）无需改代码。

`plugins/audio.py` 音量常量：

- `_VOLUME_TARGET = "@DEFAULT_SINK@"`。
- `_BOOT_VOLUME_PCT`：启动固定输出音量（曾为 100 满幅，高音量暴露蓝牙本底噪声；收敛到适中值）。
- `_VOLUME_START_PCT` 提醒起始；`_VOLUME_CEIL_PCT` 提醒渐进封顶；`_VOLUME_DUCK_PCT` 交互临时压低；`_VOLUME_TTS_PCT` 播报临时压低；`_VOLUME_DUCK_MAX_S` duck 最长时长。
- `_ALARM_BOOST`：闹钟母带偏低，喂入前 +6dB（×1.995），clip 防削波；计时提醒不补。

读音量：`pactl get-default-sink` 取 sink 名，再 `pactl list sinks` 解析 Volume。`pactl` 16.1 **不支持** `get-volume`。设置：`pactl set-sink-volume @DEFAULT_SINK@ <pct>%`；手机面板另有 `wpctl set-volume` 兜底。

## 电流背景噪音排查路径

1. 先看是否输出满幅：把默认 sink 音量临时降到 70% 听是否减轻。减轻 → 是高音量暴露蓝牙/音箱本底噪声，固化较低 boot/ceil 音量。
2. 仍在 → 关输入 AGC，排除上行把底噪放大后串入链路。
3. 仍在 → 区分蓝牙 A2DP 链路抖动/量化噪声与音箱供电/功放硬件底噪：换有线/USB 音箱对比；检查音箱充电供电是否引入工频干扰。软件增益只能缓解后一类的暴露，不能消除硬件本底。
4. 日志无 underrun/overflow/掉线即可排除后端缓冲问题；sink-input 应为 `float32le 2ch 44100Hz`，`Corked: no`。

## 已验证死路 / 注意事项

- `amixer -c 3 sget PCM` 在蓝牙输出下控件不存在；音量以 Pulse 默认 sink 为准。
- 设备枚举可能返回 pulse 伪设备 `max_output_channels=32`，必须在设备层钳制 `min(channels,2)`，否则输出回调按 32 声道算，平白占 CPU。
- 转换器不要逐样本 Python 循环；用 numpy 切片、`np.ndarray` 缓冲复用（soxr `ResampleStream` quality="QQ"）。
- KWS `NUM_THREADS=1`；再降线程无效，zh onnx 推理本身有固定开销。
- pynput 快捷键后端在无 X 显示环境加载失败是**既有无关项**，不影响音频/音乐/音量链路。
