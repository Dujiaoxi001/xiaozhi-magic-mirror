/**
 * node_helper.js — MMM-XiaoZhi 后端桥接 (v4)
 *
 * 负责 spawn Python 启动器、解析其 stdout JSON 行并转发到前端；
 * 把前端控件操作转发为 stdin 命令发给 Python。
 */
const NodeHelper = require("node_helper");
const { spawn } = require("child_process");
const path = require("path");
const fs = require("fs");

// 项目根目录 = MagicMirror/modules/MMM-XiaoZhi/../../..（MagicMirror 与 py-xiaozhi 的公共父目录）
const PROJECT_ROOT = path.resolve(__dirname, "..", "..", "..");

module.exports = NodeHelper.create({
    defaults: {
        // 留空表示自动探测；也可在 config.js 或用环境变量 XIAOZHI_HOME / XIAOZHI_PYTHON / XIAOZHI_DATA_DIR 覆盖
        xiaozhiPath: "",
        pythonExecutable: "",
        dataDir: "",
        wakeWord: "你好小智",
        showSubtitles: true,
        showMusicPanel: true,
        maxRestarts: 50,
        restartDelay: 5000,
    },

    start: function () {
        console.log("[MMM-XiaoZhi] node_helper started");
        this.pythonProcess = null;
        this.restartCount = 0;
        this.isShuttingDown = false;
        this.config = Object.assign({}, this.defaults, this.config || {});
        this._resolvePaths();
        console.log("[MMM-XiaoZhi] projectRoot = " + PROJECT_ROOT);
        console.log("[MMM-XiaoZhi] xiaozhiPath = " + this.config.xiaozhiPath);
        console.log("[MMM-XiaoZhi] pythonExecutable = " + this.config.pythonExecutable);
        console.log("[MMM-XiaoZhi] dataDir = " + this.config.dataDir);
        this._registerMirrorRoutes();
        this.startPythonProcess();
        this._startWeatherExtraPoll();
        this._startNewsPoll();
        this._startBoardPoll();
        this._startAuthPoll();
        this._startBluetoothPoll();
    },

    // 定时拉取后端天气补充（日出日落/月相/紫外线/生活指数），转发到前端轮播卡
    // 失败时 10 秒快速重试（后端启动晚于 helper），成功后恢复 5 分钟刷新
    _startWeatherExtraPoll: function () {
        const poll = async () => {
            let ok = false;
            try {
                const resp = await fetch("http://127.0.0.1:8180/api/weather/extra");
                const json = await resp.json();
                console.log("[MMM-XiaoZhi] weather extra ok=" + json.ok + " 日出" + json.sunrise + " 日落" + json.sunset);
                this.sendSocketNotification("XIAOZHI_WEATHER_EXTRA", json);
                ok = true;
            } catch (e) {
                console.log("[MMM-XiaoZhi] weather extra fetch failed: " + e);
            }
            const delay = ok ? 5 * 60 * 1000 : 10 * 1000;
            this._wxExtraTimer = setTimeout(poll, delay);
        };
        poll();
    },

    // 定时拉取新闻聚合（科技/国际/政策），失败 30 秒重试，成功后 15 分钟刷新
    _startNewsPoll: function () {
        const poll = async () => {
            let ok = false;
            try {
                const resp = await fetch("http://127.0.0.1:8180/api/news");
                const json = await resp.json();
                const n = (json.items || []).length;
                console.log("[MMM-XiaoZhi] news ok=" + n + " 条");
                this.sendSocketNotification("XIAOZHI_NEWS", json);
                ok = true;
            } catch (e) {
                console.log("[MMM-XiaoZhi] news fetch failed: " + e);
            }
            const delay = ok ? 15 * 60 * 1000 : 30 * 1000;
            this._newsTimer = setTimeout(poll, delay);
        };
        poll();
    },

    // 定时拉取待办 / 生日纪念日备忘，失败 30 秒重试，成功后 10 分钟刷新
    _startBoardPoll: function () {
        const poll = async () => {
            let ok = false;
            try {
                const resp = await fetch("http://127.0.0.1:8180/api/board");
                const json = await resp.json();
                const nt = (json.todos || []).length;
                const na = (json.anniversaries || []).length;
                console.log("[MMM-XiaoZhi] board ok=" + nt + " 待办 / " + na + " 纪念日");
                this.sendSocketNotification("XIAOZHI_BOARD", json);
                ok = true;
            } catch (e) {
                console.log("[MMM-XiaoZhi] board fetch failed: " + e);
            }
            const delay = ok ? 10 * 60 * 1000 : 30 * 1000;
            this._boardTimer = setTimeout(poll, delay);
        };
        poll();
    },

    // 定时拉取音乐通道登录凭证状态；对未登录通道顺带取二维码，推到魔镜屏显示
    _startAuthPoll: function () {
        const poll = async () => {
            try {
                const statusResp = await fetch("http://127.0.0.1:8180/api/music/auth/status");
                const status = await statusResp.json();
                const channels = status.channels || {};
                const out = {};
                for (const src of ["kw", "kg"]) {
                    const ch = channels[src] || { has_cookie: false, cookie_len: 0 };
                    out[src] = { has: !!ch.has_cookie, qr: "", url: "" };
                    if (!ch.has_cookie) {
                        try {
                            const qrResp = await fetch(`http://127.0.0.1:8180/api/music/auth/qrcode?src=${src}`);
                            const qr = await qrResp.json();
                            out[src].qr = qr.qrcode || "";
                            out[src].url = qr.url || "";
                        } catch (e) {
                            console.log("[MMM-XiaoZhi] auth qrcode fetch failed: " + e);
                        }
                    }
                }
                this.sendSocketNotification("XIAOZHI_MUSIC_AUTH", { channels: out });
            } catch (e) {
                console.log("[MMM-XiaoZhi] auth status fetch failed: " + e);
            }
            this._authTimer = setTimeout(poll, 25 * 1000);
        };
        poll();
    },

    // 定时拉取蓝牙配对/连接状态，转发到魔镜蓝牙卡片；扫描/连接中 3 秒刷新，失败 10 秒重试
    _startBluetoothPoll: function () {
        const poll = async () => {
            let ok = false;
            try {
                const resp = await fetch("http://127.0.0.1:8180/api/bluetooth");
                const json = await resp.json();
                this.sendSocketNotification("XIAOZHI_BLUETOOTH", json);
                ok = true;
            } catch (e) {
                console.log("[MMM-XiaoZhi] bluetooth fetch failed: " + e);
            }
            const delay = ok ? 3 * 1000 : 10 * 1000;
            this._btTimer = setTimeout(poll, delay);
        };
        poll();
    },

    _resolvePaths: function () {
        const home = process.env.HOME || "";
        const cfgPath = (this.config.xiaozhiPath || "").trim();
        const pathCandidates = [
            cfgPath,
            (process.env.XIAOZHI_HOME || "").trim(),
            path.join(PROJECT_ROOT, "py-xiaozhi"),
            path.join(home, "py-xiaozhi"),
        ];
        for (const c of pathCandidates) {
            if (c && this._dirExists(c)) {
                this.config.xiaozhiPath = c;
                break;
            }
        }

        const cfgPy = (this.config.pythonExecutable || "").trim();
        const pyCandidates = [
            cfgPy,
            (process.env.XIAOZHI_PYTHON || "").trim(),
            this.config.xiaozhiPath ? path.join(this.config.xiaozhiPath, ".venv", "bin", "python") : "",
            path.join(PROJECT_ROOT, "venv", "bin", "python"),
            home ? path.join(home, "venv", "bin", "python") : "",
            "python3",
        ];
        for (const c of pyCandidates) {
            if (c && (c === "python3" || this._fileExists(c))) {
                this.config.pythonExecutable = c;
                break;
            }
        }

        // 运行时数据（config / logs / keywords / reminders.json）默认放 py-xiaozhi/userdata
        const cfgData = (this.config.dataDir || "").trim();
        this.config.dataDir = cfgData
            || (process.env.XIAOZHI_DATA_DIR || "").trim()
            || path.join(this.config.xiaozhiPath || PROJECT_ROOT, "userdata");
    },

    _dirExists: function (p) {
        try { return fs.existsSync(p) && fs.statSync(p).isDirectory(); } catch (e) { return false; }
    },

    // 对外 HTTP 回调：后端工具（翻页/备忘等）GET 本机 /mirror/action，
    // helper 收到后经 socket 转发到前端，前端再广播给 MMM-pages。
    _registerMirrorRoutes: function () {
        if (!this.expressApp) {
            console.log("[MMM-XiaoZhi] expressApp unavailable, mirror action route skipped");
            return;
        }
        this.expressApp.get("/mirror/action", (req, res) => {
            const action = String(req.query.action || "");
            const pageRaw = req.query.page;
            console.log("[MMM-XiaoZhi] mirror action: " + action + " page=" + pageRaw);
            this.sendSocketNotification("XIAOZHI_MIRROR_ACTION", {
                action: action,
                page: pageRaw != null && pageRaw !== "" ? Number(pageRaw) : null,
            });
            res.json({ status: "ok", action: action });
        });
        console.log("[MMM-XiaoZhi] mirror action route registered");
    },

    _fileExists: function (p) {
        try { return fs.existsSync(p) && fs.statSync(p).isFile(); } catch (e) { return false; }
    },

    startPythonProcess: function () {
        if (this.isShuttingDown) return;

        const launcherPath = path.join(__dirname, "python_bridge", "launcher.py");
        if (!this._fileExists(launcherPath)) {
            console.error("[MMM-XiaoZhi] launcher.py not found: " + launcherPath);
            return;
        }

        const env = Object.assign({}, process.env, {
            PY_XIAOZHI_PATH: this.config.xiaozhiPath,
            XIAOZHI_PATH: this.config.xiaozhiPath,
            XIAOZHI_HOME: this.config.xiaozhiPath,
            XIAOZHI_DATA_DIR: this.config.dataDir,
            PYTHONPATH: this.config.xiaozhiPath,
            PYTHONIOENCODING: "utf-8",
        });

        console.log("[MMM-XiaoZhi] Spawning: " + this.config.pythonExecutable + " " + launcherPath);

        this.pythonProcess = spawn(this.config.pythonExecutable, [launcherPath], {
            env: env,
            stdio: ["pipe", "pipe", "pipe"],
        });

        let stdoutBuffer = "";
        this.pythonProcess.stdout.on("data", (data) => {
            stdoutBuffer += data.toString();
            const lines = stdoutBuffer.split("\n");
            stdoutBuffer = lines.pop();
            for (const line of lines) {
                if (!line.trim()) continue;
                this._handlePythonMessage(line);
            }
        });

        this.pythonProcess.stderr.on("data", (data) => {
            const msg = data.toString().trim();
            if (msg) console.log("[MMM-XiaoZhi] [Python] " + msg);
        });

        this.pythonProcess.on("exit", (code, signal) => {
            console.log("[MMM-XiaoZhi] Python exited (code=" + code + ", signal=" + signal + ")");
            this.pythonProcess = null;
            if (this.isShuttingDown) return;
            if (this.restartCount < this.config.maxRestarts) {
                this.restartCount++;
                console.log("[MMM-XiaoZhi] Restarting in " + this.config.restartDelay + "ms (attempt " + this.restartCount + ")");
                setTimeout(() => this.startPythonProcess(), this.config.restartDelay);
            } else {
                console.error("[MMM-XiaoZhi] Max restarts reached!");
            }
        });
    },

    _handlePythonMessage: function (rawLine) {
        let msg;
        try {
            msg = JSON.parse(rawLine);
        } catch (e) {
            console.log("[MMM-XiaoZhi] " + rawLine);
            return;
        }

        switch (msg.type) {
            case "log":
                console.log("[MMM-XiaoZhi] " + msg.message);
                break;
            case "error":
                console.error("[MMM-XiaoZhi] ERROR: " + msg.message);
                this.sendSocketNotification("XIAOZHI_ERROR", { message: msg.message });
                break;
            case "ready":
                console.log("[MMM-XiaoZhi] Ready!");
                this.sendSocketNotification("XIAOZHI_READY", msg);
                break;
            case "state_change":
                this.sendSocketNotification("XIAOZHI_STATE_CHANGE", { state: msg.state, previous: msg.previous });
                break;
            case "subtitle":
                this.sendSocketNotification("XIAOZHI_SUBTITLE", { role: msg.role, text: msg.text });
                break;
            case "emotion":
                this.sendSocketNotification("XIAOZHI_EMOTION", { emotion: msg.emotion });
                break;
            case "music_update":
                this.sendSocketNotification("XIAOZHI_MUSIC_UPDATE", {
                    state: msg.state, song: msg.song, position: msg.position,
                    duration: msg.duration, pause_source: msg.pause_source,
                    artist: msg.artist, album: msg.album, cover: msg.cover,
                });
                break;
            case "lyrics_update":
                this.sendSocketNotification("XIAOZHI_LYRICS_UPDATE", { text: msg.text, time_sec: msg.time_sec });
                break;
            case "music_spectrum":
                this.sendSocketNotification("XIAOZHI_MUSIC_SPECTRUM", { bars: msg.bars || [] });
                break;
            case "reminder_update":
                this.sendSocketNotification("XIAOZHI_REMINDER_UPDATE", msg.data || {});
                break;
            case "reminder_due":
                this.sendSocketNotification("XIAOZHI_REMINDER_DUE", msg.data || {});
                break;
            case "screen_state":
                console.log("[MMM-XiaoZhi] screen on=" + (msg.data && msg.data.on) + " mode=" + (msg.data && msg.data.mode) + " reason=" + (msg.data && msg.data.reason));
                this.sendSocketNotification("XIAOZHI_SCREEN_STATE", msg.data || {});
                break;
            case "connection":
                this.sendSocketNotification("XIAOZHI_CONNECTION", { connected: msg.connected, error: msg.error });
                break;
            case "music_status":
                this.sendSocketNotification("XIAOZHI_MUSIC_STATUS", msg);
                break;
            case "music_error":
                console.error("[MMM-XiaoZhi] music error: " + msg.message);
                break;
            default:
                break;
        }
    },

    _sendToPython: function (payload) {
        if (!this.pythonProcess || !this.pythonProcess.stdin) return;
        try {
            this.pythonProcess.stdin.write(JSON.stringify(payload) + "\n");
        } catch (e) {
            console.error("[MMM-XiaoZhi] write stdin failed: " + e);
        }
    },

    socketNotificationReceived: function (notification, payload) {
        payload = payload || {};
        switch (notification) {
            case "XIAOZHI_SEND_TEXT":
                this._sendToPython({ type: "send_text", text: payload.text });
                break;
            case "XIAOZHI_ABORT":
                this._sendToPython({ type: "abort" });
                break;
            case "XIAOZHI_START":
                this._sendToPython({ type: "start_conversation" });
                break;
            case "XIAOZHI_STOP":
                this._sendToPython({ type: "stop_listening" });
                break;
            case "XIAOZHI_MUSIC":
                this._sendToPython({ type: "music", action: payload.action, position: payload.position, percent: payload.percent });
                break;
            case "XIAOZHI_RESTART":
                this.restartCount = 0;
                if (this.pythonProcess) this.pythonProcess.kill();
                setTimeout(() => this.startPythonProcess(), 500);
                break;
            default:
                break;
        }
    },

    stop: function () {
        this.isShuttingDown = true;
        if (this._wxExtraTimer) clearTimeout(this._wxExtraTimer);
        if (this._newsTimer) clearTimeout(this._newsTimer);
        if (this._boardTimer) clearTimeout(this._boardTimer);
        if (this._authTimer) clearTimeout(this._authTimer);
        if (this.pythonProcess) this.pythonProcess.kill();
    },
});
