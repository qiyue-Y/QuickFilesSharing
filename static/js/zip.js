/* zip.js — 目录打包：轮询 /api/zip/jobs、目录行状态区渲染、按需打包后下载。
 * 状态以服务端登记表为准：所有打开该用户页面的浏览器轮询同一份，进度与完成标记全站一致。
 * 空闲时 10 秒问一次（别的浏览器发起打包也能看到），有任务在跑时 2 秒一次。 */

import { api } from './api.js';
import { formatSize, formatDate, escapeHtml } from './format.js';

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
                <span class="zip-note">${formatSize(job.zip_size || 0)} · ${formatDate(job.finished || 0)} · 下载时直接复用</span>
            </div>`;
    }
    if (job.state === 'invalid') {
        return `<div class="zip-line"><span class="zip-chip stale">目录已更新</span><span class="zip-note">下载时会自动重新打包</span></div>`;
    }
    return `<div class="zip-line"><span class="zip-chip failed">打包失败</span><span class="zip-note">${escapeHtml(job.error || '请重试')}</span></div>`;
}

/** 按缓存状态刷新某个目录行的 zip 区；文件列表渲染后逐个调用 */
export function renderStrip(cell) {
    const path = cell.dataset.path;
    const strip = cell.querySelector('.dzip');
    if (!strip) return;
    const job = jobs.get(path);
    if (!job) {
        strip.hidden = true;
        strip.innerHTML = '';
        return;
    }
    strip.hidden = false;
    strip.innerHTML = stripHtml(job);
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

const sleep = ms => new Promise(r => setTimeout(r, ms));

/** 下载前先备好 zip：服务端已有同目录且指纹一致的产物会直接复用，目录变了就重新打包。
 *  返回 done 状态的 job；失败/失效抛错。 */
export async function ensureZip(path) {
    const username = ctxRef && ctxRef.getUsername();
    if (!username) throw new Error('请先登录');
    const data = await api.zipBuild(username, path);
    if (!data.success) throw new Error(data.error || '打包请求失败');
    let job = data.job || null;
    if (job) {
        jobs.set(path, job);
        paintAll();
    }
    startPoll(true);
    while (!job || job.state !== 'done') {
        if (job && (job.state === 'failed' || job.state === 'invalid')) {
            throw new Error(job.error || '打包失败');
        }
        await sleep(1500);
        const list = await api.zipJobs(username);
        if (ctxRef.getUsername() !== username) throw new Error('已切换用户，操作已停止');
        setJobs(list.jobs || []);
        paintAll();
        const latest = (list.jobs || [])
            .filter(j => j.path === path)
            .sort((a, b) => (b.created || 0) - (a.created || 0))[0];
        if (latest) job = latest;
    }
    return job;
}

/** 触发浏览器下载已完成的目录 zip（目录名由服务端路径决定） */
export function downloadZipNow(path) {
    const username = ctxRef && ctxRef.getUsername();
    if (!username) throw new Error('请先登录');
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
