# 前端模块、蓝牙外设、守护自愈与开源发布

## 前端卡片模块开发

### MagicMirror 模块体系
- 模块在 `MagicMirror/config/config.js` 的 `modules[]` 注册；自研逻辑放 `modules/MMM-XiaoZhi/`。
- 模块三件套：`MMM-XiaoZhi.js`（前端视图/定时器/事件订阅）、`MMM-XiaoZhi.css`、`node_helper.js`（后端桥接、守护 spawn）。
- 前端通过事件总线订阅后端音乐/网络/系统提示/会话动作事件；手机面板走后端 webpanel（8180）。

### 已实现卡片
- **天气**：openmeteo provider；基础气温/体感 + 日出日落、月相、紫外线、生活指数（穿衣/洗车/运动等）；地点可 IP 自动定位或配置。
- **日历/纪念日**：日历视图、生日、结婚纪念日等按时间排序；日程待办可由手机端录入。
- **新闻 RSS**：聚合科技/国际局势/民生政策；选国内可用源，去掉来源显示；避免与音乐频谱循环互相叠加触发闪烁。
- **提醒/闹钟**：闹钟铃声可指定本地歌曲；提醒时间 1s 刷新；交互时音乐/提示音按 ducking 压低。
- **轮播卡**：每日一句/诗词等定时轮播，渐变切换、配色美化；位置固定、限定区域，避让其他模块。
- **分页控制器**：模块可分到不同页，fixed 模块常驻不翻页；自动轮换时间可关（手动点页码圆点）。

### 前端排障要点
- 弹窗残留：检查显隐节点与会话清理逻辑，切换场景时清理旧视图/旧播放器。
- 布局避让：卡片轮播/歌词/对话位分层定位，避免遮挡输入框或导航。
- 动画克制：装饰性循环动画越少越好；高频数据（天气/新闻）拉长 updateInterval。

## 蓝牙外设

### 配对与连接
- 后端蓝牙服务模块：扫描、配对、连接、状态机；注册为 MCP 语音工具；前端蓝牙设备卡片轮询状态。
- 运行后端的用户需加入 `bluetooth` 组，否则后端无权访问蓝牙栈。
- 输出为 A2DP sink，codec sbc，48000Hz 2ch；连接后 PipeWire 默认 sink 切到 `bluez_output.<mac>.1`。

### 音量链路与失效修复
- 音量控制从绑死 ALSA card3 改为 Pulse/PipeWire 默认 sink 层，跟随默认输出设备切换。
- 蓝牙连接后手机端音量失效：核对默认 sink 是否已切、音量命令是否作用到 `@DEFAULT_SINK@`；手机面板 `wpctl set-volume` 与 `pactl set-sink-volume` 双兜底。
- 音频设备热重载：设备变化时重建 AEC/转换器，far 参考采样率对齐。

## 守护与自愈

- `node_helper.js` spawn 后端 launcher，退出后 5 秒守护重启。
- 空闲自检自愈模块：周期性检查唤醒检测器/音频链路状态，卡死时自愈恢复。
- 重启后端只杀 launcher PID；重启前端杀 Electron 进程树后重跑 `start.sh`。
- 日志：后端 `userdata/logs/app.log`；前端启动 `userdata/logs/mm-autostart.log`。

## 开源发布流程

### 目录侦察与敏感扫描
- 先盘点目录内容，定位硬编码：平台 Cookie/凭证、API 密钥、设备 MAC、内网地址、个人信息。
- 配置与代码分离：敏感值进 `config.json`（不入库），仓库只留配置示例；本地真实配置副本**禁止外发/提交/上传**。
- 全量扫描后再本地提交；发布树与本地工作副本分离（本地 `release_pub/` 留分析脚本与副本，不进开源树）。

### 仓库结构与文档
- 干净发布目录 + `.gitignore`（venv、`userdata/`、缓存、本地副本、日志、备份 `.bak-*`）。
- 必备文档：README（功能、硬件、部署、配置项说明）、LICENSE、配置示例（脱敏）。
- 备份文件（`.bak-*`）、`_legacy/`、`tests/` 按需决定是否入库；历史视频相关残留不随发布树带出。

### Git 认证与推送
- GitHub basic auth 已不可用；使用 OAuth 设备流或 Personal Access Token (PAT)。
- 推送前确认发布树不含真实凭证；推送后复查仓库公开可见文件无敏感项。
- **主站 DNS 故障排障**：若 `api.github.com` 可达（200）而 `github.com` 443 握手超时（`curl` 返回 HTTP 000、12s 超时），多为主站域名被解析到不可达 IP。先 `getent hosts github.com` 核对解析结果；再用 `curl -m 8 --resolve github.com:443:<IP> -o /dev/null -w "%{http_code}" https://github.com/login/device` 逐个测可达主站 IP（140.82.121.x、20.205.243.x 等段）。确认可达 IP 后写入 `/etc/hosts` 固定：`<IP> github.com`。注意 OAuth 设备流的令牌端点在 `github.com` 域下，主站不通就拿不到 access_token。hosts 固定 IP 只是临时缓解，GitHub 主站 IP 会变更，失效后重新探测。
- 推送 URL 内嵌令牌：`https://x-access-token:<TOKEN>@github.com/<owner>/<repo>.git`；推送后把 remote url 还原为不含令牌的干净地址，临时令牌/设备码文件用完即删，不留在工作树或 git 配置里。

## 回滚约定

- 所有改动先存备份：后端 `.bak-<日期>-<用途>`、前端 `.bak-<日期>-<用途>`；模型原版放 `fp32_backup/` 之类子目录。
- 回滚直接用备份覆盖对应文件，再按上述守护方式重启对应进程。
- 涉及唤醒/音量/音频链路的改动，回归必查：唤醒能否命中、上下行是否出声、对话打断/误唤醒是否正常。
