/* download.js — ≤1GB 分片并行下载到内存后触发保存；>1GB 交给浏览器下载管理器
 * 分片方案整文件驻留内存，所以有 1GB 上限，勿改回整文件流式。
 * 批量下载逐个排队（≤1GB 等完成再下一个；>1GB 交给浏览器后间隔 1 秒）。 */

import { api, CHUNK_SIZE, PARALLEL_STREAMS, NATIVE_DL_LIMIT } from './api.js';
import { formatSize } from './format.js';
import { toast } from './ui.js';
import { bindRowProgress } from './progress.js';
import { acquire, release, cancelActive } from './transfer.js';
import { ensureZip, downloadZipNow } from './zip.js';

const sleep = ms => new Promise(r => setTimeout(r, ms));

let ctxRef = null;
let batchDepth = 0;   // 批量期间不逐文件刷新列表，否则勾选和正在跑的行会被冲掉

function basename(path) {
    return path.split('/').pop();
}

function saveBlob(blob, filename) {
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(objUrl);
}

function triggerNative(username, path, size, quiet) {
    if (!quiet) {
        toast(`文件较大（${formatSize(size)}），已交给浏览器下载管理器，进度与续传看浏览器下载栏`, 'info', 8000);
    }
    const a = document.createElement('a');
    a.href = api.downloadUrl(username, path);
    a.download = basename(path);
    document.body.appendChild(a);
    a.click();
    a.remove();
}

function findCell(path) {
    const listEl = document.getElementById('file-list');
    return Array.from(listEl.querySelectorAll('.fcell'))
        .find(c => c.dataset.path === path) || null;
}

/* 批量下载期间列表被别处刷新（如刚好有上传完成）时行会消失，进度条挂到离屏节点上继续跑 */
function headlessCell() {
    const el = document.createElement('div');
    el.innerHTML = '<div class="fprog"><div class="fp-inner"><div class="fp-line"><span class="fp-dot"></span><div class="fp-track"><div class="fp-fill"></div><span class="fp-glint"></span></div><div class="fp-pct"><span class="fp-pct-num"></span></div></div><div class="fp-meta"></div></div></div>';
    return el;
}

export function startDownload(cell, path) {
    const username = ctxRef.getUsername();
    if (!username) { toast('请先登录', 'error'); return; }

    api.fileInfo(username, path)
        .then(info => {
            if (!info.success) throw new Error(info.error || '文件不存在');
            if (info.size === 0) {
                // 空文件没有分片，服务端 Range 校验会判 0--1 越界；内容为空，直接本地生成
                saveBlob(new Blob([]), basename(path));
                return;
            }
            if (info.size > NATIVE_DL_LIMIT) {
                triggerNative(username, path, info.size, false);
                return;
            }
            downloadChunked(cell, username, path, info.size).catch(() => { /* 失败/取消已在进度条里提示 */ });
        })
        .catch(err => toast('下载失败：' + err.message, 'error'));
}

function downloadChunked(cell, username, path, fileSize) {
    const token = acquire('download', username);
    if (!token) {
        const err = new Error('已有传输进行中，请等它完成或点"取消"');
        err.busy = true;
        return Promise.reject(err);
    }

    const totalChunks = Math.max(1, Math.ceil(fileSize / CHUNK_SIZE));
    const chunkData = new Array(totalChunks).fill(null);
    if (!cell) cell = headlessCell();
    else cell.classList.add('transferring');
    const prog = bindRowProgress(cell, {
        totalSize: fileSize,
        totalChunks,
        dir: '下载',
        onCancel: cancelActive,
        onDone: () => { if (!batchDepth) ctxRef.refreshFiles(); },
        onFailed: () => { if (!batchDepth) ctxRef.refreshFiles(); },
    });
    token.timer = prog.timer;

    const downloadChunk = (chunkIndex) => new Promise((resolve, reject) => {
        const start = chunkIndex * CHUNK_SIZE;
        const end = Math.min(start + CHUNK_SIZE - 1, fileSize - 1);
        const xhr = new XMLHttpRequest();
        token.xhrs.push(xhr);
        xhr.responseType = 'arraybuffer';
        xhr.addEventListener('progress', e => {
            if (e.lengthComputable) prog.chunkProgress[chunkIndex] = e.loaded;
        });
        xhr.addEventListener('load', () => {
            if (xhr.status === 200 || xhr.status === 206) {
                prog.completeChunk(chunkIndex, end - start + 1);
                chunkData[chunkIndex] = new Uint8Array(xhr.response);
                resolve();
            } else reject(new Error('HTTP ' + xhr.status));
        });
        xhr.addEventListener('error', () => reject(new Error('网络错误')));
        xhr.addEventListener('abort', () => reject(new Error('已取消')));
        if (token.cancelled) { reject(new Error('已取消')); return; }
        xhr.open('GET', api.chunkDownloadUrl(username, path));
        xhr.setRequestHeader('Range', `bytes=${start}-${end}`);
        xhr.send();
    });

    return new Promise((resolve, reject) => {
        (async () => {
            const queue = Array.from({ length: totalChunks }, (_, i) => i);
            const inFlight = new Set();
            while (queue.length > 0 && !token.cancelled) {
                const idx = queue.shift();
                const p = downloadChunk(idx).catch(async err => {
                    if (token.cancelled) throw err;
                    await sleep(300);
                    if (token.cancelled) throw err;
                    return downloadChunk(idx);
                });
                inFlight.add(p);
                // finally 派生的新 promise 没人 await，分片失败时会刷一屏 Uncaught (in promise)
                p.finally(() => inFlight.delete(p)).catch(() => {});
                if (inFlight.size >= PARALLEL_STREAMS) await Promise.race(inFlight);
            }
            await Promise.all(inFlight);
        })()
            .then(() => {
                prog.settle('正在组装文件…');
                const totalLength = chunkData.reduce((s, a) => s + a.length, 0);
                const result = new Uint8Array(totalLength);
                let offset = 0;
                for (const arr of chunkData) { result.set(arr, offset); offset += arr.length; }
                release(token);
                saveBlob(new Blob([result], { type: 'application/octet-stream' }), basename(path));
                prog.finish();
                resolve();
            })
            .catch(err => {
                release(token);
                prog.fail(token.cancelled ? '下载已取消' : '下载失败：' + err.message, token.cancelled);
                if (token.cancelled) err.cancelled = true;
                reject(err);
            });
    });
}

/** 批量下载（串行）：文件 ≤1GB 页内分片、等这个完成再下一个；>1GB 交浏览器后等 1 秒。
 *  目录项先确保 zip（已有有效产物直接复用，目录变了自动重打包），再交给浏览器下载。 */
export async function batchDownload(items, hooks = {}) {
    const username = ctxRef.getUsername();
    if (!username) { toast('请先登录', 'error'); return; }
    let ok = 0;
    let failed = 0;
    let firstError = '';
    batchDepth++;
    try {
        for (let i = 0; i < items.length; i++) {
            const item = items[i];
            if (hooks.onProgress) hooks.onProgress(i + 1, items.length, item);
            try {
                if (item.type === 'dir') {
                    await ensureZip(item.path);
                    downloadZipNow(item.path);
                    await sleep(1000);   // 网页无法得知浏览器何时下完，只能按间隔排下一个
                } else {
                    const info = await api.fileInfo(username, item.path);
                    if (!info.success) throw new Error(info.error || '文件不存在');
                    if (info.size === 0) {
                        saveBlob(new Blob([]), basename(item.path));
                        await sleep(1000);
                    } else if (info.size > NATIVE_DL_LIMIT) {
                        triggerNative(username, item.path, info.size, true);
                        await sleep(1000);
                    } else {
                        await downloadChunked(findCell(item.path), username, item.path, info.size);
                    }
                }
                ok++;
            } catch (err) {
                if (err && err.cancelled) {
                    toast('批量下载已取消', 'warn');
                    return;
                }
                failed++;
                if (!firstError) firstError = `${basename(item.path)}: ${err.message}`;
            }
        }
    } finally {
        batchDepth--;
    }
    if (failed === 0) toast(`批量下载完成：${ok} 项`, 'success');
    else toast(`批量下载结束：成功 ${ok} 项，失败 ${failed} 项（首个原因：${firstError}）`, 'warn', 7000);
}

export function init(ctx) {
    ctxRef = ctx;
    ctx.onActiveChange(token => {
        if (token) return;
        document.querySelectorAll('.fcell.transferring').forEach(el => el.classList.remove('transferring'));
    });
}
