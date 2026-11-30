/* zip.js — 目录打包：轮询 /api/zip/jobs、目录行状态区渲染、发起打包与下载。
 * 状态以服务端登记表为准：所有打开该用户页面的浏览器轮询同一份，进度与完成标记全站一致。
 * 空闲时 10 秒问一次（别的浏览器发起打包也能看到），有任务在跑时 2 秒一次。 */

import { api } from './api.js';
import { formatSize, formatDate, escapeHtml } from './format.js';
import { toast } from './ui.js';

const ACTIVE_POLL_MS = 2000;
const IDLE_POLL_MS = 10000;

const jobs = new Map();          // path -> job 摘要
let ctxRef = null;
let pollTimer = null;

export function stateFor(path) {
    return jobs.get(path) || null;
}

function hasActive() {
    for (const job of jobs.values()) {
        if (job.state === 'queued' || job.state === 'building') return true;
    }
    return false;
}

function setJobs(list) {
    jobs.clear();
    for (const job of list || []) {
        const prev = jobs.get(job.path);
        if (!prev || (job.created || 0) >= (prev.created || 0)) jobs.set(job.path, job);
    }
}

/* ---------- 渲染 ---------- */

function stripHtml(job) {
    const pct = Math.max(0, Math.min(100, Number(job.progress) || 0));
    if (job.state === 'queued') {
        return `<div class="zip-line"><span class="zip-chip queued">排队中</span><span class="zip-note">等待其他目录打包完成</span></div>`;
    }
    if (job.state === 'building') {
        return `
            <div class="zip-line">
                <div class="zip-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct.toFixed(0)}">
                    <div class="zip-fill" style="width:${pct}%"><span class="zip-sheen"></span></div>
                </div>
                <span class="zip-pct">${pct.toFixed(0)}%</span>
            </div>
            <div class="zip-note">打包中 · ${formatSize(job.bytes_done || 0)} / ${formatSize(job.bytes_total || 0)} · ${job.files_done || 0}/${job.files_total || 0} 个文件</div>`;
    }
    if (job.state === 'done') {
        return `
            <div class="zip-line">
                <span class="zip-chip done">ZIP 已完成</span>
                <span class="zip-note">${formatSize(job.zip_size || 0)} · ${formatDate(job.finished || 0)}</span>
                <button type="button" class="qbtn sm zip-dl">下载 zip</button>
            </div>`;
    }
    if (job.state === 'invalid') {
        return `<div class="zip-line"><span class="zip-chip stale">目录已更新</span><span class="zip-note">重新打包后才能下载</span></div>`;
    }
    return `<div class="zip-line"><span class="zip-chip failed">打包失败</span><span class="zip-note">${escapeHtml(job.error || '请重试')}</span></div>`;
}

/** 按缓存状态刷新某个目录行的 zip 区；文件列表渲染后逐个调用 */
export function renderStrip(cell) {
    const path = cell.dataset.path;
    const strip = cell.querySelector('.dzip');
    const pack = cell.querySelector('.dpack');
    if (!strip) return;
    const job = jobs.get(path);
    if (!job) {
        strip.hidden = true;
        strip.innerHTML = '';
        if (pack) {
            pack.hidden = false;
            pack.textContent = '打包';
            pack.title = '服务端打包这个目录，完成后可直接下载 zip';
        }
        return;
    }
    strip.hidden = false;
    strip.innerHTML = stripHtml(job);
    if (pack) {
        pack.hidden = job.state === 'queued' || job.state === 'building' || job.state === 'done';
        if (job.state === 'invalid') pack.textContent = '重新打包';
        else if (job.state === 'failed') pack.textContent = '重试';
    }
}

export function paintAll() {
    document.querySelectorAll('.dcell').forEach(renderStrip);
}

/* ---------- 轮询 ---------- */

async function fetchAndPaint() {
    const username = ctxRef && ctxRef.getUsername();
    if (!username) {
        jobs.clear();
        paintAll();
        return;
    }
    try {
        const data = await api.zipJobs(username);
        if (ctxRef.getUsername() !== username) return;   // 期间切了用户，丢弃旧响应
        setJobs(data.jobs);
        paintAll();
    } catch (e) {
        /* 网络抖动下一轮再试 */
    }
}

export function refreshNow() {
    return fetchAndPaint();
}

let polling = false;
let kickRequested = false;

async function tick() {
    pollTimer = null;
    if (!polling || !ctxRef.getUsername()) return;
    await fetchAndPaint();
    if (!polling || !ctxRef.getUsername()) return;
    const delay = kickRequested ? 0 : (hasActive() ? ACTIVE_POLL_MS : IDLE_POLL_MS);
    kickRequested = false;
    pollTimer = setTimeout(tick, delay);
}

/** force=true：立刻补一次（本页刚发起打包），不等空闲期的下一拍 */
function startPoll(force = false) {
    if (!polling) {
        polling = true;
        tick();
        return;
    }
    if (!force) return;
    if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
        tick();
    } else {
        kickRequested = true;   // 有一拍在请求中，等它回来立刻再补
    }
}

function stopPoll() {
    polling = false;
    kickRequested = false;
    if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
    }
}

/* ---------- 操作 ---------- */

export async function startBuild(path, button) {
    const username = ctxRef && ctxRef.getUsername();
    if (!username) { toast('请先登录', 'error'); return; }
    if (button) button.disabled = true;
    try {
        const data = await api.zipBuild(username, path);
        if (!data.success) throw new Error(data.error || '打包请求失败');
        if (data.job) {
            jobs.set(path, data.job);
            paintAll();
        }
        startPoll(true);
        if (data.job && data.job.state === 'done') toast('这个目录的 zip 已就绪，可直接下载', 'info');
    } catch (err) {
        toast('打包失败：' + err.message, 'error', 6000);
    } finally {
        if (button) button.disabled = false;
    }
}

export function downloadZip(path) {
    const username = ctxRef && ctxRef.getUsername();
    if (!username) { toast('请先登录', 'error'); return; }
    toast('zip 已交给浏览器下载，可在下载栏里另存为到指定文件夹', 'info', 6000);
    const a = document.createElement('a');
    a.href = api.zipDownloadUrl(username, path);
    a.download = path.split('/').pop() + '.zip';
    document.body.appendChild(a);
    a.click();
    a.remove();
}

export function init(ctx) {
    ctxRef = ctx;
    ctx.onUserChange(() => {
        stopPoll();
        jobs.clear();
        paintAll();
        if (ctx.getUsername()) startPoll();
    });
}
