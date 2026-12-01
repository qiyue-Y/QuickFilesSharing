/* api.js — 接口封装与传输常量。username 与相对路径只走 query/body，绝不进请求头 */

export const CHUNK_SIZE = 32 * 1024 * 1024;          // 32MB 每片
export const PARALLEL_STREAMS = 4;                   // 4 路并行
export const NATIVE_DL_LIMIT = 1024 * 1024 * 1024;   // >1GB 交给浏览器下载管理器（分片方案要整文件驻留内存）
export const MAX_UPLOAD_SIZE = 30 * 1024 * 1024 * 1024;
export const LOW_DISK_BYTES = 10 * 1024 * 1024 * 1024;

function url(path, params) {
    return path + '?' + new URLSearchParams(params);
}

/* 每浏览器会话 token（16 位 hex，存 localStorage）：只用于下载审计日志，
 * 不是鉴权凭据。同一个页面的所有分片请求共用它，日志才能把一次下载串起来。 */
const CLIENT_TOKEN_KEY = 'qfs_client_token';
let clientTokenCache = null;

export function clientToken() {
    if (clientTokenCache) return clientTokenCache;
    let stored = null;
    try { stored = localStorage.getItem(CLIENT_TOKEN_KEY); } catch (e) { /* 隐私模式 */ }
    if (stored && /^[A-Za-z0-9_-]{8,64}$/.test(stored)) {
        clientTokenCache = stored;
        return clientTokenCache;
    }
    const bytes = new Uint8Array(8);
    crypto.getRandomValues(bytes);
    clientTokenCache = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    try { localStorage.setItem(CLIENT_TOKEN_KEY, clientTokenCache); } catch (e) { /* 写不进去就沿用本次内存值 */ }
    return clientTokenCache;
}

async function getJSON(path, params) {
    const res = await fetch(url(path, params));
    return res.json();
}

async function postJSON(path, body) {
    const res = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    return res.json();
}

export const api = {
    session: (username, mode, device) => postJSON('/api/session', { username, mode, device }),
    board: (username, afterId) => getJSON('/api/board', afterId == null ? { username } : { username, after: afterId }),
    sendBoard: (username, text, device) => postJSON('/api/board', { username, text, device }),
    deleteBoard: (username, id) => postJSON('/api/board/delete', { username, id }),
    files: (username) => getJSON('/api/files', { username }),
    disk: () => getJSON('/api/disk', {}),
    serverAddr: () => getJSON('/api/server-addr', {}),
    fileInfo: (username, path) => getJSON('/api/file/info', { username, path }),
    fileHash: (username, path) => getJSON('/api/file/hash', { username, path }),
    remove: (username, path) => postJSON('/api/delete', { username, path }),
    merge: (payload) => postJSON('/api/upload/merge', payload),
    uploadStatus: (username, fileId) => getJSON('/api/upload/status', { username, file_id: fileId }),
    abortUpload: (username, fileId) => postJSON('/api/upload/abort', { username, file_id: fileId }),
    zipBuild: (username, path) => postJSON('/api/zip/build', { username, path }),
    zipJobs: (username) => getJSON('/api/zip/jobs', { username }),

    chunkUploadUrl: (username, path) => url('/api/upload/chunk', { username, path }),
    chunkDownloadUrl: (username, path) => url('/api/download/chunk', { username, path, token: clientToken() }),
    downloadUrl: (username, path) => url('/api/download', { username, path, token: clientToken() }),
    zipDownloadUrl: (username, path) => url('/api/zip/download', { username, path, token: clientToken() }),
};

/* 复制给别人的地址：页面用 localhost 打开时换成服务器局域网 IP，否则接收端连不上。
 * IP 走 30s TTL 缓存——4 个调用点共用，DHCP 换地址低频，旧值最多糊半分钟 */
const ADDR_TTL_MS = 30 * 1000;
let addr = { ip: null, at: 0 };

export async function shareOrigin() {
    if (!['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) return location.origin;
    if (!addr.ip || Date.now() - addr.at > ADDR_TTL_MS) {
        try {
            const d = await api.serverAddr();
            if (d.ip) addr = { ip: d.ip, at: Date.now() };
        } catch (e) { console.warn('取局域网 IP 失败，退回地址栏 origin', e); }
    }
    if (!addr.ip) return location.origin;
    const u = new URL(location.origin);
    u.hostname = addr.ip;
    return u.origin;
}
