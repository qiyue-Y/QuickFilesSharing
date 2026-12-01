/* hud.js — 顶栏：访问地址复制、磁盘剩余、用户头像弹层（切换） */

import { api, LOW_DISK_BYTES, shareOrigin } from './api.js';
import { formatSize, validUsername } from './format.js';
import { toast, copyText, openModal, closeModal, closeOnBackdrop } from './ui.js';
import qrcode from './vendor/qrcode.js';
import { deviceName } from './board.js';

const STORAGE_KEY = 'clipboard_last_user';
const REMEMBER_MS = 72 * 60 * 60 * 1000;   // 记住用户名 72 小时

/** 只在登录 / 切换用户时写入；自动进入不续期，满 72h 须重新登录 */
export function rememberUser(username) {
    const record = { u: username, exp: Date.now() + REMEMBER_MS };
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(record)); } catch (e) { /* 隐私模式写不进去 */ }
}

/** 读记住的用户：过期即删；旧版裸用户名迁成 72h 记录 */
export function rememberedUser() {
    let raw = null;
    try { raw = localStorage.getItem(STORAGE_KEY); } catch (e) { return null; }
    if (!raw) return null;

    let record = null;
    try { record = JSON.parse(raw); } catch (e) { /* 旧格式是裸用户名 */ }
    if (record && typeof record === 'object' && typeof record.u === 'string') {
        if (record.u && Number(record.exp) > Date.now() && validUsername(record.u)) return record.u;
        forgetRecord();
        return null;
    }

    const legacy = raw.trim();
    if (!validUsername(legacy)) { forgetRecord(); return null; }
    rememberUser(legacy);
    return legacy;
}

function forgetRecord() {
    try { localStorage.removeItem(STORAGE_KEY); } catch (e) { /* 忽略 */ }
}

export function init(ctx) {
    const hostBtn = document.getElementById('ip-copy');
    const hostText = document.getElementById('hud-host');
    const diskEl = document.getElementById('hud-disk');
    const diskSep = document.getElementById('hud-disk-sep');
    const wrap = document.getElementById('user-wrap');
    const chip = document.getElementById('user-chip');
    const avatar = document.getElementById('user-avatar');
    const pop = document.getElementById('user-pop');
    const popInput = document.getElementById('pop-input');

    shareOrigin().then(origin => { hostText.textContent = new URL(origin).host; });

    hostBtn.addEventListener('click', () => {
        shareOrigin().then(origin => {
            const ok = copyText(origin + '/');
            toast(ok ? '访问地址已复制: ' + origin : '复制失败，请手动复制地址栏', ok ? 'success' : 'error');
            hostBtn.classList.toggle('copied', ok);
            setTimeout(() => hostBtn.classList.remove('copied'), 1500);
        });
    });

    /* ---------- 访问二维码 ---------- */

    const qrModal = document.getElementById('qr-modal');

    /** 矩阵→SVG path 的拼装收口在这一个函数里；path 只有数字，url 走 setAttribute/textContent 不进 HTML 串 */
    function renderQr(url) {
        const qr = qrcode(0, 'M');
        qr.addData(url);
        qr.make();
        const n = qr.getModuleCount();
        let d = '';
        for (let r = 0; r < n; r++)
            for (let c = 0; c < n; c++)
                if (qr.isDark(r, c)) d += `M${c} ${r}h1v1z`;
        document.getElementById('qr-box').innerHTML =
            `<svg viewBox="0 0 ${n} ${n}" shape-rendering="crispEdges" role="img"><path d="${d}"/></svg>`;
        document.querySelector('#qr-box svg').setAttribute('aria-label', url);
        document.getElementById('qr-url').textContent = url;
    }

    document.getElementById('qr-btn').addEventListener('click', () => {
        shareOrigin().then(origin => {
            // 文件库全员共享，二维码只带访问地址；接收方用谁的名字进来都行
            renderQr(origin + '/');
            openModal(qrModal);
        });
    });
    document.getElementById('qr-modal-close').addEventListener('click', closeModal);
    closeOnBackdrop(qrModal);

    /* ---------- 磁盘剩余 ---------- */
    ctx.onDiskRefresh(loadDisk);

    function loadDisk() {
        api.disk()
            .then(d => {
                if (!d.success) throw new Error(d.error || '查询失败');
                const low = d.free < LOW_DISK_BYTES;
                diskEl.textContent = `磁盘剩余 ${formatSize(d.free)}`;
                diskEl.title = `服务器存储盘剩余 ${formatSize(d.free)} / 共 ${formatSize(d.total)}`;
                diskEl.classList.toggle('low', low);
                diskEl.hidden = false;
                diskSep.hidden = false;
            })
            .catch(() => {
                diskEl.hidden = true;
                diskSep.hidden = true;
            });
    }

    /* ---------- 用户弹层 ---------- */
    function setOpen(open) {
        wrap.classList.toggle('open', open);
        chip.setAttribute('aria-expanded', String(open));
        if (open) {
            popInput.value = '';
            popInput.placeholder = ctx.getUsername() || 'default';
            popInput.focus();
        }
    }

    chip.addEventListener('click', () => setOpen(!wrap.classList.contains('open')));
    document.getElementById('pop-cancel').addEventListener('click', () => setOpen(false));
    document.addEventListener('click', e => {
        if (wrap.classList.contains('open') && !wrap.contains(e.target)) setOpen(false);
    });

    function applySwitch() {
        const username = popInput.value.trim() || 'default';
        if (!validUsername(username)) {
            toast('用户名需为 1~20 个字母、数字、下划线、连字符或中文', 'error');
            popInput.focus();
            return;
        }
        rememberUser(username);
        setOpen(false);
        ctx.setUsername(username);
        api.session(username, 'switch', deviceName()).catch(() => { /* 日志失败不挡切换 */ });
    }

    document.getElementById('pop-ok').addEventListener('click', applySwitch);
    popInput.addEventListener('keydown', e => { if (e.key === 'Enter') applySwitch(); });

    /* 临时入口：清掉记住的用户并回到登录页，方便换身份或确认登录流程 */
    document.getElementById('pop-logout').addEventListener('click', () => {
        const username = ctx.getUsername();
        setOpen(false);
        if (username) api.session(username, 'logout', deviceName()).catch(() => { /* 日志失败不挡退出 */ });
        forgetRecord();
        ctx.logout();
    });

    ctx.onUserChange(username => {
        if (!username) {
            wrap.hidden = true;
            diskEl.hidden = true;
            diskSep.hidden = true;
            return;
        }
        wrap.hidden = false;
        avatar.textContent = username.length > 2 ? username.slice(0, 2) : username;
        avatar.title = username;
        loadDisk();
    });
}
