/* admin.js — 管理台（仅本机）：存储目录、用户清理、日志尾部
 * 独立页面，不进 main.js 的初始化链；所有文本走 textContent，不拼 innerHTML */

const $ = id => document.getElementById(id);

/* ---------- 基础工具 ---------- */

async function api(url, { method = 'GET', body } = {}) {
    const options = { method, cache: 'no-store' };
    if (body !== undefined) {
        options.headers = { 'Content-Type': 'application/json' };
        options.body = JSON.stringify(body);
    }
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `请求失败（${res.status}）`);
    return data;
}

function toast(message, kind = 'warn') {
    const host = $('toast-host');
    const el = document.createElement('div');
    el.className = `toast ${kind}`;
    el.textContent = message;
    host.appendChild(el);
    requestAnimationFrame(() => el.classList.add('in'));
    setTimeout(() => {
        el.classList.remove('in');
        setTimeout(() => el.remove(), 320);
    }, 3200);
}

function humanSize(bytes) {
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let value = bytes;
    let i = 0;
    while (value >= 1024 && i < units.length - 1) {
        value /= 1024;
        i += 1;
    }
    return i === 0 ? `${value}${units[i]}` : `${value.toFixed(2)}${units[i]}`;
}

function openModal(el) {
    el.hidden = false;
    requestAnimationFrame(() => el.classList.add('in'));
}

function closeModal(el) {
    el.classList.remove('in');
    setTimeout(() => { el.hidden = true; }, 240);
}

/* ---------- 访问地址 ---------- */

let lanAddr = '';

async function loadAddrs() {
    try {
        const data = await api('/api/server-addr');
        $('local-addr').textContent = location.origin;
        if (data.ip) {
            const u = new URL(location.origin);
            u.hostname = data.ip;
            lanAddr = u.origin;
            $('lan-addr').textContent = lanAddr;
            $('copy-lan').disabled = false;
        } else {
            $('lan-addr').textContent = '未检测到局域网 IP';
        }
    } catch (e) {
        $('lan-addr').textContent = '获取失败';
    }
}

async function copyText(text) {
    try {
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(text);
            return true;
        }
    } catch (e) {
        // 非安全上下文或权限被拒，走 execCommand 兜底
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
        ok = document.execCommand('copy');
    } catch (e) {
        ok = false;
    }
    ta.remove();
    return ok;
}

async function copyAddr(text) {
    if (!text) return;
    const ok = await copyText(text);
    toast(ok ? `已复制：${text}` : '复制失败，请手动选择地址', ok ? 'success' : 'error');
}

/* ---------- 存储目录 ---------- */

let currentDir = '';
let nativePick = false;

async function loadConfig() {
    try {
        const cfg = await api('/api/admin/config');
        currentDir = cfg.files_dir;
        nativePick = Boolean(cfg.native_pick);
        $('current-dir').textContent = cfg.files_dir;
    } catch (e) {
        $('current-dir').textContent = '读取失败';
        toast(e.message, 'error');
    }
}

let browsePath = null;
let browseParent = null;

async function loadBrowse(path) {
    const query = path ? `?path=${encodeURIComponent(path)}` : '';
    try {
        const data = await api(`/api/admin/fs${query}`);
        browsePath = data.path;
        browseParent = data.parent;
        $('dir-path').textContent = data.path || '此电脑';
        $('dir-up').disabled = data.path === null;
        $('dir-choose').disabled = data.path === null;
        renderDirs(data.entries);
    } catch (e) {
        toast(e.message, 'error');
    }
}

function renderDirs(entries) {
    const list = $('dir-list');
    list.replaceChildren();
    if (!entries.length) {
        const empty = document.createElement('p');
        empty.className = 'admin-dir-empty';
        empty.textContent = '没有子文件夹';
        list.appendChild(empty);
        return;
    }
    for (const entry of entries) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'admin-dir';
        btn.appendChild(folderIcon());
        const label = document.createElement('span');
        label.textContent = entry.name;
        btn.appendChild(label);
        btn.addEventListener('click', () => loadBrowse(entry.path));
        list.appendChild(btn);
    }
}

function folderIcon() {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('width', '14');
    svg.setAttribute('height', '14');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.4');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', 'M1.8 4.2h4l1.3 1.6h7.1v6.4a1 1 0 0 1-1 1H2.8a1 1 0 0 1-1-1z');
    svg.appendChild(path);
    return svg;
}

/* ---------- 用户列表 ---------- */

async function loadUsers() {
    const tbody = $('users-body');
    try {
        const data = await api('/api/admin/users');
        renderUsers(data.users);
    } catch (e) {
        tbody.replaceChildren(emptyRow(e.message));
        toast(e.message, 'error');
    }
}

function emptyRow(text) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 5;
    td.className = 'admin-empty';
    td.textContent = text;
    tr.appendChild(td);
    return tr;
}

function renderUsers(users) {
    const tbody = $('users-body');
    tbody.replaceChildren();
    if (!users.length) {
        tbody.appendChild(emptyRow('还没有用户文件'));
        return;
    }
    for (const user of users) {
        const tr = document.createElement('tr');
        const name = document.createElement('td');
        name.className = 'name';
        name.textContent = user.name;
        tr.appendChild(name);

        const count = document.createElement('td');
        count.className = 'admin-cell-num';
        count.textContent = String(user.file_count);
        tr.appendChild(count);

        const size = document.createElement('td');
        size.className = 'admin-cell-num';
        size.textContent = humanSize(user.size);
        tr.appendChild(size);

        const pending = document.createElement('td');
        if (user.pending_uploads) {
            pending.className = 'admin-pending';
            pending.textContent = `${user.pending_uploads} 批`;
        } else {
            pending.textContent = '—';
        }
        tr.appendChild(pending);

        const actions = document.createElement('td');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'qbtn sm danger';
        btn.textContent = '删除';
        btn.addEventListener('click', () => confirmDeleteUser(user));
        actions.appendChild(btn);
        tr.appendChild(actions);
        tbody.appendChild(tr);
    }
}

async function confirmDeleteUser(user) {
    const ok = await ask({
        title: '删除用户全部文件',
        body: `用户「${user.name}」有 ${user.file_count} 个文件，共 ${humanSize(user.size)}。`
            + '删除后不可恢复；该用户的留言会保留。',
        expect: user.name,
        okText: '永久删除',
        danger: true,
    });
    if (!ok) return;
    try {
        const res = await api('/api/admin/users/delete', {
            method: 'POST',
            body: { username: user.name },
        });
        if (res.success) {
            toast(`已删除用户「${user.name}」`, 'success');
        } else {
            toast(res.error || '部分文件删除失败', 'error');
        }
    } catch (e) {
        toast(e.message, 'error');
    }
    loadUsers();
}

/* ---------- 日志 ---------- */

let logSig = '';
let logPaused = false;

async function pollLogs() {
    try {
        const data = await api('/api/admin/logs?tail=200');
        const sig = data.missing ? 'missing' : `${data.size}:${data.mtime}`;
        if (sig !== logSig) {
            logSig = sig;
            renderLogs(data.lines, data.missing);
        }
        setLogState('live');
    } catch (e) {
        setLogState('error');
    }
    setTimeout(pollLogs, 2000);
}

function setLogState(kind) {
    const badge = $('log-state');
    badge.classList.toggle('live', kind === 'live' && !logPaused);
    badge.classList.toggle('paused', kind === 'live' && logPaused);
    badge.textContent = kind === 'live' ? (logPaused ? '已暂停' : '跟随中') : '读取失败';
}

function renderLogs(lines, missing) {
    const view = $('log-view');
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 24;
    view.replaceChildren();
    if (missing || !lines.length) {
        const empty = document.createElement('p');
        empty.className = 'admin-log-empty';
        empty.textContent = missing ? '暂无日志文件' : '日志为空';
        view.appendChild(empty);
        return;
    }
    const frag = document.createDocumentFragment();
    for (const line of lines) {
        const row = document.createElement('div');
        row.className = 'admin-log-line';
        const level = /\]\s+(DEBUG|INFO|WARNING|ERROR)\b/.exec(line);
        if (level && level[1] !== 'INFO') {
            const span = document.createElement('span');
            span.className = `lv-${level[1].toLowerCase()}`;
            span.textContent = line;
            row.appendChild(span);
        } else {
            row.textContent = line;
        }
        frag.appendChild(row);
    }
    view.appendChild(frag);
    if (atBottom || !logPaused) view.scrollTop = view.scrollHeight;
}

/* ---------- 确认框（可要求输入指定文字） ---------- */

let askResolve = null;

function ask({ title, body, expect = '', okText = '确认', danger = false }) {
    $('ask-title').textContent = title;
    $('ask-body').textContent = body;
    const input = $('ask-input');
    const okBtn = $('ask-ok');
    okBtn.textContent = okText;
    okBtn.className = danger ? 'qbtn danger' : 'qbtn primary';
    const needsInput = Boolean(expect);
    input.hidden = !needsInput;
    input.value = '';
    okBtn.disabled = needsInput;
    input.oninput = () => {
        okBtn.disabled = needsInput && input.value.trim() !== expect;
    };
    openModal($('ask-modal'));
    if (needsInput) setTimeout(() => input.focus(), 60);
    return new Promise(resolve => { askResolve = resolve; });
}

function closeAsk(result) {
    closeModal($('ask-modal'));
    const resolve = askResolve;
    askResolve = null;
    if (resolve) resolve(result);
}

/* ---------- 重启 ---------- */

async function restartServer() {
    const ok = await ask({
        title: '重启服务',
        body: '正在进行的上传会被中断（支持续传）。页面会在服务恢复后自动刷新。',
        okText: '重启',
    });
    if (!ok) return;
    $('restart-overlay').hidden = false;
    $('restart-hint').textContent = '页面会在服务恢复后自动刷新';
    try {
        const res = await fetch('/api/admin/restart', { method: 'POST', cache: 'no-store' });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            $('restart-overlay').hidden = true;
            toast(data.error || `重启失败（${res.status}）`, 'error');
            return;
        }
    } catch (e) {
        // 旧进程可能在响应到达前就退出，这里不作为失败，继续轮询
    }
    let streak = 0;
    let ticks = 0;
    const startedAt = Date.now();
    const timer = setInterval(async () => {
        ticks += 1;
        if (Date.now() - startedAt < 2000) return;   // 先等旧进程退出
        try {
            const res = await fetch('/api/ping', { cache: 'no-store' });
            streak = res.ok ? streak + 1 : 0;
        } catch (e) {
            streak = 0;
        }
        if (streak >= 3) {
            clearInterval(timer);
            location.reload();
            return;
        }
        if (ticks > 40) {
            clearInterval(timer);
            $('restart-hint').textContent = '服务没有恢复，请查看控制台并手动重启';
        }
    }, 1000);
}

/* ---------- 事件装配 ---------- */

$('restart-btn').addEventListener('click', restartServer);
$('users-refresh').addEventListener('click', loadUsers);
$('copy-lan').addEventListener('click', () => copyAddr(lanAddr));
$('copy-local').addEventListener('click', () => copyAddr($('local-addr').textContent));

$('pick-dir').addEventListener('click', async () => {
    if (!nativePick) {
        openBrowser();
        return;
    }
    $('pick-dir').disabled = true;
    try {
        const res = await api('/api/admin/pick-dir', { method: 'POST', body: {} });
        if (!res.path) {
            toast('已取消选择', 'warn');
            return;
        }
        await applyDir(res.path);
    } catch (e) {
        toast(e.message, 'error');
        openBrowser();
    } finally {
        $('pick-dir').disabled = false;
    }
});

function openBrowser() {
    openModal($('dir-modal'));
    loadBrowse(currentDir || null);
}
$('dir-close').addEventListener('click', () => closeModal($('dir-modal')));
$('dir-cancel').addEventListener('click', () => closeModal($('dir-modal')));
$('dir-up').addEventListener('click', () => loadBrowse(browseParent || null));
$('dir-modal').addEventListener('click', e => {
    if (e.target === $('dir-modal')) closeModal($('dir-modal'));
});

$('dir-choose').addEventListener('click', () => {
    if (browsePath) applyDir(browsePath);
});

async function applyDir(path) {
    const oldDir = currentDir;
    $('dir-choose').disabled = true;
    try {
        const res = await api('/api/admin/config', {
            method: 'POST',
            body: { files_dir: path },
        });
        currentDir = res.files_dir;
        $('current-dir').textContent = res.files_dir;
        closeModal($('dir-modal'));
        const note = $('dir-note');
        if (res.need_restart) {
            note.hidden = false;
            note.textContent = `已保存新目录，重启后生效。原目录 ${oldDir} 里的文件不会自动搬过去。`;
            toast('已保存，重启后生效', 'warn');
            hintRestart();
        } else {
            note.hidden = true;
            toast('存储目录没有变化', 'success');
        }
    } catch (e) {
        toast(e.message, 'error');
    } finally {
        $('dir-choose').disabled = !browsePath;
    }
}

function hintRestart() {
    const btn = $('restart-btn');
    btn.classList.remove('attention');
    void btn.offsetWidth;   // 连点两次也要能重播动画
    btn.classList.add('attention');
}

$('restart-btn').addEventListener('animationend', () => {
    $('restart-btn').classList.remove('attention');
});

$('ask-ok').addEventListener('click', () => {
    if (!$('ask-ok').disabled) closeAsk(true);
});
$('ask-cancel').addEventListener('click', () => closeAsk(false));
$('ask-close').addEventListener('click', () => closeAsk(false));
$('ask-modal').addEventListener('click', e => {
    if (e.target === $('ask-modal')) closeAsk(false);
});
$('ask-input').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !$('ask-ok').disabled) closeAsk(true);
});

document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (!$('ask-modal').hidden) closeAsk(false);
    else if (!$('dir-modal').hidden) closeModal($('dir-modal'));
});

$('log-view').addEventListener('scroll', () => {
    const view = $('log-view');
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 24;
    if (logPaused === atBottom) {
        logPaused = !atBottom;
        setLogState('live');
    }
});

loadConfig();
loadAddrs();
loadUsers();
pollLogs();