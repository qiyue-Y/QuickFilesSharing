/* login.js — 登录页（设计稿 QFS · 登录）
 * 覆盖整屏的 #login-gate 由本模块负责入场/转场：
 * 提交 → body[data-stage] 立刻翻成 app（主页面淡入、登录台整组淡出，同一帧开始）→ 480ms 收幕。
 * 背景只有 pond.css 的 .bg-layer 一层，登录态由 body[data-stage="login"] 压住主内容。 */

import { rememberUser, rememberedUser } from './hud.js';
import { locateFile } from './files.js';
import { api } from './api.js';
import { validUsername } from './format.js';
import { toast } from './ui.js';
import { deviceName } from './board.js';

const stage = document.getElementById('login-gate');
const input = document.getElementById('username-input');

const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
let busy = false;
let timers = [];

let ctxRef = null;

/* 文件直链的 ?f=：文件库全员共享，进入后无论用哪个用户名都直接定位 */
let linkUser = '';
let linkFile = '';

function consumeLink() {
    if (!linkFile) return;
    locateFile(linkFile);
    linkFile = '';
}

function later(fn, ms) { timers.push(setTimeout(fn, ms)); }
function clearTimers() { timers.forEach(clearTimeout); timers = []; }

function hideStage() {
    clearTimers();
    stage.hidden = true;
    document.body.dataset.stage = 'app';
    document.body.classList.remove('login-pending');
}

/* 退出登录后重新露出登录台；转场与首次进入共用 body[data-stage] 那组 opacity */
export function showLogin() {
    busy = false;
    clearTimers();
    stage.hidden = false;
    stage.classList.remove('rm-out');
    document.body.dataset.stage = 'login';
    document.body.classList.add('login-pending');
    input.value = '';
    setTimeout(() => { if (!stage.hidden) input.focus(); }, 60);
}

function enter(username, mode = 'enter') {
    busy = true;
    rememberUser(username);
    consumeLink();
    ctxRef.setUsername(username);
    api.session(username, mode, deviceName()).catch(() => { /* 日志失败不挡进入 */ });

    if (reduceMotion) {
        stage.classList.add('rm-out');
        later(hideStage, 180);
        return;
    }

    // 主页面淡入与登录台淡出同帧开始，中间不空等；480ms 时两条曲线都已走到 ~99%，收幕看不出来
    document.body.dataset.stage = 'app';
    later(hideStage, 480);
}

export function init(ctx) {
    ctxRef = ctx;
    ctx.onLogin(showLogin);

    document.getElementById('login-form').addEventListener('submit', e => {
        e.preventDefault();
        if (busy) return;
        const username = input.value.trim() || 'default';
        if (!validUsername(username)) {
            toast('用户名需为 1~20 个字母、数字、下划线、连字符或中文', 'error');
            input.focus();
            return;
        }
        enter(username);
    });

    const params = new URLSearchParams(location.search);
    linkUser = (params.get('u') || '').trim().slice(0, 20);
    linkFile = (params.get('f') || '').trim();

    const saved = rememberedUser();
    if (saved) {
        ctx.setUsername(saved);
        hideStage();
        consumeLink();
        api.session(saved, 'auto', deviceName()).catch(() => { /* 日志失败不挡进入 */ });
        return;
    }
    if (linkUser) input.value = linkUser;
    document.body.classList.add('login-pending');
    input.focus();
}
