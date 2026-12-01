/* upload.js — 分片 4 路并行上传（裸 body + X-File-Id/X-Chunk-Index/X-File-Size，
 * 服务端按片偏移写同一个临时文件）批量队列 + 整文件夹上传 + 服务器磁盘预检 + 行内进度。
 * 目录结构保留：每个文件带相对路径（webkitRelativePath），file_id 也把路径算进去。 */

import { api, CHUNK_SIZE, PARALLEL_STREAMS, MAX_UPLOAD_SIZE } from './api.js';
import { formatSize } from './format.js';
import { toast, confirmDialog } from './ui.js';
import { makeRow } from './files.js';
import { bindRowProgress } from './progress.js';
import { acquire, release, cancelActive } from './transfer.js';

const fileInput = document.getElementById('file-input');
const dirInput = document.getElementById('dir-input');
const listEl = document.getElementById('file-list');

let ctxRef = null;

const sleep = ms => new Promise(r => setTimeout(r, ms));

/** file_id 由 用户名|相对路径|大小|lastModified 派生（FNV-1a 64bit，16 位 hex）：
 *  同一用户重复上传同一文件得到同一 id → 断点续传可复用已收分片；
 *  用户名与路径入参保证不同用户/不同目录下同名同大小的文件不会串片。纯十六进制满足后端 _FILE_ID_RE */
function deriveFileId(username, path, file) {
    const s = `${username}|${path}|${file.size}|${file.lastModified}`;
    let h = 0xcbf29ce484222325n;
    const PRIME = 0x100000001b3n;
    const MASK = (1n << 64n) - 1n;
    for (let i = 0; i < s.length; i++) h = ((h ^ BigInt(s.charCodeAt(i))) * PRIME) & MASK;
    return h.toString(16).padStart(16, '0');
}

/* ---------- 入口 ---------- */

function itemsFromInput(input) {
    return Array.from(input.files || []).map(file => ({
        file,
        path: file.webkitRelativePath || file.name,
    }));
}

function onPick() {
    const items = itemsFromInput(fileInput);
    fileInput.value = '';
    if (items.length) uploadFiles(items);
}

function onPickDir() {
    const items = itemsFromInput(dirInput);
    dirInput.value = '';
    if (items.length) uploadFiles(items);
}

/** 拖入的文件/文件夹 → {file, path}。Chromium 系用 entries 递归拿目录结构；
 *  其它情况退回 dataTransfer.files（只有文件，没有目录） */
async function collectDropped(dt) {
    const roots = [];
    if (dt.items) {
        for (const item of Array.from(dt.items)) {
            if (item.kind !== 'file' || !item.webkitGetAsEntry) continue;
            const entry = item.webkitGetAsEntry();
            if (entry) roots.push(entry);
        }
    }
    if (roots.length === 0) {
        return Array.from(dt.files || []).map(file => ({ file, path: file.name }));
    }
    const out = [];

    const readAll = reader => new Promise((resolve, reject) => {
        const acc = [];
        const step = () => reader.readEntries(batch => {
            if (!batch.length) { resolve(acc); return; }
            acc.push(...batch);
            step();
        }, reject);
        step();
    });

    const entryFile = entry => new Promise((resolve, reject) => entry.file(resolve, reject));

    const walk = async (entry, prefix) => {
        if (entry.isFile) {
            const file = await entryFile(entry);
            out.push({ file, path: prefix + file.name });
            return;
        }
        if (!entry.isDirectory) return;
        const children = await readAll(entry.createReader());
        for (const child of children) await walk(child, prefix + entry.name + '/');
    };

    for (const entry of roots) {
        if (entry.isFile) {
            const file = await entryFile(entry);
            out.push({ file, path: file.name });
        } else {
            await walk(entry, '');
        }
    }
    return out;
}

/** 整页拖放：任何位置松手都进上传队列；不拦的话浏览器会直接打开文件顶掉页面 */
function initDrag() {
    const hasFiles = e => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
    const canDrop = e => hasFiles(e) && !!ctxRef.getUsername();
    // 弹窗开着时的投放是给"页面内一键校验"用的，绝不能当成上传
    const modalOpen = () => !!document.querySelector('.modal-mask:not([hidden])');

    document.addEventListener('dragover', e => {
        if (!canDrop(e)) return;
        e.preventDefault();
        document.body.classList.toggle('dragging', !modalOpen());
    });
    document.addEventListener('dragleave', e => {
        if (e.relatedTarget) return;   // 只是穿梭到子元素，没出窗口
        document.body.classList.remove('dragging');
    });
    document.addEventListener('drop', async e => {
        document.body.classList.remove('dragging');
        if (!canDrop(e)) return;
        e.preventDefault();
        if (modalOpen()) return;
        let items = [];
        try {
            items = await collectDropped(e.dataTransfer);
        } catch (err) {
            toast('读取拖入内容失败：' + err.message, 'error');
            return;
        }
        if (items.length) uploadFiles(items);
    });
}

async function uploadFiles(items) {
    const username = ctxRef.getUsername();
    if (!username) { toast('请先登录', 'error'); return; }

    // 与服务端列表比对：同路径、同大小、同客户端修改时间 → 视为同一个文件，直接跳过不传
    let pending = items;
    let skipped = 0;
    try {
        const data = await api.files(username);
        const known = new Map((data.files || []).map(f => [f.path, f]));
        pending = items.filter(it => {
            const cur = known.get(it.path);
            const same = !!cur && cur.size === it.file.size && cur.src_mtime === it.file.lastModified;
            if (same) skipped++;
            return !same;
        });
    } catch (e) { /* 列表取不到就全部上传，服务端 merge 还会再判一次 */ }

    if (pending.length === 0) {
        toast(`与文件库一致的 ${skipped} 个文件已跳过`, 'info');
        return;
    }

    const totalBytes = pending.reduce((s, it) => s + it.file.size, 0);
    const LARGE_TOTAL = 10 * 1024 * 1024 * 1024;
    if (totalBytes > LARGE_TOTAL) {
        const go = await confirmDialog({
            title: '上传总大小超过 10GB',
            body: `本次共 ${pending.length} 个文件，合计 ${formatSize(totalBytes)}。上传会持续占用网络较长时间，确定继续吗？`,
            okText: '继续上传',
            cancelText: '取消',
        });
        if (!go) return;
    }

    // 预检：分片边传边写进同一个临时文件，峰值 ≈ 本批总量（改名后临时文件就是成品），留 5% 余量
    try {
        const disk = await api.disk();
        if (disk.success) {
            const required = totalBytes * 1.05;
            if (disk.free < required) {
                toast(`服务器剩余空间不足：本次约需 ${formatSize(required)}，当前可用 ${formatSize(disk.free)}`, 'error', 6000);
                return;
            }
        }
    } catch (e) { /* 查询失败不拦上传 */ }

    const empty = listEl.querySelector('.file-list-empty');
    if (empty) empty.remove();

    let ok = 0;
    let overwritten = 0;
    let mergeSkipped = 0;
    let firstError = null;
    for (let i = 0; i < pending.length; i++) {
        const { file, path } = pending[i];
        if (file.size > MAX_UPLOAD_SIZE) {
            firstError = firstError || `${path}: 文件过大，最大支持 30GB`;
            continue;
        }
        try {
            const result = await uploadOne(file, path, { index: i + 1, total: pending.length });
            if (result && result.skipped) {
                skipped++;
                mergeSkipped++;
            } else {
                ok++;
                if (result && result.overwritten) overwritten++;
            }
        } catch (err) {
            if (err && err.busy) { firstError = '已有传输进行中，批量上传已停止'; break; }
            firstError = firstError || (err && err.message) || '未知错误';
            if (err && err.cancelled) { firstError = '上传已取消'; break; }
        }
    }
    const failed = pending.length - ok - mergeSkipped;
    const notes = [];
    if (ok) notes.push(`成功 ${ok} 个${overwritten ? `（覆盖同名 ${overwritten} 个）` : ''}`);
    if (skipped) notes.push(`跳过 ${skipped} 个相同文件`);
    if (failed > 0) notes.push(`失败 ${failed} 个`);
    if (failed === 0) toast(`批量上传完成：${notes.join('，')}`, 'success');
    else toast(`${notes.join('，')}（首个原因：${firstError}）`, 'warn', 6000);
    ctxRef.refreshFiles();
}

/* ---------- 单个文件 ---------- */

function uploadOne(file, path, batch) {
    const username = ctxRef.getUsername();
    const token = acquire('upload', username);
    if (!token) {
        const err = new Error('已有传输进行中');
        err.busy = true;
        return Promise.reject(err);
    }

    const totalChunks = Math.max(1, Math.ceil(file.size / CHUNK_SIZE));
    const fileId = deriveFileId(username, path, file);
    token.fileId = fileId;

    const cell = makeRow({ path, label: path, size: file.size, mtime: 0, uploader: username, sha256: null, pickable: false });
    cell.classList.add('transferring', 'fresh-cell');
    cell.querySelector('.fsub').textContent = `${formatSize(file.size)} · 上传中 · ${username}`;
    listEl.insertBefore(cell, listEl.firstChild);

    const prefix = batch.total > 1 ? `第 ${batch.index}/${batch.total} 个` : '';
    const prog = bindRowProgress(cell, {
        totalSize: file.size,
        totalChunks,
        dir: prefix ? `上传 ${prefix}` : '上传',
        onCancel: cancelActive,
        onDone: () => cell.remove(),
        onFailed: () => cell.remove(),
    });
    token.timer = prog.timer;

    return new Promise((resolve, reject) => {
        const uploadChunk = (chunkIndex) => new Promise((chunkResolve, chunkReject) => {
            const blob = file.slice(chunkIndex * CHUNK_SIZE, Math.min((chunkIndex + 1) * CHUNK_SIZE, file.size));
            const xhr = new XMLHttpRequest();
            token.xhrs.push(xhr);
            xhr.upload.addEventListener('progress', e => {
                if (e.lengthComputable) prog.chunkProgress[chunkIndex] = e.loaded;
            });
            xhr.addEventListener('load', () => {
                if (xhr.status !== 200) {
                    let detail = '';
                    try { detail = JSON.parse(xhr.responseText).error || ''; } catch (e) { /* 非 JSON 响应 */ }
                    chunkReject(new Error('HTTP ' + xhr.status + (detail ? '：' + detail : '')));
                    return;
                }
                let data;
                try { data = JSON.parse(xhr.responseText); } catch (e) { chunkReject(new Error('响应解析错误')); return; }
                if (data.success) { prog.completeChunk(chunkIndex, blob.size); chunkResolve(); }
                else chunkReject(new Error(data.error || '分片上传失败'));
            });
            xhr.addEventListener('error', () => chunkReject(new Error('网络错误')));
            xhr.addEventListener('abort', () => chunkReject(new Error('已取消')));
            // 取消可能发生在派发下一片的间隙：已取消就绝不再发新请求
            if (token.cancelled) { chunkReject(new Error('已取消')); return; }
            // 裸 body：不拼 multipart，服务端省一次临时文件写+读；path 仅进服务端日志与 meta
            xhr.open('POST', api.chunkUploadUrl(username, path));
            xhr.setRequestHeader('X-File-Id', fileId);
            xhr.setRequestHeader('X-Chunk-Index', chunkIndex);
            xhr.setRequestHeader('X-File-Size', String(file.size));
            xhr.send(blob);
        });

        (async () => {
            // 断点续传：问服务端已有哪几片，只信"序号合法且大小分毫不差"的
            //（半路断掉的写入会留下截断片，大小对不上就重传，绝不带病合并）
            const expectedSize = i => (i === totalChunks - 1 ? file.size - i * CHUNK_SIZE : CHUNK_SIZE);
            let skip = new Set();
            try {
                const st = await api.uploadStatus(username, fileId);
                if (st.success) {
                    for (const r of st.received || []) {
                        if (r.index >= 0 && r.index < totalChunks && r.size === expectedSize(r.index)) {
                            skip.add(r.index);
                            prog.chunkProgress[r.index] = r.size;
                        }
                    }
                }
            } catch (e) { console.warn('查询已收分片失败，按全新上传处理', e); }
            if (skip.size) {
                prog.setCompleted(skip.size);
                toast(`检测到 ${skip.size}/${totalChunks} 片已传，从断点继续`, 'info');
            }

            const queue = Array.from({ length: totalChunks }, (_, i) => i).filter(i => !skip.has(i));
            const inFlight = new Set();
            let fatal = false;
            let firstError = null;   // 保住服务端拒绝的原始话术（如"磁盘空间不足"）

            while (queue.length > 0 && !fatal && !token.cancelled) {
                const idx = queue.shift();
                const p = uploadChunk(idx).catch(async err => {
                    if (!firstError) firstError = err;
                    if (token.cancelled) throw err;
                    await sleep(300);
                    if (token.cancelled) throw err;
                    return uploadChunk(idx).catch(async () => {
                        await sleep(800);
                        fatal = true;
                        throw firstError;
                    });
                });
                inFlight.add(p);
                // finally 派生的新 promise 没人 await，分片失败时会刷一屏 Uncaught (in promise)
                p.finally(() => inFlight.delete(p)).catch(() => {});
                if (inFlight.size >= PARALLEL_STREAMS) await Promise.race(inFlight);
            }
            await Promise.all(inFlight);
            if (fatal) throw firstError || new Error('部分分片上传失败');
        })()
            .then(() => {
                prog.settle('正在完成上传…');
                return api.merge({
                    username,
                    file_id: fileId,
                    path,
                    total_chunks: totalChunks,
                    src_mtime: file.lastModified,
                });
            })
            .then(data => {
                release(token);
                if (!data.success) throw new Error(data.error || '合并失败');
                prog.finish();
                resolve(data);
            })
            .catch(err => {
                release(token);
                prog.fail(token.cancelled ? '上传已取消' : '上传失败：' + err.message, token.cancelled);
                if (token.cancelled) err.cancelled = true;
                reject(err);
            });
    });
}

export function init(ctx) {
    ctxRef = ctx;
    fileInput.addEventListener('change', onPick);
    dirInput.addEventListener('change', onPickDir);
    initDrag();
}
