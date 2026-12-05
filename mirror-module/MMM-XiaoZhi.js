/* global Module */

// 每日一句 / 诗词本地库：中部轮播卡第一张使用，纯前端轮换，不依赖外部接口
const XZ_QUOTES = [
    { text: "愿你所求皆如愿，所行皆坦途。", source: "共勉" },
    { text: "山高路远，看世界，也找自己。", source: "共勉" },
    { text: "日日是好日，步步生莲花。", source: "共勉" },
    { text: "长风破浪会有时，直挂云帆济沧海。", source: "李白" },
    { text: "面朝大海，春暖花开。", source: "海子" },
    { text: "保持热爱，奔赴山海。", source: "共勉" },
    { text: "心有山海，静而不争。", source: "共勉" },
    { text: "且将新火试新茶，诗酒趁年华。", source: "苏轼" },
    { text: "慢慢来，一切都来得及。", source: "共勉" },
    { text: "星光不问赶路人，时光不负有心人。", source: "共勉" },
    { text: "生活明朗，万物可爱。", source: "共勉" },
    { text: "行到水穷处，坐看云起时。", source: "王维" },
    { text: "把平凡的日子，过成喜欢的模样。", source: "共勉" },
    { text: "不负光阴，不负自己。", source: "共勉" },
    { text: "春有百花秋有月，夏有凉风冬有雪。", source: "无门慧开" },
    { text: "温柔半两，从容一生。", source: "共勉" },
];

Module.register("MMM-XiaoZhi", {
    defaults: {
        wakeWord: "你好小智",
        showSubtitles: true,
        showMusicPanel: true,
        updateInterval: 300,
    },

    start: function () {
        this.state = "idle";
        this.prevState = "idle";
        this.connection = "unknown"; // unknown | connected | disconnected
        this.connectionError = "";
        this.ready = false;
        this.emotion = "neutral";
        // 只保留当前这一条对话，换人即替换，不叠加历史
        this.current = { role: "", text: "" };
        this.music = { state: "", song: "", position: 0, duration: 0, paused: false, artist: "", album: "", cover: "" };
        this.lyrics = "";
        // 计时/闹钟事件
        this.reminders = [];
        this._reminderTick = null;
        this._reminderNode = null;
        this._currentPage = 0;      // 当前分页索引（由 MMM-pages 的 NEW_PAGE 通知同步）
        this._updateTimer = null;
        this._audioCtx = null;
        this._alarmAudio = null;
        this._clearTimer = null;
        this._wxObserver = null;
        this._wxTimer = null;
        // 频谱动画引擎
        this._specBars = [];
        this._specValues = [];
        this._specPhase = [];
        this._spectrum = null;      // 后端推送的真实柱值 0-1 数组
        this._specRaf = null;
        this._specTick = 0;
        this._discAngle = 0;        // 黑胶圆盘旋转角度（JS 驱动，重建后保留）
        this._specDisc = null;
        // 长歌名横向滚动（JS 驱动，位移跨重建保留）
        this._songTrack = null;
        this._songBox = null;
        this._songOffset = null;
        this._songW = 0;
        this._songC = 0;
        this._songText = "";
        // 中部轮播卡组：每日一句等信息卡自动交替展示
        this._carouselCards = [];
        this._carouselTimer = null;
        this._cardIndex = 0;
        this._carouselBox = null;
        this._quoteIndex = new Date().getDate() % XZ_QUOTES.length;
        this.weatherExtra = null;
        this.news = [];
        this.board = { todos: [], anniversaries: [] };
        // 蓝牙配对/连接状态：state/message/current/devices/default_sink
        this.bluetooth = { state: "idle", message: "", current: null, devices: [], default_sink: "" };
        // 音乐通道登录态：kw 酷我 / kg 酷狗；has=是否已存凭证，qr=二维码 dataURL，url=回填页地址
        this.auth = {
            kw: { has: false, qr: "", url: "" },
            kg: { has: false, qr: "", url: "" },
        };
        this._todoNode = null;
        this._setupWeatherBeautifier();
        this.screenOn = true;
        this._screenBlank = null;
        this._ensureScreenBlank();
        this.sendSocketNotification("XIAOZHI_CONFIG", this.config);
    },

    requestUpdate: function () {
        if (this._updateTimer) return;
        this._updateTimer = setTimeout(() => {
            this._updateTimer = null;
            this.updateDom();
        }, this.config.updateInterval);
    },

    socketNotificationReceived: function (notification, payload) {
        payload = payload || {};
        switch (notification) {
            case "XIAOZHI_READY":
                this.ready = true;
                this.requestUpdate();
                break;

            case "XIAOZHI_STATE_CHANGE":
                this.prevState = this.state;
                this.state = payload.state || this.state;
                // 进入聆听（唤醒成功 / 手动开始）的边沿：给提示音 + 光环反馈
                if (this.state === "listening" && this.prevState !== "listening") {
                    this._onActive();
                }
                this.requestUpdate();
                break;

            case "XIAOZHI_SUBTITLE":
                this._onSubtitle(payload.role, payload.text);
                this.requestUpdate();
                break;

            case "XIAOZHI_EMOTION":
                this.emotion = payload.emotion || this.emotion;
                this.requestUpdate();
                break;

            case "XIAOZHI_MUSIC_UPDATE": {
                const prev = this.music || {};
                // 元数据（状态/曲目/艺术家/专辑/封面）变化才需要重建面板；
                // 仅 position/duration 变化是每秒进度心跳，局部刷新进度条即可，
                // 否则整树重建会让轮播卡、待办反复重绘并重播过渡动画而闪烁。
                const metaChanged =
                    (payload.state || "") !== (prev.state || "") ||
                    (payload.song || "") !== (prev.song || "") ||
                    (payload.artist || "") !== (prev.artist || "") ||
                    (payload.album || "") !== (prev.album || "") ||
                    (payload.cover || "") !== (prev.cover || "");
                this.music = {
                    state: payload.state || "",
                    song: payload.song || "",
                    position: payload.position || 0,
                    duration: payload.duration || 0,
                    paused: payload.state === "paused",
                    artist: payload.artist || "",
                    album: payload.album || "",
                    cover: payload.cover || "",
                };
                if (payload.state === "stopped" || payload.state === "completed") {
                    this.lyrics = "";
                    this.music.song = "";
                    this.music.cover = "";
                    this._stopSpectrumLoop();
                }
                if (metaChanged) {
                    this.requestUpdate();
                } else {
                    this._updateMusicProgress();
                }
                break;
            }

            case "XIAOZHI_LYRICS_UPDATE":
                this.lyrics = this._cleanLyric(payload.text || "");
                // 已有歌词元素时只改文字，不整树重建（避免切句时轮播/待办重播过渡）
                if (this._lyricNode) {
                    this._lyricNode.textContent = this.lyrics;
                    this._lyricNode.style.display = this.lyrics ? "" : "none";
                } else {
                    this.requestUpdate();
                }
                break;

            case "XIAOZHI_MUSIC_SPECTRUM":
                this._spectrum = Array.isArray(payload.bars) ? payload.bars : null;
                break;

            case "XIAOZHI_REMINDER_UPDATE":
                this._onReminderUpdate(payload);
                break;

            case "XIAOZHI_REMINDER_DUE":
                this._onReminderDue(payload);
                break;

            case "XIAOZHI_SCREEN_STATE":
                this._applyScreenState(payload);
                break;

            case "XIAOZHI_CONNECTION":
                this.connection = payload.connected ? "connected" : "disconnected";
                this.connectionError = payload.error || "";
                this.requestUpdate();
                break;

            case "XIAOZHI_ERROR":
                console.error("[MMM-XiaoZhi] " + (payload.message || ""));
                break;

            case "XIAOZHI_MIRROR_ACTION":
                this._mirrorAction(payload.action, payload.page);
                break;

            case "XIAOZHI_WEATHER_EXTRA":
                this.weatherExtra = (payload && payload.ok) ? payload : null;
                this.requestUpdate();
                break;

            case "XIAOZHI_NEWS":
                this.news = Array.isArray(payload.items) ? payload.items : [];
                this.requestUpdate();
                break;

            case "XIAOZHI_BOARD":
                this.board = {
                    todos: Array.isArray(payload.todos) ? payload.todos : [],
                    anniversaries: Array.isArray(payload.anniversaries) ? payload.anniversaries : [],
                };
                this.requestUpdate();
                break;

            case "XIAOZHI_BLUETOOTH":
                this.bluetooth = {
                    state: payload.state || "idle",
                    message: payload.message || "",
                    current: payload.current || null,
                    devices: Array.isArray(payload.devices) ? payload.devices : [],
                    default_sink: payload.default_sink || "",
                };
                this.requestUpdate();
                break;

            case "XIAOZHI_MUSIC_AUTH": {
                const ch = payload.channels || {};
                const prev = this.auth || {};
                let changed = false;
                for (const src of ["kw", "kg"]) {
                    const c = ch[src] || {};
                    const p = prev[src] || {};
                    if (!!c.has !== !!p.has || (c.qr || "") !== (p.qr || "")) changed = true;
                    this.auth[src] = { has: !!c.has, qr: c.qr || "", url: c.url || "" };
                }
                if (changed) this.requestUpdate();
                break;
            }

            default:
                break;
        }
    },

    _ensureScreenBlank: function () {
        if (this._screenBlank && this._screenBlank.isConnected) return;
        const el = document.createElement("div");
        el.className = "xz-screen-blank";
        el.setAttribute("aria-hidden", "true");
        document.body.appendChild(el);
        this._screenBlank = el;
    },

    _applyScreenState: function (payload) {
        this._ensureScreenBlank();
        const on = !payload || payload.on !== false;
        // 关屏走原生的 wlopm/DPMS（真正熄灭 LCD 背光）。
        // 只有原生关屏失败时才用黑遮罩兜底挡住内容，避免"只把背景涂黑、背光还亮"。
        const fallbackBlank = !on && !!payload && payload.native_ok === false;
        if (this._screenBlank) {
            this._screenBlank.style.display = fallbackBlank ? "block" : "none";
        }
        document.body.classList.toggle("xz-screen-off", fallbackBlank);
        this.screenOn = on;
    },

    _onSubtitle: function (role, text) {
        if (!text) return;
        // 相同文本重复到达直接忽略，避免重复上屏
        if (this.current.text === text) return;
        // 官方协议语义：每条消息的 text 即整句，直接覆盖，不做累加
        if (role === "stt") {
            this.current = { role: "user", text: text };
        } else {
            this.current = { role: "xiaozhi", text: text };
        }
        this._scheduleClear();
    },

    // 字幕停止更新 6 秒后自动清空，不一直保留
    _scheduleClear: function () {
        if (this._clearTimer) clearTimeout(this._clearTimer);
        this._clearTimer = setTimeout(() => {
            this.current = { role: "", text: "" };
            this.requestUpdate();
        }, 6000);
    },

    // ---- 唤醒 / 开始对话反馈 ----
    // ---- 计时/闹钟事件 ----
    _onReminderUpdate: function (data) {
        const items = (data && Array.isArray(data.items)) ? data.items : [];
        this.reminders = items;
        this._reminderServerTs = (data && typeof data.server_ts === "number") ? data.server_ts : (Date.now() / 1000);
        this._reminderClientMs = Date.now();
        this._renderReminders();
        // 到点事件会在音频循环期间一直保留，持续刷新以保持面板定位
        if (items.length && !this._reminderTick) {
            this._reminderTick = setInterval(() => this._refreshReminderTimes(), 1000);
        } else if (!items.length && this._reminderTick) {
            clearInterval(this._reminderTick);
            this._reminderTick = null;
        }
    },

    _onReminderDue: function (data) {
        // 提醒音改由后端经 py-xiaozhi 已绑定声卡播放；
        // 浏览器 Audio 走 Chromium 默认 ALSA 设备，在本机会无声，故不再调用。
        // 高亮对应条目
        const id = data && data.id;
        if (this._reminderNode && id) {
            const el = this._reminderNode.querySelector('[data-id="' + id + '"]');
            if (el) el.classList.add("xz-reminder--due");
        }
        this.requestUpdate();
    },

    _fmtReminderLeft: function (sec) {
        sec = Math.max(0, Math.floor(sec || 0));
        const h = Math.floor(sec / 3600);
        const m = Math.floor((sec % 3600) / 60);
        const s = sec % 60;
        const pad = (n) => String(n).padStart(2, "0");
        return h > 0 ? pad(h) + ":" + pad(m) + ":" + pad(s) : pad(m) + ":" + pad(s);
    },

    // 剥离歌词行首残留的 [mm:ss] / [mm:ss/dd:dd] 时间戳前缀
    _cleanLyric: function (text) {
        return String(text || "")
            .replace(/^\s*\[[^\]]*\]\s*/, "")
            .replace(/\s+/g, " ")
            .trim();
    },

    // 三类事件的展示定义：倒计时显示递减数字，闹钟/提醒事项显示目标时刻
    _reminderTypeMeta: {
        timer:    { label: "倒计时", icon: "⏱", cls: "xz-rt-timer" },
        alarm:    { label: "闹钟",   icon: "🔔", cls: "xz-rt-alarm" },
        reminder: { label: "提醒",   icon: "📌", cls: "xz-rt-reminder" },
    },

    _renderReminders: function () {
        if (!this._reminderNode) return;
        const node = this._reminderNode;
        node.innerHTML = "";
        const meta = this._reminderTypeMeta;
        const order = { alarm: 0, timer: 1, reminder: 2 };
        const list = this.reminders.slice().sort(function (a, b) {
            const ad = a.state === "due" ? 0 : 1;
            const bd = b.state === "due" ? 0 : 1;
            if (ad !== bd) return ad - bd;
            const ao = order[a.type] === undefined ? 3 : order[a.type];
            const bo = order[b.type] === undefined ? 3 : order[b.type];
            if (ao !== bo) return ao - bo;
            return (a.due_ts || 0) - (b.due_ts || 0);
        });
        if (!list.length) {
            node.style.display = "none";
            if (this._wrapEl) this._wrapEl.classList.remove("xz-has-reminder");
            return;
        }
        node.style.display = "block";
        if (this._wrapEl) this._wrapEl.classList.add("xz-has-reminder");
        this._positionReminders();
        this._applyReminderVisibility();

        const counts = {};
        list.forEach(function (it) {
            const t = it.type || "timer";
            counts[t] = (counts[t] || 0) + 1;
        });
        const title = document.createElement("div");
        title.className = "xz-reminder-title";
        const stat = document.createElement("span");
        stat.className = "xz-reminder-stat";
        stat.textContent = ["alarm", "timer", "reminder"]
            .filter(function (t) { return counts[t]; })
            .map(function (t) { return meta[t].label + " " + counts[t]; })
            .join(" · ");
        title.textContent = "⏰ 提醒 ";
        title.appendChild(stat);
        node.appendChild(title);

        const serverTs = this._reminderServerTs || (Date.now() / 1000);
        const clientMs = this._reminderClientMs || Date.now();
        list.forEach((it) => {
            const m = meta[it.type] || meta.timer;
            const row = document.createElement("div");
            row.className = "xz-reminder-row " + m.cls + (it.state === "due" ? " xz-reminder--due" : "");
            row.setAttribute("data-id", it.id || "");
            const badge = document.createElement("span");
            badge.className = "xz-reminder-badge";
            badge.textContent = m.label;
            const label = document.createElement("span");
            label.className = "xz-reminder-label";
            label.textContent = m.icon + " " + (it.title || "提醒");
            const time = document.createElement("span");
            time.className = "xz-reminder-time";
            time.setAttribute("data-time-for", it.id || "");
            if (it.state === "due") {
                time.textContent = "时间到";
                time.classList.add("xz-reminder-time--due");
            } else if (it.type === "timer") {
                const left = (it.due_ts || 0) - serverTs - (Date.now() - clientMs) / 1000;
                time.textContent = this._fmtReminderLeft(left);
            } else {
                time.textContent = it.target_text || "—";
                time.classList.add("xz-reminder-time--clock");
            }
            row.appendChild(badge);
            row.appendChild(label);
            row.appendChild(time);
            node.appendChild(row);
        });
    },

    _refreshReminderTimes: function () {
        if (!this._reminderNode || !this.reminders.length) return;
        this._positionReminders();
        const baseServer = this._reminderServerTs || 0;
        const baseClient = this._reminderClientMs || Date.now();
        this.reminders.forEach((it) => {
            // 闹钟/提醒事项显示固定目标时刻，只有倒计时需要每秒刷新
            if (it.state === "due" || it.type !== "timer") return;
            const el = this._reminderNode.querySelector('[data-time-for="' + (it.id || "") + '"]');
            if (!el) return;
            const left = (it.due_ts || 0) - baseServer - (Date.now() - baseClient) / 1000;
            el.textContent = this._fmtReminderLeft(left);
        });
    },

    _onActive: function () {
        this._playChime();
    },

    _ensureAudio: function () {
        try {
            if (!this._audioCtx) {
                const AC = window.AudioContext || window.webkitAudioContext;
                if (AC) this._audioCtx = new AC();
            }
            if (this._audioCtx && this._audioCtx.state === "suspended") {
                this._audioCtx.resume();
            }
        } catch (e) {
            this._audioCtx = null;
        }
    },

    _playReminderAudio: function (type) {
        try {
            if (this._alarmAudio) {
                try { this._alarmAudio.pause(); } catch (e) {}
            }
            const file = (type === "alarm") ? "alarm.m4a" : "timer.mp3";
            const audio = new Audio("/modules/MMM-XiaoZhi/sounds/" + file);
            audio.loop = false;
            audio.volume = 1.0;
            this._alarmAudio = audio;
            const pr = audio.play();
            if (pr && typeof pr.catch === "function") {
                pr.catch((e) => { /* autoplay 被拦截时静默 */ });
            }
        } catch (e) { /* ignore */ }
    },

    // 把提醒面板定位到日历（节日信息）模块下方，不覆盖其它内容
    _positionReminders: function () {
        const node = this._reminderNode;
        if (!node || node.style.display === "none") return;
        try {
            const cal = document.querySelector(".MMM-Calendar");
            let top, left, width;
            if (cal) {
                const r = cal.getBoundingClientRect();
                top = r.bottom + 14;
                left = r.left;
                width = Math.max(r.width, 300);
            } else {
                const sb = document.querySelector(".xz-statusbar");
                const r = sb ? sb.getBoundingClientRect() : { bottom: 90, left: 26 };
                top = r.bottom + 14;
                left = r.left;
                width = 300;
            }
            node.style.position = "fixed";
            node.style.top = Math.max(8, top) + "px";
            node.style.left = Math.max(8, left) + "px";
            node.style.width = width + "px";
            node.style.maxWidth = "none";
        } catch (e) { /* ignore */ }
        this._positionLeftColumn();
    },

    // 左列纵向串联：日历 -> 闹钟提醒 -> 待办清单 -> 轮播卡，依次向下排布并限定宽度
    _positionLeftColumn: function () {
        try {
            const cal = document.querySelector(".MMM-Calendar");
            let anchor;
            if (cal) {
                const r = cal.getBoundingClientRect();
                anchor = { left: r.left, width: r.width, bottom: r.bottom };
            } else {
                const sb = document.querySelector(".xz-statusbar");
                const r = sb ? sb.getBoundingClientRect() : { bottom: 90, left: 26, width: 296 };
                anchor = { left: r.left, width: r.width, bottom: r.bottom };
            }
            const left = Math.max(8, anchor.left);
            const width = Math.max(anchor.width, 296);
            let cursor = anchor.bottom;

            const rem = this._reminderNode;
            if (rem && rem.style.display !== "none") {
                cursor = rem.getBoundingClientRect().bottom;
            }

            const todo = this._todoNode;
            if (todo) {
                if (todo.style.display !== "none") {
                    todo.style.position = "fixed";
                    todo.style.left = left + "px";
                    todo.style.width = width + "px";
                    todo.style.top = Math.max(8, cursor + 12) + "px";
                    cursor = todo.getBoundingClientRect().bottom;
                }
            }

            const box = this._carouselBox;
            if (box) {
                box.style.position = "fixed";
                box.style.left = left + "px";
                box.style.width = width + "px";
                box.style.top = Math.max(8, cursor + 12) + "px";
                box.style.height = "210px";
            }
        } catch (e) { /* ignore */ }
    },

    _playChime: function () {
        this._ensureAudio();
        if (!this._audioCtx) return;
        const ctx = this._audioCtx;
        const now = ctx.currentTime;
        const notes = [880, 1318.5];
        notes.forEach((freq, i) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = "sine";
            osc.frequency.value = freq;
            const t = now + i * 0.09;
            gain.gain.setValueAtTime(0.0001, t);
            gain.gain.exponentialRampToValueAtTime(0.16, t + 0.02);
            gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.18);
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(t);
            osc.stop(t + 0.2);
        });
    },

    // ---- 天气图标美化：默认单色字体图标 -> 墨迹风内联 SVG ----
    _setupWeatherBeautifier: function () {
        this._beautifyWeather();
        if (typeof MutationObserver === "undefined") return;
        this._wxObserver = new MutationObserver(() => {
            if (this._wxTimer) return;
            this._wxTimer = setTimeout(() => {
                this._wxTimer = null;
                this._beautifyWeather();
            }, 300);
        });
        this._wxObserver.observe(document.body, { childList: true, subtree: true });
    },

    _beautifyWeather: function () {
        document.querySelectorAll(".wi").forEach((el) => {
            if (el.dataset.xzWx) return;
            const svg = this._weatherSvg(el.className);
            if (svg) {
                el.textContent = "";
                el.innerHTML = svg;
                el.classList.add("xz-wx-icon");
                el.dataset.xzWx = "1";
            }
        });
    },

    // 根据 weather-icons 后缀（wi-day-sunny / wi-night-clear ...）匹配墨迹风 SVG
    _weatherSvg: function (cls) {
        const c = (cls || "").toLowerCase();
        const night = c.includes("night");
        if (/sunrise/.test(c)) return this._wxSunRise(false);
        if (/sunset/.test(c)) return this._wxSunRise(true);
        if (/wind|gale|strong-wind/.test(c)) return this._wxWind();
        if (/thunderstorm|storm|bolt/.test(c)) return this._wxThunder(night);
        if (/sleet|hail|snow|flake|cold/.test(c)) {
            return this._wxSnow(night, /storm|thunder/.test(c));
        }
        if (/rain-mix|mix/.test(c)) return this._wxRainMix(night);
        if (/sprinkle|shower|rain|drizzle/.test(c)) {
            return this._wxRain(night, /shower|heavy|violent/.test(c));
        }
        if (/fog|haze|mist|rime/.test(c)) return this._wxFog(night);
        if (/cloud|overcast|cloudy/.test(c)) {
            return this._wxCloud(night, /overcast|partly/.test(c));
        }
        if (/sunny|clear/.test(c)) return night ? this._wxMoon() : this._wxSun();
        return "";
    },

    _wxSun: function () {
        const rays = [];
        for (let i = 0; i < 8; i++) {
            const a = (i * Math.PI) / 4;
            const x1 = 32 + 18 * Math.cos(a), y1 = 30 + 18 * Math.sin(a);
            const x2 = 32 + 23 * Math.cos(a), y2 = 30 + 23 * Math.sin(a);
            rays.push(
                `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="#FFB020" stroke-width="3.5" stroke-linecap="round"/>`
            );
        }
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">${rays.join("")}<circle cx="32" cy="30" r="12" fill="#FFC53D"/><circle cx="28" cy="27" r="3.5" fill="#FFE08A" opacity="0.75"/></svg>`;
    },

    _wxMoon: function () {
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg"><circle cx="30" cy="32" r="15" fill="#FFD66B"/><circle cx="38.5" cy="27.5" r="13" fill="#000000"/><circle cx="23" cy="23" r="1.6" fill="#FFF3C4"/><circle cx="20" cy="35" r="1.3" fill="#FFF3C4"/></svg>`;
    },

    _wxCloud: function (night, overcast) {
        const back = night ? "#B9CBE6" : "#D7E4F1";
        const front = "#FFFFFF";
        const top = overcast
            ? ""
            : night
                ? `<circle cx="41" cy="22" r="8" fill="#FFD66B"/>`
                : `<circle cx="41" cy="22" r="8" fill="#FFC53D"/>`;
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">${top}
            <ellipse cx="21" cy="42" rx="10" ry="8.5" fill="${back}"/><ellipse cx="39" cy="40" rx="11" ry="9.5" fill="${back}"/><circle cx="29" cy="35" r="11" fill="${back}"/><rect x="15" y="39" width="34" height="9" rx="4.5" fill="${back}"/>
            <ellipse cx="23" cy="44" rx="9" ry="7.5" fill="${front}"/><ellipse cx="38" cy="42" rx="10" ry="8.5" fill="${front}"/><circle cx="29" cy="37" r="10" fill="${front}"/><rect x="16" y="41" width="31" height="8" rx="4" fill="${front}"/></svg>`;
    },

    _wxFog: function (night) {
        const back = night ? "#B9CBE6" : "#D7E4F1";
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <ellipse cx="23" cy="30" rx="10" ry="8" fill="${back}"/><ellipse cx="39" cy="28" rx="11" ry="9" fill="${back}"/><circle cx="30" cy="24" r="10" fill="${back}"/><rect x="17" y="27" width="31" height="8" rx="4" fill="${back}"/>
            <line x1="14" y1="42" x2="50" y2="42" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/><line x1="20" y1="49" x2="46" y2="49" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/></svg>`;
    },

    _wxRain: function (night, heavy) {
        const back = night ? "#B9CBE6" : "#D7E4F1";
        const drops = heavy ? [[24, 47], [32, 50], [40, 47]] : [[26, 47], [38, 47]];
        const dropsSvg = drops.map(([x, y]) => `<ellipse cx="${x}" cy="${y}" rx="2.2" ry="3.6" fill="#5FB8FF"/>`).join("");
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <ellipse cx="22" cy="30" rx="10" ry="8.5" fill="${back}"/><ellipse cx="39" cy="28" rx="11" ry="9.5" fill="${back}"/><circle cx="30" cy="24" r="11" fill="${back}"/><rect x="16" y="27" width="33" height="8" rx="4" fill="${back}"/>${dropsSvg}</svg>`;
    },

    _wxThunder: function (night) {
        const back = night ? "#AEC2DF" : "#C9D8EC";
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <ellipse cx="22" cy="28" rx="10" ry="8.5" fill="${back}"/><ellipse cx="39" cy="26" rx="11" ry="9.5" fill="${back}"/><circle cx="30" cy="22" r="11" fill="${back}"/><rect x="16" y="25" width="33" height="8" rx="4" fill="${back}"/>
            <path d="M34 32 L25 44 H31 L28 55 L39 42 H32 L37 32 Z" fill="#FFE36B" stroke="#F6B91E" stroke-width="1" stroke-linejoin="round"/></svg>`;
    },

    _wxSnow: function (night, storm) {
        const back = night ? "#B9CBE6" : "#D7E4F1";
        const flakes = storm ? [[25, 46], [33, 49], [41, 46]] : [[28, 47], [38, 47]];
        const flake = (x, y) => `<g stroke="#FFFFFF" stroke-width="2" stroke-linecap="round"><line x1="${x - 3}" y1="${y}" x2="${x + 3}" y2="${y}"/><line x1="${x - 2.2}" y1="${y - 2.2}" x2="${x + 2.2}" y2="${y + 2.2}"/><line x1="${x - 2.2}" y1="${y + 2.2}" x2="${x + 2.2}" y2="${y - 2.2}"/></g>`;
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <ellipse cx="22" cy="30" rx="10" ry="8.5" fill="${back}"/><ellipse cx="39" cy="28" rx="11" ry="9.5" fill="${back}"/><circle cx="30" cy="24" r="11" fill="${back}"/><rect x="16" y="27" width="33" height="8" rx="4" fill="${back}"/>${flakes.map(([x, y]) => flake(x, y)).join("")}</svg>`;
    },

    _wxRainMix: function (night) {
        const back = night ? "#B9CBE6" : "#D7E4F1";
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <ellipse cx="22" cy="30" rx="10" ry="8.5" fill="${back}"/><ellipse cx="39" cy="28" rx="11" ry="9.5" fill="${back}"/><circle cx="30" cy="24" r="11" fill="${back}"/><rect x="16" y="27" width="33" height="8" rx="4" fill="${back}"/>
            <ellipse cx="26" cy="46" rx="2.2" ry="3.6" fill="#5FB8FF"/>
            <g stroke="#FFFFFF" stroke-width="2" stroke-linecap="round"><line x1="36" y1="44" x2="42" y2="48"/><line x1="36" y1="48" x2="42" y2="44"/></g></svg>`;
    },

    _wxWind: function () {
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <path d="M12 24 H40 a5 5 0 1 0 -5 -5" fill="none" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/>
            <path d="M10 34 H46 a5 5 0 1 1 -5 5" fill="none" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/>
            <path d="M14 44 H36 a4.5 4.5 0 1 1 -4.5 4.5" fill="none" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/></svg>`;
    },

    _wxSunRise: function (sunset) {
        const sky = sunset ? "#FF9D5C" : "#FFC53D";
        return `<svg viewBox="0 0 64 64" class="xz-wx-svg">
            <path d="M20 40 a12 12 0 0 1 24 0 Z" fill="${sky}"/>
            <line x1="12" y1="44" x2="52" y2="44" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/>
            <line x1="16" y1="51" x2="48" y2="51" stroke="#9FB6D2" stroke-width="3.5" stroke-linecap="round"/></svg>`;
    },

    // ---- 控件动作 ----
    _send: function (notification, payload) {
        this.sendSocketNotification(notification, payload || {});
    },

    // 翻页动作：把后端回调翻译成 MM 全局通知，广播给 MMM-pages。
    _mirrorAction: function (action, page) {
        if (action === "next") {
            this.sendNotification("PAGE_INCREMENT");
        } else if (action === "prev") {
            this.sendNotification("PAGE_DECREMENT");
        } else if (action === "home") {
            this.sendNotification("HOME_PAGE");
        } else if (action === "goto" && page !== null && !isNaN(page)) {
            this.sendNotification("PAGE_CHANGED", Number(page));
        } else {
            Log.warn("[MMM-XiaoZhi] unknown mirror action: " + action);
        }
    },

    // 监听分页模块广播的当前页码：提醒/闹钟面板只在第 1 页（索引 0）显示。
    notificationReceived: function (notification, payload) {
        if (notification === "NEW_PAGE") {
            this._currentPage = typeof payload === "number" ? payload : 0;
            this._applyReminderVisibility();
        }
    },

    // 按当前分页显隐提醒面板：非首页隐藏；首页交回渲染逻辑按有无内容显示。
    _applyReminderVisibility: function () {
        if (!this._reminderNode) return;
        if (this._currentPage !== 0) {
            this._reminderNode.style.display = "none";
            this._positionLeftColumn();
            return;
        }
        if (this.reminders && this.reminders.length) {
            this._reminderNode.style.display = "block";
            this._positionReminders();
        }
    },

    getDom: function () {
        this._stopSpectrumLoop();
        const wrap = document.createElement("div");
        wrap.className = "xz-wrap";
        this._wrapEl = wrap;

        wrap.appendChild(this._buildStatusBar());

        const reminder = document.createElement("div");
        reminder.className = "xz-reminders";
        this._reminderNode = reminder;
        wrap.appendChild(reminder);
        this._renderReminders();

        const todos = document.createElement("div");
        todos.className = "xz-todos";
        this._todoNode = todos;
        wrap.appendChild(todos);
        this._buildTodos();

        this._carouselBox = this._buildCarousel();
        wrap.appendChild(this._carouselBox);

        const bottom = document.createElement("div");
        bottom.className = "xz-bottom";
        if (this.config.showMusicPanel) {
            bottom.appendChild(this._buildMusicPanel());
        }
        bottom.appendChild(this._buildCenter());
        wrap.appendChild(bottom);

        wrap.appendChild(this._buildAuthOverlay());
        return wrap;
    },

    // ---------- 中部轮播卡组 ----------
    _buildCarousel: function () {
        const box = document.createElement("div");
        box.className = "xz-carousel";
        const cards = this._collectCards();
        this._carouselCards = cards;
        if (!cards.length) {
            box.style.display = "none";
            return box;
        }
        // 重建后沿用当前轮播索引，避免整树刷新时跳回第一张并重播过渡动画
        let idx = this._cardIndex || 0;
        if (idx >= cards.length) idx = 0;
        cards.forEach((card, i) => {
            card.classList.add("xz-carousel-card");
            card.classList.toggle("xz-card-active", i === idx);
            box.appendChild(card);
        });
        this._cardIndex = idx;
        this._startCarousel();
        return box;
    },

    // 收集所有要进轮播的卡片；纪念日已并入左侧节日列表，待办走常驻清单
    _collectCards: function () {
        const cards = [];
        if (this.weatherExtra) cards.push(this._buildWeatherCard());
        if (this.news.length) cards.push(this._buildNewsCard());
        if (this._btActive()) cards.push(this._buildBluetoothCard());
        cards.push(this._buildQuoteCard());
        return cards;
    },

    // 蓝牙卡片仅在有活动流程 / 已连设备 / 候选列表时上屏，空闲不占位
    _btActive: function () {
        const b = this.bluetooth || {};
        if (b.state && b.state !== "idle" && b.state !== "unavailable") return true;
        if ((b.devices || []).length) return true;
        if (b.current) return true;
        return false;
    },

    // 未完成待办：常驻左列清单，不参与轮播
    _openTodos: function () {
        return (this.board.todos || []).filter((t) => !t.done);
    },

    _buildTodos: function () {
        const node = this._todoNode;
        if (!node) return;
        node.innerHTML = "";
        const open = this._openTodos().slice(0, 3);
        if (!open.length) {
            node.style.display = "none";
            this._positionLeftColumn();
            return;
        }
        node.style.display = "block";
        open.forEach((t) => {
            const row = document.createElement("div");
            row.className = "xz-todo-row";
            const box = document.createElement("span");
            box.className = "xz-todo-box";
            box.textContent = "☐";
            const txt = document.createElement("span");
            txt.className = "xz-todo-text";
            txt.textContent = t.text || "";
            row.appendChild(box);
            row.appendChild(txt);
            node.appendChild(row);
        });
        this._positionLeftColumn();
    },

    _buildNewsCard: function () {
        const card = document.createElement("div");
        card.className = "xz-news";
        const list = document.createElement("div");
        list.className = "xz-news-list";
        // 后端按 科技3 + 国际3 + 政策3 分组返回；每类取首条上屏，避免竖屏列表过高压到提醒区
        const picked = [this.news[0], this.news[3], this.news[6]].filter(Boolean);
        picked.forEach((n) => {
            const row = document.createElement("div");
            row.className = "xz-news-row";

            const dot = document.createElement("span");
            dot.className = "xz-news-dot xz-dot-" + (n.category || "");

            const title = document.createElement("span");
            title.className = "xz-news-title";
            title.textContent = n.title || "";

            row.appendChild(dot);
            row.appendChild(title);
            list.appendChild(row);
        });
        card.appendChild(list);
        return card;
    },

    _buildBluetoothCard: function () {
        const b = this.bluetooth || {};
        const card = document.createElement("div");
        card.className = "xz-bt";

        const head = document.createElement("div");
        head.className = "xz-bt-head";
        const title = document.createElement("span");
        title.className = "xz-bt-title";
        title.textContent = "蓝牙音箱";
        const badge = document.createElement("span");
        const stateMap = {
            connected: "已连接",
            connecting: "连接中",
            choosing: "待选择",
            scanning: "扫描中",
            failed: "失败",
            idle: "空闲",
        };
        badge.className = "xz-bt-badge xz-bt-" + (b.state || "idle");
        badge.textContent = stateMap[b.state] || b.state || "空闲";
        head.appendChild(title);
        head.appendChild(badge);
        card.appendChild(head);

        if (b.message) {
            const msg = document.createElement("div");
            msg.className = "xz-bt-msg";
            msg.textContent = b.message;
            card.appendChild(msg);
        }

        const devices = b.devices || [];
        if (devices.length) {
            const list = document.createElement("div");
            list.className = "xz-bt-list";
            devices.forEach((d) => {
                const row = document.createElement("div");
                row.className = "xz-bt-row" + (d.connected ? " xz-bt-row-on" : "");
                const idx = document.createElement("span");
                idx.className = "xz-bt-idx";
                idx.textContent = "#" + (d.index || "?");
                const name = document.createElement("span");
                name.className = "xz-bt-name";
                name.textContent = d.name || "(未命名设备)";
                row.appendChild(idx);
                row.appendChild(name);
                if (d.connected) {
                    const tag = document.createElement("span");
                    tag.className = "xz-bt-tag";
                    tag.textContent = "已连";
                    row.appendChild(tag);
                } else if (d.paired) {
                    const tag = document.createElement("span");
                    tag.className = "xz-bt-tag xz-bt-tag-paired";
                    tag.textContent = "已配对";
                    row.appendChild(tag);
                }
                list.appendChild(row);
            });
            card.appendChild(list);
        } else if (b.current && b.current.name) {
            const cur = document.createElement("div");
            cur.className = "xz-bt-current";
            cur.textContent = "当前：" + b.current.name;
            card.appendChild(cur);
        }
        return card;
    },

    _buildWeatherCard: function () {
        const w = this.weatherExtra || {};
        const moon = w.moon || {};
        const uv = w.uv || {};
        const adv = w.advice || {};

        const card = document.createElement("div");
        card.className = "xz-weather-extra";

        const top = document.createElement("div");
        top.className = "xz-wx-top";
        [
            "日出 " + (w.sunrise || "--:--"),
            "日落 " + (w.sunset || "--:--"),
            (moon.emoji || "") + " " + (moon.name || ""),
            "UV " + (uv.index != null ? uv.index : "--") + " " + (uv.level || ""),
        ].forEach((text) => {
            const item = document.createElement("span");
            item.className = "xz-wx-item";
            item.textContent = text;
            top.appendChild(item);
        });
        card.appendChild(top);

        const bottom = document.createElement("div");
        bottom.className = "xz-wx-advice";
        [["穿衣", adv.dress], ["洗车", adv.wash], ["运动", adv.sport]].forEach(([label, value]) => {
            const item = document.createElement("span");
            item.className = "xz-wx-item";
            item.textContent = label + " " + (value || "--");
            bottom.appendChild(item);
        });
        card.appendChild(bottom);
        return card;
    },

    _buildQuoteCard: function () {
        const q = XZ_QUOTES[this._quoteIndex % XZ_QUOTES.length];
        const card = document.createElement("div");
        card.className = "xz-quote";

        const text = document.createElement("div");
        text.className = "xz-quote-text";
        text.textContent = q.text;
        card.appendChild(text);

        if (q.source) {
            const source = document.createElement("div");
            source.className = "xz-quote-source";
            source.textContent = "—— " + q.source;
            card.appendChild(source);
        }
        return card;
    },

    _startCarousel: function () {
        if (this._carouselTimer) clearInterval(this._carouselTimer);
        this._carouselTimer = setInterval(() => this._advanceCard(), 8000);
    },

    _advanceCard: function () {
        const cards = this._carouselCards || [];
        if (cards.length < 2) {
            // 只有一张卡：定时轮换语录本身
            this._quoteIndex = (this._quoteIndex + 1) % XZ_QUOTES.length;
            this.requestUpdate();
            return;
        }
        this._cardIndex = (this._cardIndex + 1) % cards.length;
        cards.forEach((card, i) => {
            card.classList.toggle("xz-card-active", i === this._cardIndex);
        });
    },

    _buildStatusBar: function () {
        const bar = document.createElement("div");
        bar.className = "xz-statusbar";

        const dot = document.createElement("div");
        dot.className = "xz-dot xz-" + this.state;
        bar.appendChild(dot);

        const label = document.createElement("span");
        label.className = "xz-status-label";
        label.textContent = this._statusText();
        bar.appendChild(label);

        if (this.connection === "disconnected") {
            const conn = document.createElement("span");
            conn.className = "xz-conn xz-conn-off";
            conn.textContent = this.connectionError ? "连接异常" : "未连接";
            bar.appendChild(conn);
        } else if (this.connection === "connected") {
            const conn = document.createElement("span");
            conn.className = "xz-conn xz-conn-on";
            conn.textContent = "已连接";
            bar.appendChild(conn);
        }

        return bar;
    },

    _statusText: function () {
        switch (this.state) {
            case "listening": return "聆听中";
            case "speaking": return "回复中";
            default: return "待机";
        }
    },

    _buildCenter: function () {
        const center = document.createElement("div");
        center.className = "xz-center";

        const aura = document.createElement("div");
        aura.className = "xz-aura" + (this.state === "listening" ? " xz-aura-on" : "");
        center.appendChild(aura);

        const dialog = document.createElement("div");
        dialog.className = "xz-dialog";
        this._dialogNode = dialog;

        if (this.lyrics) {
            const lyric = document.createElement("div");
            lyric.className = "xz-lyric";
            lyric.textContent = this.lyrics;
            dialog.appendChild(lyric);
            this._lyricNode = lyric;
        } else if (!this.current.text) {
            const hint = document.createElement("div");
            hint.className = "xz-hint";
            hint.textContent = `说「${this.config.wakeWord}」开始对话`;
            dialog.appendChild(hint);
        } else {
            const line = document.createElement("div");
            line.className = "xz-sub xz-sub-" + this.current.role;
            line.textContent = this.current.text;
            dialog.appendChild(line);
        }

        center.appendChild(dialog);
        return center;
    },

    _buildMusicPanel: function () {
        const panel = document.createElement("div");
        panel.className = "xz-music";

        const hasMusic = this.music.song || this.lyrics;
        if (!hasMusic) {
            panel.style.display = "none";
            return panel;
        }

        const playing = this.music.state === "playing";
        panel.classList.toggle("xz-music--playing", playing);

        // 唱片封面：有在线封面图直接渲染圆形封面；无封面回退旋转圆盘
        const cover = document.createElement("div");
        cover.className = "xz-music-cover";
        const coverUrl = this.music.cover || "";
        const artistLabel = this.music.artist ||
            (this.music.song || "").split(" - ").pop() || "音乐";
        if (coverUrl) {
            const img = document.createElement("img");
            img.className = "xz-music-cover-img";
            img.alt = "";
            img.loading = "lazy";
            img.onerror = () => {
                // 封面图加载失败（个别老歌缺图/CDN 抽风）→ 回退圆盘
                img.remove();
                cover.classList.add("xz-music-cover--fallback");
                cover.innerHTML =
                    '<div class="xz-music-cover-disc"></div>' +
                    `<div class="xz-music-cover-label">${artistLabel}</div>`;
                this._specDisc = cover.querySelector(".xz-music-cover-disc");
            };
            img.src = coverUrl;
            cover.appendChild(img);
        } else {
            cover.classList.add("xz-music-cover--fallback");
            cover.innerHTML =
                '<div class="xz-music-cover-disc"></div>' +
                `<div class="xz-music-cover-label">${artistLabel}</div>`;
        }
        panel.appendChild(cover);
        this._specDisc = cover.querySelector(".xz-music-cover-disc");

        const body = document.createElement("div");
        body.className = "xz-music-body";

        const song = document.createElement("div");
        song.className = "xz-music-song";
        const track = document.createElement("span");
        track.className = "xz-music-song-track";
        // 单行显示「标题 - 歌手」；主行字号不变，不再单列次行
        const fullName = this.music.song || "正在播放";
        const baseTitle = fullName.split(" - ")[0] || fullName;
        const artist = this.music.artist || "";
        track.textContent =
            artist && !fullName.includes(artist) ? `${baseTitle} - ${artist}` : fullName;
        song.appendChild(track);
        body.appendChild(song);
        this._songBox = song;
        this._songTrack = track;

        const songText = fullName;
        if (this._songText !== songText) {
            this._songText = songText;
            this._songW = 0;
            this._songOffset = null;
        }

        // 歌词已移到底部对话字幕位（大字彩色），音乐面板内不再重复显示

        // 频谱律动条：单块 canvas 绘制，铺满整行，右边缘与时间对齐
        const spec = document.createElement("canvas");
        spec.className = "xz-music-spec";
        this._specCanvas = spec;
        this._specCtx = spec.getContext("2d");
        const barCount = 24;
        this._specBars = [];
        this._specValues = new Array(barCount).fill(0.12);
        this._specPhase = [];
        for (let i = 0; i < barCount; i++) {
            this._specPhase.push(Math.random() * Math.PI * 2);
        }
        body.appendChild(spec);
        this._startSpectrumLoop();

        // 进度条 + 时间（元素引用保留，进度心跳只局部刷新，不重建面板）
        const progress = document.createElement("div");
        progress.className = "xz-music-progress";
        const bar = document.createElement("div");
        bar.className = "xz-music-bar";
        const barInner = document.createElement("div");
        barInner.className = "xz-music-bar-inner";
        bar.appendChild(barInner);
        const time = document.createElement("span");
        time.className = "xz-music-time";
        progress.appendChild(bar);
        progress.appendChild(time);
        body.appendChild(progress);
        this._specBarInner = barInner;
        this._specTime = time;
        this._updateMusicProgress();

        panel.appendChild(body);
        return panel;
    },

    // ---- 音乐账号扫码登录弹层（凭证未回填时在屏上显示二维码） ----
    _buildAuthOverlay: function () {
        const box = document.createElement("div");
        box.className = "xz-auth-overlay";
        const names = { kw: "酷我音乐", kg: "酷狗音乐" };
        const pending = ["kw", "kg"].filter((s) => !(this.auth[s] && this.auth[s].has));
        if (!pending.length) {
            box.style.display = "none";
            return box;
        }

        const card = document.createElement("div");
        card.className = "xz-auth-card";

        const title = document.createElement("div");
        title.className = "xz-auth-title";
        title.textContent = "音乐账号登录";
        card.appendChild(title);

        const hint = document.createElement("div");
        hint.className = "xz-auth-hint";
        hint.textContent = "手机扫码，在打开的页面粘贴登录凭证";
        card.appendChild(hint);

        const cols = document.createElement("div");
        cols.className = "xz-auth-cols";
        for (const src of ["kw", "kg"]) {
            const a = this.auth[src] || { has: false, qr: "", url: "" };
            const col = document.createElement("div");
            col.className = "xz-auth-col";

            const name = document.createElement("div");
            name.className = "xz-auth-name";
            name.textContent = names[src];
            col.appendChild(name);

            if (a.has) {
                const ok = document.createElement("div");
                ok.className = "xz-auth-ok";
                ok.textContent = "已登录";
                col.appendChild(ok);
            } else if (a.qr) {
                const img = document.createElement("img");
                img.className = "xz-auth-qr";
                img.src = a.qr;
                img.alt = names[src] + " 登录二维码";
                col.appendChild(img);
            } else {
                const wait = document.createElement("div");
                wait.className = "xz-auth-wait";
                wait.textContent = "二维码加载中…";
                col.appendChild(wait);
            }
            cols.appendChild(col);
        }
        card.appendChild(cols);
        box.appendChild(card);
        return box;
    },

    // ---- 频谱动画引擎 ----
    _stopSpectrumLoop: function () {
        if (this._specRaf) {
            if (this._specTimer) clearTimeout(this._specRaf);
            else cancelAnimationFrame(this._specRaf);
            this._specRaf = null;
            this._specTimer = false;
        }
        this._specBars = [];
        this._specCanvas = null;
        this._specCtx = null;
        this._specDisc = null;
        this._songTrack = null;
        this._songBox = null;
        this._specBarInner = null;
        this._specTime = null;
        this._lyricNode = null;
        this._dialogNode = null;
    },

    _startSpectrumLoop: function () {
        if (this._specRaf) return;
        // 播放 20fps、待机 4fps；统一 setTimeout 节流，避免 rAF 每帧唤醒渲染进程
        const loop = () => {
            const playing = this.music.state === "playing";
            const interval = playing ? 50 : 250;
            this._specTickFrame(playing ? 2 : 8);
            this._specTimer = true;
            this._specRaf = setTimeout(loop, interval);
        };
        this._specTimer = true;
        this._specRaf = setTimeout(loop, 50);
    },

    _specTickFrame: function (step) {
        step = step || 1;
        const playing = this.music.state === "playing";

        // 黑胶圆盘旋转（JS 驱动，角度跨 DOM 重建保留，避免 CSS 动画被重置）
        if (this._specDisc) {
            if (playing) this._discAngle = (this._discAngle + 2.0 * step) % 360;
            this._specDisc.style.transform = `rotate(${this._discAngle}deg)`;
        }

        // 长歌名横向从右向左滚动（JS 驱动，位移跨重建保留）
        if (this._songTrack && this._songBox) {
            if (this._songW === 0) {
                this._songW = this._songTrack.scrollWidth;
                this._songC = this._songBox.clientWidth;
            }
            if (this._songOffset === null) {
                this._songOffset = this._songW > this._songC ? this._songC : 0;
            }
            if (this._songW > this._songC) {
                this._songOffset -= 0.6 * step;
                if (this._songOffset < -this._songW) this._songOffset = this._songC;
                this._songTrack.style.transform = `translateX(${this._songOffset}px)`;
            }
        }

        const canvas = this._specCanvas;
        const ctx = this._specCtx;
        if (!canvas || !ctx) return;
        const w = canvas.clientWidth;
        const h = canvas.clientHeight;
        if (!w || !h) return;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const pxW = Math.round(w * dpr);
        const pxH = Math.round(h * dpr);
        if (canvas.width !== pxW || canvas.height !== pxH) {
            canvas.width = pxW;
            canvas.height = pxH;
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        }
        ctx.clearRect(0, 0, w, h);

        const t = (this._specTick += step);
        const spec = this._spectrum;
        const n = this._specValues.length;
        const gap = 2;
        const barW = Math.max(2, (w - gap * (n - 1)) / n);

        for (let i = 0; i < n; i++) {
            let target;
            if (playing && spec && spec.length) {
                target = Number(spec[Math.min(i, spec.length - 1)]) || 0;
                target = Math.max(0, Math.min(1, target));
            } else if (playing) {
                // 兜底律动：多组正弦叠加，高低错落，避免整齐划一
                const ph = this._specPhase[i] || 0;
                const v =
                    0.5 +
                    0.32 * Math.sin(t * 0.06 + ph) +
                    0.18 * Math.sin(t * 0.13 + ph * 1.7);
                target = Math.max(0.12, Math.min(0.95, v));
            } else {
                target = 0.1;
            }

            const cur = this._specValues[i] || 0.12;
            const ease = target > cur ? 0.85 : 0.45; // 30fps 下保持原 60fps 的响应速度
            this._specValues[i] = cur + (target - cur) * ease;

            const v = this._specValues[i];
            const barH = Math.max(2, (0.06 + Math.pow(v, 1.2) * 0.94) * h);
            ctx.fillStyle = `hsl(${Math.round((i / n) * 360)} 95% ${playing ? 70 : 48}%)`;
            ctx.fillRect(i * (barW + gap), h - barH, barW, barH);
        }
    },

    // 进度心跳：只局部更新进度条宽度与时间文字，不触发整面板重建
    _updateMusicProgress: function () {
        if (!this._specBarInner || !this._specTime) return;
        const pos = Math.max(0, Number(this.music.position) || 0);
        const dur = Math.max(0, Number(this.music.duration) || 0);
        const pct = dur > 0 ? Math.min(100, (pos / dur) * 100) : 0;
        this._specBarInner.style.width = pct + "%";
        this._specTime.textContent = `${this._fmtTime(pos)} / ${this._fmtTime(dur)}`;
    },

    _fmtTime: function (sec) {
        sec = Math.max(0, Math.floor(Number(sec) || 0));
        const m = Math.floor(sec / 60);
        const s = sec % 60;
        return `${m}:${String(s).padStart(2, "0")}`;
    },

    getStyles: function () {
        return ["MMM-XiaoZhi.css"];
    },
});
