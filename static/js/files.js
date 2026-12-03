/* files.js — 文件树渲染、多选批量下载/删除、目录打包状态
 * 目录结构由 /api/files 的扁平相对路径在前端拼树；zip 状态由 zip.js 统一维护。 */

import { api, shareOrigin, clientToken } from './api.js';
import { verifyFile, VERIFY_MAX } from './verify.js';
import { formatSize, formatDate, escapeHtml, fileIcon } from './format.js';
import { toast, copyText, openModal, closeModal, closeOnBackdrop, confirmDialog, createGeneration } from './ui.js';
import * as zip from './zip.js';
import { batchDownload } from './download.js';

const listEl = document.getElementById('file-list');
const modal = document.getElementById('hash-modal');
const toolbar = document.getElementById('file-toolbar');
const pickCount = document.getElementById('pick-count');
const pickBusy = document.getElementById('pick-busy');
const batchBtn = document.getElementById('batch-dl');
const batchDel = document.getElementById('batch-del');
const batchAll = document.getElementById('batch-all');

function basename(path) {
    return path.split('/').pop();
}

/* ---------- 弹窗里的命令块 ---------- */

function cmdRows(rows) {
    return rows.map(([os, cmd]) => `
        <div class="verify-row">
            <div class="verify-os">${os}</div>
            <div class="verify-cmd"><code>${escapeHtml(cmd)}</code><button type="button" class="qbtn sm verify-copy">复制</button></div>
        </div>`).join('');
}

function verifyCommands(filename) {
    return cmdRows([
        ['Windows · CMD', `certutil -hashfile "${filename}" SHA256`],
        ['Windows · PowerShell', `Get-FileHash -Algorithm SHA256 "${filename}"`],
        ['Linux', `sha256sum "${filename}"`],
        ['macOS', `shasum -a 256 "${filename}"`],
    ]);
}

function downloadCommands(username, path, origin) {
    // 命令行下载也带上当前浏览器的会话 token，服务端日志才能和页面操作对上
    const params = new URLSearchParams({ username, path, token: clientToken() });
    const url = `${origin}/api/download?${params}`;
    const name = basename(path);
    return cmdRows([
        ['Windows · CMD', `curl -C - -o "${name}" "${url}"`],
        ['Windows · PowerShell', `curl.exe -C - -o "${name}" "${url}"`],
        ['Linux / macOS', `curl -C - -o "${name}" "${url}"`],
        ['aria2 · 4 线程', `aria2c -x4 -s4 -c -o "${name}" "${url}"`],
    ]);
}

/* 复制按钮：整份列表 + 弹窗共用一个委托 */
document.addEventListener('click', e => {
    const btn = e.target.closest && e.target.closest('.verify-copy');
    if (!btn) return;
    const ok = copyText(btn.parentElement.querySelector('code').textContent);
    btn.textContent = ok ? '已复制' : '复制失败';
    setTimeout(() => { btn.textContent = '复制'; }, 1500);
});

document.getElementById('verify-help-box').innerHTML = verifyCommands('文件名.zip');

/* ---------- 行渲染 ---------- */

const PROG_SKELETON = `
    <div class="fprog"><div class="fp-inner">
        <div class="fp-line">
            <span class="fp-dot"></span>
            <div class="fp-track"><div class="fp-fill" style="width:0%"><span class="fp-sheen"></span></div><span class="fp-glint" style="left:0%"></span></div>
            <div class="fp-pct"><span class="fp-pct-num">0.0</span><i>%</i></div>
        </div>
        <div class="fp-meta"></div>
    </div></div>`;

/** 行内校验码按钮的两态；渲染时与后台算完后回写共用 */
function setHashBtn(btn, sha256) {
    if (sha256) {
        btn.textContent = `SHA-256: ${sha256}`;
        btn.title = `SHA-256: ${sha256}\n点击查看完整校验码与命令行下载`;
        btn.classList.remove('fresh');
    } else {
        btn.textContent = '校验码未记录，点击计算';
        btn.title = '点击让服务端计算 SHA-256（大文件需数分钟）';
        btn.classList.add('fresh');
    }
}

/** 生成一行文件；路径只进 data-* 与 textContent，不拼进 HTML */
export function makeRow({ path, label, size, mtime, uploader, sha256, pickable = true }) {
    const cell = document.createElement('div');
    cell.className = 'fcell';
    cell.dataset.path = path;
    cell.dataset.pickable = pickable ? '1' : '0';
    const name = label || basename(path);
    cell.innerHTML = `
        <div class="frow">
            ${pickable ? '<input type="checkbox" class="fpick" aria-label="选择文件">' : ''}
            <span class="ftype">${fileIcon(name)}</span>
            <div class="fmeta">
                <div class="fname"><span class="fname-txt"></span></div>
                <div class="fsub"></div>
            </div>
            <div class="factions">
                <button type="button" class="qbtn sm danger fp-cancel" hidden>取消</button>
                <button type="button" class="qbtn sm flink" title="复制这个文件的分享链接" aria-label="复制文件链接"><svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M6.6 9.4l2.8-2.8"/><path d="M7.3 4.9l1-1a2.5 2.5 0 013.5 3.5l-1 1"/><path d="M8.7 11.1l-1 1a2.5 2.5 0 01-3.5-3.5l1-1"/></svg></button>
            </div>
        </div>` + PROG_SKELETON;

    const fname = cell.querySelector('.fname');
    fname.querySelector('.fname-txt').textContent = name;
    fname.title = path;
    appendWhoTags(fname, uploader ? [uploader] : []);

    const sub = cell.querySelector('.fsub');
    const pre = document.createElement('span');
    pre.className = 'fsub-pre';
    pre.textContent = `${formatSize(size)} · ${formatDate(mtime)}`;
    sub.appendChild(pre);
    const hashBtn = document.createElement('button');
    hashBtn.type = 'button';
    hashBtn.className = 'fhash';
    setHashBtn(hashBtn, sha256);
    sub.appendChild(hashBtn);
    return cell;
}

/** 上传人标签：文件一个、目录可能多个（最多显示两个，其余折成 +N） */
const WHO_TAGS_MAX = 2;

function appendWhoTags(fname, uploaders) {
    if (uploaders.length === 0) {
        const tag = document.createElement('span');
        tag.className = 'who-tag muted';
        tag.textContent = '—';
        tag.title = '没有上传人记录（手工放入或历史遗留）';
        fname.appendChild(tag);
        return;
    }
    const all = uploaders.join('、');
    for (const name of uploaders.slice(0, WHO_TAGS_MAX)) {
        const tag = document.createElement('span');
        tag.className = 'who-tag';
        tag.textContent = name;
        tag.title = `上传人：${all}`;
        fname.appendChild(tag);
    }
    const more = uploaders.length - WHO_TAGS_MAX;
    if (more > 0) {
        const tag = document.createElement('span');
        tag.className = 'who-tag';
        tag.textContent = `+${more}`;
        tag.title = `上传人：${all}`;
        fname.appendChild(tag);
    }
}

/** 目录行：可勾选（含全部子文件）、点整行展开/收起；名称下方是 zip 状态区 */
/* 目录展开状态：默认收起；记在内存里跨列表重绘保留，上传完成后的刷新不再把目录树全部展开 */
const expandedDirs = new Set();

function makeDirCell(node) {
    const cell = document.createElement('div');
    cell.className = 'dcell';
    cell.dataset.path = node.path;
    cell.dataset.files = String(node.count);
    if (!expandedDirs.has(node.path)) cell.classList.add('collapsed');
    cell.innerHTML = `
        <div class="frow drow">
            <input type="checkbox" class="fpick" aria-label="选择目录下所有文件">
            <span class="ftype dfold" aria-hidden="true"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M3.5 7h6l2 2.2h9V18a1.5 1.5 0 0 1-1.5 1.5H5A1.5 1.5 0 0 1 3.5 18z"/><path d="M3.5 9.2V6.6A1.6 1.6 0 0 1 5.1 5h3.6l2.2 2.2"/></svg></span>
            <div class="fmeta">
                <div class="fname"><span class="fname-txt"></span></div>
                <div class="dzip" hidden></div>
                <div class="fsub"><span class="fsub-pre"></span></div>
            </div>
        </div>`;
    const fname = cell.querySelector('.fname');
    fname.querySelector('.fname-txt').textContent = node.name + '/';
    fname.title = node.path + '/';
    appendWhoTags(fname, node.uploaders || []);
    cell.querySelector('.fsub-pre').textContent = `${node.count} 个文件 · ${formatSize(node.bytes)}`;
    return cell;
}

/* ---------- 树 ---------- */

function buildTree(files) {
    const root = { name: '', path: '', dirs: new Map(), files: [] };
    for (const file of files) {
        const parts = file.path.split('/');
        let node = root;
        for (let i = 0; i < parts.length - 1; i++) {
            const seg = parts[i];
            const path = node.path ? `${node.path}/${seg}` : seg;
            let child = node.dirs.get(seg);
            if (!child) {
                child = { name: seg, path, dirs: new Map(), files: [] };
                node.dirs.set(seg, child);
            }
            node = child;
        }
        node.files.push(file);
    }
    return root;
}

function aggregate(node) {
    let count = node.files.length;
    let bytes = node.files.reduce((s, f) => s + (f.size || 0), 0);
    const uploaders = new Set();
    for (const f of node.files) if (f.uploader) uploaders.add(f.uploader);
    for (const child of node.dirs.values()) {
        const sub = aggregate(child);
        count += sub.count;
        bytes += sub.bytes;
        for (const name of child.uploaders) uploaders.add(name);
    }
    node.count = count;
    node.bytes = bytes;
    node.uploaders = [...uploaders].sort((a, b) => a.localeCompare(b, 'zh-Hans-CN'));
    return { count, bytes };
}

function byName(a, b) {
    return a.name.localeCompare(b.name, 'zh-Hans-CN');
}

function renderInto(node, container) {
    for (const child of [...node.dirs.values()].sort(byName)) {
        const cell = makeDirCell(child);
        const kids = document.createElement('div');
        kids.className = 'dchildren';
        renderInto(child, kids);
        cell.appendChild(kids);
        container.appendChild(cell);
    }
    for (const f of [...node.files].sort(byName)) {
        container.appendChild(makeRow({ path: f.path, size: f.size, mtime: f.mtime, uploader: f.uploader, sha256: f.sha256 }));
    }
}

/* ---------- 勾选与批量操作 ---------- */

const selected = new Set();
let batchRunning = false;

function dirBox(dirCell) {
    return dirCell.querySelector(':scope > .frow > .fpick');
}

function pickableFileCells() {
    return Array.from(listEl.querySelectorAll('.fcell[data-pickable="1"]'));
}

/** 目录复选由子文件派生：全选打勾、部分选择半选 */
function refreshDirChecks() {
    for (const dir of listEl.querySelectorAll('.dcell')) {
        const box = dirBox(dir);
        if (!box) continue;
        let total = 0;
        let checked = 0;
        dir.querySelectorAll('.fcell[data-pickable="1"] .fpick').forEach(b => {
            total++;
            if (b.checked) checked++;
        });
        box.checked = total > 0 && checked === total;
        box.indeterminate = checked > 0 && checked < total;
    }
}

function syncToolbar() {
    const n = selected.size;
    pickCount.textContent = n ? `已选 ${n} 个文件` : '未选择文件';
    batchBtn.disabled = n === 0 || batchRunning;
    batchDel.disabled = n === 0 || batchRunning;
    batchAll.disabled = pickableFileCells().length === 0 || batchRunning;
}

listEl.addEventListener('change', e => {
    const box = e.target.closest && e.target.closest('.fpick');
    if (!box) return;
    const fileCell = box.closest('.fcell');
    if (fileCell) {
        const path = fileCell.dataset.path;
        if (!path) return;
        if (box.checked) selected.add(path);
        else selected.delete(path);
        refreshDirChecks();
        syncToolbar();
        return;
    }
    const dirCell = box.closest('.dcell');
    if (!dirCell) return;
    dirCell.querySelectorAll('.fcell[data-pickable="1"]').forEach(cell => {
        const fbox = cell.querySelector('.fpick');
        if (!fbox) return;
        fbox.checked = box.checked;
        if (box.checked) selected.add(cell.dataset.path);
        else selected.delete(cell.dataset.path);
    });
    refreshDirChecks();
    syncToolbar();
});

/** 勾选结果 → 批量目标：整选中目录取最外层一个（走打包），其余按文件逐个处理 */
function collectTargets() {
    const dirs = [];
    for (const dir of listEl.querySelectorAll('.dcell')) {
        const box = dirBox(dir);
        if (!box || !box.checked) continue;
        let covered = false;
        for (let anc = dir.parentElement; anc && anc !== listEl; anc = anc.parentElement) {
            if (anc.classList && anc.classList.contains('dcell')) {
                const ab = dirBox(anc);
                if (ab && ab.checked) { covered = true; break; }
            }
        }
        if (!covered) dirs.push(dir);
    }
    const prefixes = dirs.map(d => d.dataset.path + '/');
    const files = pickableFileCells()
        .filter(cell => cell.querySelector('.fpick').checked)
        .filter(cell => !prefixes.some(pre => cell.dataset.path.startsWith(pre)));
    return { dirs, files };
}

batchBtn.addEventListener('click', async () => {
    if (batchRunning || selected.size === 0) return;
    const { dirs, files } = collectTargets();
    const items = [
        ...dirs.map(d => ({ type: 'dir', path: d.dataset.path })),
        ...files.map(c => ({ type: 'file', path: c.dataset.path })),
    ];
    if (items.length === 0) return;
    batchRunning = true;
    pickBusy.hidden = false;
    syncToolbar();
    try {
        await batchDownload(items, {
            onProgress: (i, total, item) => {
                pickBusy.textContent = `批量下载 ${i}/${total}：${basename(item.path)}`;
            },
        });
    } finally {
        batchRunning = false;
        pickBusy.hidden = true;
        pickBusy.textContent = '';
        syncToolbar();
    }
});

/** 全部下载的目标：库根下的目录各打一个 zip，根级文件逐个下载 */
function allTargets() {
    const items = [];
    for (const el of listEl.children) {
        if (el.classList.contains('dcell')) items.push({ type: 'dir', path: el.dataset.path });
        else if (el.classList.contains('fcell') && el.dataset.pickable === '1') items.push({ type: 'file', path: el.dataset.path });
    }
    return items;
}

batchAll.addEventListener('click', async () => {
    if (batchRunning) return;
    const items = allTargets();
    if (items.length === 0) return;
    batchRunning = true;
    pickBusy.hidden = false;
    syncToolbar();
    try {
        await batchDownload(items, {
            onProgress: (i, total, item) => {
                pickBusy.textContent = `全部下载 ${i}/${total}：${basename(item.path)}`;
            },
        });
    } finally {
        batchRunning = false;
        pickBusy.hidden = true;
        pickBusy.textContent = '';
        syncToolbar();
    }
});

batchDel.addEventListener('click', () => {
    if (batchRunning || selected.size === 0) return;
    const { dirs, files } = collectTargets();
    const targets = [...dirs, ...files];
    if (targets.length === 0) return;
    const body = dirs.length
        ? `将删除选中的 ${selected.size} 个文件，其中 ${dirs.length} 个目录会连同内部全部文件一起删除。删除后不可恢复。`
        : `将删除选中的 ${selected.size} 个文件。删除后不可恢复。`;
    confirmDialog({
        title: '删除选中',
        body,
        okText: '删除',
        onOk: async () => {
            const username = ctxRef.getUsername();
            let ok = 0;
            let failed = 0;
            let firstError = '';
            batchRunning = true;
            pickBusy.hidden = false;
            syncToolbar();
            try {
                for (const cell of targets) {
                    const path = cell.dataset.path;
                    pickBusy.textContent = `删除 ${ok + failed + 1}/${targets.length}：${basename(path)}`;
                    try {
                        const data = await api.remove(username, path);
                        if (!data.success) throw new Error(data.error || '未知错误');
                        ok++;
                    } catch (err) {
                        failed++;
                        if (!firstError) firstError = `${path}: ${err.message}`;
                    }
                }
            } finally {
                batchRunning = false;
                pickBusy.hidden = true;
                pickBusy.textContent = '';
                syncToolbar();
            }
            if (failed === 0) toast(`已删除 ${ok} 项`, 'success');
            else toast(`删除结束：成功 ${ok} 项，失败 ${failed} 项（首个原因：${firstError}）`, 'warn', 7000);
            ctxRef.refreshFiles();
        },
    });
});

/** 后台算完的校验码回写到对应行（按 data-path 比对，不拼选择器） */
function updateRowHash(path, sha256) {
    if (!sha256) return;
    const cells = listEl.querySelectorAll('.fcell');
    for (const cell of cells) {
        if (cell.dataset.path !== path) continue;
        const btn = cell.querySelector('.fhash');
        if (btn) setHashBtn(btn, sha256);
        return;
    }
}

/* ---------- 后台校验码轮询 ----------
 * /api/files 只把无记录的文件交给后台 worker 就立刻返回（当次 sha256 是 null），
 * 算完没人再问，行就永远停在「校验码未记录」。这里对仍带 .fresh 的行每 3 秒问一次
 * /api/file/hash；某一行拿到值就回写并停止再问它，全部有值后整只定时器停掉。
 * 重新渲染 / 切用户会领新代际号，旧轮询自动作废，不会写回已拆掉的行。 */

const HASH_POLL_MS = 3000;
const hashPollGen = createGeneration();
let hashPollTimer = null;

function stopHashPoll() {
    hashPollGen.next();
    if (hashPollTimer) { clearTimeout(hashPollTimer); hashPollTimer = null; }
}

function startHashPoll() {
    stopHashPoll();
    const gen = hashPollGen.next();

    const tick = async () => {
        if (!hashPollGen.is(gen)) return;
        const cells = Array.from(listEl.querySelectorAll('.fcell:not(.transferring)'))
            .filter(c => c.querySelector('.fhash.fresh'));
        if (cells.length === 0) { hashPollTimer = null; return; }   // 全部算出值，不再轮询
        const username = ctxRef.getUsername();
        if (!username) { hashPollTimer = null; return; }
        await Promise.all(cells.map(cell => {
            const path = cell.dataset.path;
            return api.fileHash(username, path)
                .then(info => {
                    if (!hashPollGen.is(gen)) return;
                    if (info && info.success && !info.computing && info.sha256) {
                        updateRowHash(path, info.sha256);
                    }
                })
                .catch(() => { /* 单次失败下一轮再试 */ });
        }));
        if (!hashPollGen.is(gen)) return;
        hashPollTimer = setTimeout(tick, HASH_POLL_MS);
    };
    tick();
}

/* ---------- 列表 ---------- */

let ctxRef = null;

/* 文件直链：登录流程确认用户后调用，下一次列表渲染时定位并高亮（只消费一次） */
let pendingHit = '';

export function locateFile(path) {
    pendingHit = path || '';
}

const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function hitRow(path) {
    const cell = Array.from(listEl.querySelectorAll('.fcell'))
        .find(c => c.dataset.path === path);
    if (!cell) {
        toast(`没找到「${path}」，可能已被删除或改名`, 'error');
        return;
    }
    let parent = cell.parentElement;
    while (parent && parent !== listEl) {
        if (parent.classList && parent.classList.contains('dcell')) {
            parent.classList.remove('collapsed');
            expandedDirs.add(parent.dataset.path);
        }
        parent = parent.parentElement;
    }
    cell.scrollIntoView({ block: 'center', behavior: reduceMotion ? 'auto' : 'smooth' });
    cell.classList.add('is-hit');
    setTimeout(() => cell.classList.remove('is-hit'), 1400);
    setTimeout(() => toast(`已定位：${path}`, 'success'), reduceMotion ? 0 : 360);
}

function copyFileLink(path) {
    shareOrigin().then(origin => {
        const url = `${origin}/?f=${encodeURIComponent(path)}`;
        if (copyText(url)) toast('链接已复制', 'success');
        else toast('复制失败，请从地址栏手动复制', 'error');
    }).catch(err => toast('复制失败：' + err.message, 'error'));
}

export function loadFiles() {
    const username = ctxRef.getUsername();
    if (!username) {
        stopHashPoll();
        toolbar.hidden = true;
        return Promise.resolve();
    }
    return api.files(username)
        .then(data => {
            listEl.innerHTML = '';
            selected.clear();
            const files = data.files || [];
            if (files.length === 0) {
                listEl.innerHTML = '<div class="file-list-empty">池底空空 · 还没有文件</div>';
                toolbar.hidden = true;
                stopHashPoll();
                zip.paintAll();
                if (pendingHit) {
                    toast(`${username} 的文件列表是空的`, 'info');
                    pendingHit = '';
                }
                return;
            }
            const root = buildTree(files);
            aggregate(root);
            renderInto(root, listEl);
            toolbar.hidden = false;
            syncToolbar();
            zip.paintAll();       // 用缓存状态先画一遍
            zip.refreshNow();     // 再向服务端要一次最新的打包状态
            startHashPoll();      // 后台还没算完的行每 3 秒取一次，算完即停
            if (pendingHit) {
                const path = pendingHit;
                pendingHit = '';
                hitRow(path);
            }
        })
        .catch(err => toast('文件列表加载失败：' + err.message, 'error'));
}

listEl.addEventListener('click', e => {
    // 勾选框的点击交给 change 处理，不要连带切换目录展开
    if (e.target.closest('.fpick')) return;
    // 先判文件行：文件可能挂在目录的 .dchildren 里，closest('.dcell') 也会命中祖先目录
    const cell = e.target.closest('.fcell');
    if (cell) {
        const path = cell.dataset.path;
        if (!path) return;
        if (e.target.closest('.flink')) copyFileLink(path);
        else if (e.target.closest('.fhash')) openHashModal(path, e.target.closest('.fhash'));
        return;
    }
    // 目录行：点整行展开/收起
    const dirCell = e.target.closest('.dcell');
    if (!dirCell) return;
    dirCell.classList.toggle('collapsed');
    if (dirCell.classList.contains('collapsed')) expandedDirs.delete(dirCell.dataset.path);
    else expandedDirs.add(dirCell.dataset.path);
});

/* ---------- 弹窗 ---------- */

const hashReq = createGeneration();   // 每次打开弹窗领新号，旧轮询凭号作废

function openHashModal(path, trigger) {
    const valueInput = document.getElementById('hash-modal-value');
    const hint = document.getElementById('hash-modal-hint');
    const username = ctxRef.getUsername();
    const name = basename(path);

    shareOrigin().then(origin => {
        document.getElementById('hash-modal-file').textContent = path;
        document.getElementById('hash-modal-cmds').innerHTML = verifyCommands(name);
        document.getElementById('hash-modal-dl').innerHTML = downloadCommands(username, path, origin);
        valueInput.value = '';
        valueInput.placeholder = '计算中…';
        hint.textContent = '正在获取校验码…';
        verifyGen.next();
        showVerify('');
        openModal(modal, trigger);

        const reqId = hashReq.next();
        (function fetchHash() {
            api.fileHash(username, path)
                .then(info => {
                    if (!hashReq.is(reqId) || modal.hidden) return;
                    if (!info.success) throw new Error(info.error || '获取失败');
                    if (info.computing) {
                        hint.textContent = '服务端正在计算校验码（大文件需数分钟），每 3 秒自动重试…';
                        setTimeout(fetchHash, 3000);
                        return;
                    }
                    // 列表行停在"校验码未记录"是渲染时的快照，这里拿到值顺手回写
                    updateRowHash(path, info.sha256);
                    valueInput.value = info.sha256;
                    valueInput.placeholder = '';
                    valueInput.focus();
                    valueInput.select();
                    const copied = copyText(info.sha256);
                    hint.textContent = (copied ? '已复制到剪贴板。' : '输入框已全选，按 Ctrl+C 复制。')
                        + '接收端下载完后用下面的命令算一遍，和这串对比。';
                })
                .catch(err => {
                    if (!hashReq.is(reqId) || modal.hidden) return;
                    valueInput.placeholder = '获取失败';
                    hint.textContent = '获取校验码失败：' + err.message;
                });
        })();
    });
}

document.getElementById('hash-modal-close').addEventListener('click', closeModal);
closeOnBackdrop(modal);

/* ---------- 页面内一键校验（verify.js 的 SHA-256 Worker） ---------- */

const verifyDrop = document.getElementById('verify-drop');
const verifyInput = document.getElementById('verify-input');
const verifyResult = document.getElementById('verify-result');
const verifyGen = createGeneration();

function showVerify(msg, state) {
    verifyResult.hidden = !msg;
    verifyResult.textContent = msg || '';
    verifyResult.className = 'verify-result';
    if (state === 'ok') verifyResult.classList.add('ok');
    if (state === 'bad') verifyResult.classList.add('bad');
    if (state === 'run') verifyResult.classList.add('run');
}

async function runVerify(file) {
    const expected = document.getElementById('hash-modal-value').value;
    if (!expected) { showVerify('校验码尚未就绪，稍候再放入文件', 'run'); return; }
    if (file.size > VERIFY_MAX) {
        showVerify(`文件 ${formatSize(file.size)} 超过本页 2GB 上限，请用上面的命令行校验`, 'run');
        return;
    }
    const token = verifyGen.next();
    const started = performance.now();
    try {
        const digest = await verifyFile(file, p => {
            if (verifyGen.is(token))
                showVerify(`计算中 ${(p * 100).toFixed(0)}%（${formatSize(file.size * p)} / ${formatSize(file.size)}）`, 'run');
        });
        if (!verifyGen.is(token)) return;
        const secs = (performance.now() - started) / 1000;
        if (digest === expected)
            showVerify(`✅ 与服务器记录一致 · ${formatSize(file.size)} 用时 ${secs.toFixed(1)}s（约 ${formatSize(file.size / secs)}/s）`, 'ok');
        else
            showVerify(`❌ 不一致！本页算出 ${digest}，服务器记录 ${expected}。文件可能没下完或被改动`, 'bad');
    } catch (err) {
        if (verifyGen.is(token)) showVerify('校验失败：' + err.message, 'bad');
    }
}

verifyDrop.addEventListener('dragover', e => {
    e.preventDefault(); e.stopPropagation();
    verifyDrop.classList.add('dragover');
});
verifyDrop.addEventListener('dragleave', () => verifyDrop.classList.remove('dragover'));
verifyDrop.addEventListener('drop', e => {
    e.preventDefault(); e.stopPropagation();   // 冒泡到 document 会被当成"上传投放"
    verifyDrop.classList.remove('dragover');
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) runVerify(f);
});
verifyInput.addEventListener('change', () => {
    const f = verifyInput.files[0];
    verifyInput.value = '';
    if (f) runVerify(f);
});

export function init(ctx) {
    ctxRef = ctx;
    ctx.onFilesRefresh(loadFiles);
}
