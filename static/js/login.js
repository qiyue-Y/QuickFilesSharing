/* login.js — 登录页（设计稿 QFS · 登录）
 * 覆盖整屏的 #login-gate 由本模块负责入场/转场/复位：
 * 提交 → body[data-stage] 立刻翻成 app（主页面淡入、登录台整组淡出，同一帧开始）→ 480ms 收幕。
 * 背景只有 pond.css 的 .bg-layer 一层，登录态由 body[data-stage="login"] 压住主内容，
 * 两个方向（进入 / 退出登录）走同一组 opacity 过渡，中间不插揭示层、也不空等。 */

import { toast, confirmDialog } from './ui.js';
import { rememberUser, forgetUser, rememberedUser } from './hud.js';
import { locateFile } from './files.js';

const stage = document.getElementById('login-gate');
const input = document.getElementById('username-input');
const rememberBox = document.getElementById('remember-user-login');
const clearBtn = document.getElementById('clear-remember-btn');

const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
let busy = false;
let timers = [];

let ctxRef = null;

/* 文件直链的 ?f= 与 ?u=：只在进入的用户与链接用户一致时定位（u 缺省则跟着当前用户走） */
let linkUser = '';
let linkFile = '';

function consumeLink(username) {
    if (!linkFile) return;
    if (linkUser && linkUser !== username) return;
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

/* 退出登录后回到登录台：清掉上一轮转场留下的类与输入状态 */
function resetStage() {
    clearTimers();
    busy = false;
    stage.hidden = false;
    document.body.dataset.stage = 'login';
    stage.classList.remove('rm-out');
    input.value = '';
    syncClearBtn();
    document.body.classList.add('login-pending');
    input.focus();
}

function syncClearBtn() {
    clearBtn.hidden = !rememberedUser();
}

function enter(username) {
    busy = true;
    if (rememberBox.checked) rememberUser(username);
    else forgetUser();
    syncClearBtn();
    consumeLink(username);
    ctxRef.setUsername(username);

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

    document.getElementById('login-form').addEventListener('submit', e => {
        e.preventDefault();
        if (busy) return;
        enter(input.value.trim() || 'default');
    });

    clearBtn.addEventListener('click', () => {
        forgetUser();
        rememberBox.checked = false;
        syncClearBtn();
        toast('已清除记住的用户', 'success');
    });

    ctx.onUserChange(username => { if (!username) resetStage(); });

    const params = new URLSearchParams(location.search);
    linkUser = (params.get('u') || '').trim().slice(0, 32);
    linkFile = (params.get('f') || '').trim();

    const saved = rememberedUser();
    if (saved) {
        rememberBox.checked = true;
        ctx.setUsername(saved);
        hideStage();
        // 链接指向另一个用户：问一次再切，避免"点开链接什么也没发生"，也不静默换身份
        if (linkFile && linkUser && linkUser !== saved) {
            confirmDialog({
                title: '打开文件链接',
                body: `此链接属于「${linkUser}」，当前记住的用户是「${saved}」。要切换过去并定位文件吗？`,
                okText: '切换',
                onOk: () => { input.value = linkUser; enter(linkUser); },
            }).then(ok => {
                if (!ok) toast(`链接属于「${linkUser}」，当前是「${saved}」`, 'info');
            });
        }
        return;
    }
    if (linkUser) input.value = linkUser;
    syncClearBtn();
    document.body.classList.add('login-pending');
    input.focus();
}
