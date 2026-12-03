"""
简易文件快传 + 共享留言板 HTTP 服务
功能：用户按用户名进入后，可查看/下载/删除共享文件库，并在共享留言板上收发文本；
     用户名只用于记录文件上传人
目录：支持整文件夹上传，文件库按目录树展示；目录可在服务端打包成 zip 下载
     （打包进度全站可见，产物 24 小时清扫，目录一变即失效）
存储：留言板为全员共享的一块板，存 clipboards/messages.db（SQLite，标准库）；
     文件存共享库根 files/（可含子目录），索引 files/.index.json，打包产物在 files/.zips/
运行：python http_messages_share.py
访问：http://localhost:5000（启动后自动打开浏览器；端口被旧实例占用时会拒绝启动）
管理台：http://localhost:5000/admin（仅本机可开：改存储目录、看文件库概览与日志）
上传限制：最大30GB（支持分片并行上传，跑满带宽）
下载：支持 Range 分片并行下载
完整性：每个文件记录 SHA-256（上传完成后转后台线程计算），可对比校验
日志：<文件库>/.logs/app.log（滚动，20MB × 5；默认 <下载目录>/qfs/.logs），同时输出到控制台
"""

from flask import Flask, g, render_template, request, jsonify, send_from_directory, send_file, Response
from werkzeug.exceptions import HTTPException
import hashlib
import json
import logging
import mimetypes
import queue
import re
import sqlite3
import sys
import os
import time
import shutil
import subprocess
import threading
import uuid
import webbrowser
import zipfile
from logging.handlers import RotatingFileHandler
from urllib.parse import quote

# Windows 注册表可能把 .js 的 Content Type 改成 text/plain，浏览器会按严格 MIME 拒绝执行 ES Module
mimetypes.add_type('text/javascript', '.js')
# Python 的 mimetypes 默认不认识 .woff2，不补会以 octet-stream 下发，部分浏览器（Safari）会拒绝加载字体
mimetypes.add_type('font/woff2', '.woff2')

app = Flask(__name__)
# 30GB 最大上传大小 (30 * 1024^3 字节)
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024 * 1024  # 30GB max file size

# === 调优参数 ===
CHUNK_SIZE = 32 * 1024 * 1024       # 分片大小：32MB（前端分片）
STREAM_CHUNK = 16 * 1024 * 1024     # 流式写入缓冲：16MB
DOWNLOAD_READ_CHUNK = 1 * 1024 * 1024   # 下载流读块：1MB（读块越小，waitress 能囤的未发数据越少，计时越接近真实发送）
OUTBUF_HIGH_WATERMARK = 1 * 1024 * 1024 # waitress 每连接未发送缓冲上限：默认 16MB 会把一整个 32MB 分片先囤进内存再慢慢发
WAITRESS_FLUSH_BYTES = 512 * 1024   # waitress 有任务在跑时攒够这么多才动 socket；必须小于上一个水位，否则等待发送与发送阈值互等（实测死锁）
SOCKET_SEND_BUF = 4 * 1024 * 1024   # Socket 发送缓冲：4MB
SOCKET_RECV_BUF = 4 * 1024 * 1024   # Socket 接收缓冲：4MB

# 完整性校验与文件索引
HASH_ALGO = "sha256"                # 校验算法，同时作为接口字段名
INDEX_FILE = ".index.json"          # 共享文件库根目录下的索引：校验码 + 上传人
SHARED_MARKER = ".qfs-shared"       # 一次性迁移完成标记（扁平布局）
_hash_lock = threading.Lock()       # 保护索引的读改写

# 输入校验：username/filename/file_id 直接拼进存储路径，必须挡住路径穿越
_USERNAME_RE = re.compile(r"^[\w-]{1,20}$")   # \w 含中文等 Unicode 字母数字；上限 20 与前端 maxlength 同口径
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
_DOWNLOAD_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")   # 下载审计用，非鉴权

# 留言板：全员共用一块板（文件仍按用户隔离），SQLite 单文件、标准库自带
BOARD_VISIBLE = 5        # 页面只展示最近 5 条，更早的留在库里不展示
BOARD_TEXT_MAX = 2000    # 单条留言字数上限
_board_lock = threading.Lock()   # 串行化 INSERT，避免多线程同时写

# 程序目录锚定：打包成 exe 后 __file__ 指向临时解压目录，数据必须落在 exe 旁边，
# 所以 frozen 时取 sys.executable 所在目录；其余接口也统一用它，不跟进程 CWD 走
APP_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
CONFIG_FILE = os.path.join(APP_DIR, "qfs-config.json")


def _default_files_dir():
    """默认上传目录：<下载目录>/qfs。Windows 走已知文件夹（用户改过下载位置也生效），
    拿不到就退 ~/Downloads/qfs"""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            # FOLDERID_Downloads = {374DE290-123F-4565-9164-39C4925E467B}
            guid = _GUID(
                0x374DE290, 0x123F, 0x4565,
                (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
            )
            ptr = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_wchar_p),
            ]
            shell32.SHGetKnownFolderPath.restype = ctypes.c_long
            if shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(ptr)) == 0 and ptr.value:
                downloads = ptr.value
                ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(ptr, ctypes.c_void_p))
                return os.path.join(downloads, "qfs")
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads", "qfs")


DEFAULT_FILES_DIR = _default_files_dir()

# 旧布局迁移来源（内容散放在上级目录里 → 挪进其下 qfs/），给启动日志用
_storage_migrated_from = None

# 留言库与配置跟程序走；日志放文件库目录的 .logs/（随 files_dir，默认 <下载目录>/qfs/.logs）；
# 上传文件目录默认在下载目录，可在管理台改（qfs-config.json 的 files_dir）
CLIPBOARD_DIR = os.path.join(APP_DIR, "clipboards")
BOARD_DB = os.path.join(CLIPBOARD_DIR, "messages.db")   # 共享留言板；开着库时同目录会有 -wal/-shm
if not os.path.exists(CLIPBOARD_DIR):
    os.makedirs(CLIPBOARD_DIR)

log = logging.getLogger("qfs")
_LOG_FMT = logging.Formatter(
    "[%(asctime)s] %(levelname)-7s [%(process)d] %(message)s", "%Y-%m-%d %H:%M:%S"
)


def setup_console_logging():
    """先只装控制台：load_files_dir 的告警发生在日志路径确定之前，也得看得见"""
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(_LOG_FMT)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.addHandler(stream_handler)


setup_console_logging()


def setup_file_logging():
    """文件日志要等 FILES_DIR 定下来才有路径，所以拆成两步（单文件 20MB，保留 5 份）"""
    # gunicorn 多 worker 共享同一文件句柄会让轮转互相踩踏，交给 gunicorn 自己的 accesslog/errorlog
    if "gunicorn" in sys.modules:
        return
    os.makedirs(LOG_DIR, exist_ok=True)
    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8", delay=True
    )
    file_handler.setFormatter(_LOG_FMT)
    logging.getLogger().addHandler(file_handler)
    log.info("日志初始化完成 -> %s", os.path.abspath(LOG_FILE))


def _files_dir_reject_reason(path):
    """存储目录不能是盘符根、程序目录本身或程序目录的祖先：启动迁移会把这些位置下的
    非隐藏一级目录当旧用户目录搬走，可能伤到源码、留言库等程序数据"""
    p = os.path.normcase(os.path.abspath(path))
    _drive, tail = os.path.splitdrive(p)
    if tail in ("\\", "/", "") or p == os.path.normcase(os.sep):
        return "不能选磁盘根目录"
    app = os.path.normcase(os.path.abspath(APP_DIR))
    if p == app:
        return "不能选程序所在目录，请选一个单独的文件夹"
    try:
        if os.path.commonpath([p, app]) == p:
            return "不能选程序目录的上级目录"
    except ValueError:
        pass   # 不同盘符，互不包含
    return None


def _storage_root_for(parent):
    """所选目录只当"上级目录"：实际存储固定在其下 qfs/；选中的本身就是 qfs 目录时直接用，避免 qfs/qfs"""
    parent = os.path.normpath(parent)
    return parent if os.path.basename(parent).lower() == "qfs" else os.path.join(parent, "qfs")


def _migrate_scattered_into_qfs(parent, root):
    """旧布局兼容：上级目录里散放着文件库内容（有 .qfs-shared / .index.json 标记）时，
    启动时一次性全部挪进其下 qfs/。同卷 os.replace 改名，不复制不删；
    标记文件最后搬——中途失败下次启动还能认出旧布局接着搬。"""
    entries = os.listdir(parent)
    if SHARED_MARKER not in entries and INDEX_FILE not in entries:
        return False   # 不是旧布局（或已经搬完），不动
    marker_rank = lambda name: 2 if name == SHARED_MARKER else 1 if name == INDEX_FILE else 0
    qfs_name = os.path.basename(root)
    for name in sorted(entries, key=marker_rank):
        if name == qfs_name:
            continue
        src = os.path.join(parent, name)
        dst = os.path.join(root, name)
        if os.path.exists(dst):
            raise RuntimeError(f"qfs 子目录里已有同名项: {dst}")
        os.replace(src, dst)
        log.info("旧布局迁移: %s -> %s", src, dst)
    return True


def load_files_dir():
    """读 qfs-config.json 的 files_dir（存的是用户所选的上级目录，qfs 子目录由程序自动建）；
    旧布局（内容散放在上级目录里）启动时一次性挪进 qfs/。不合法就回退默认目录（配置只有这一项）"""
    global _storage_migrated_from
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            configured = json.load(f).get("files_dir")
    except FileNotFoundError:
        configured = None
    except Exception:
        log.exception("配置文件读取失败，回退默认目录: %s", CONFIG_FILE)
        configured = None
    if isinstance(configured, str) and configured.strip() and os.path.isabs(configured.strip()):
        parent = os.path.normpath(configured.strip())
        root = _storage_root_for(parent)
        reason = _files_dir_reject_reason(root)
        if reason:
            log.error("配置的存储目录不安全（%s），回退默认目录: %s", reason, root)
        else:
            try:
                os.makedirs(root, exist_ok=True)
            except OSError:
                log.exception("配置的存储目录无法创建，回退默认目录: %s", root)
                root = None
            if root is not None:
                try:
                    if _migrate_scattered_into_qfs(parent, root):
                        _storage_migrated_from = parent
                except (OSError, RuntimeError) as e:
                    log.exception("把旧布局内容搬进 qfs/ 失败: %s", parent)
                    print(f"  [错误] 把 {parent} 里的内容搬进 qfs/ 子目录失败：{e}")
                    print("         请关闭占用这些文件的程序（下载、预览、同步盘等）后重新启动。")
                    sys.exit(1)
                if os.access(root, os.W_OK):
                    return root
                log.error("配置的存储目录不可写，回退默认目录: %s", root)
    elif configured is not None:
        log.warning("配置里的 files_dir 不合法（需绝对路径），回退默认目录: %r", configured)
    try:
        os.makedirs(DEFAULT_FILES_DIR, exist_ok=True)
        return DEFAULT_FILES_DIR
    except OSError:
        # 下载目录被重定向到不可写位置等：退程序目录，至少别让服务起不来
        log.exception("默认目录不可用，回退程序目录: %s", DEFAULT_FILES_DIR)
        fallback = os.path.join(APP_DIR, "files")
        os.makedirs(fallback, exist_ok=True)
        return fallback


def save_files_dir(path):
    """原子写配置：临时文件 + fsync + os.replace"""
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"files_dir": path}, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CONFIG_FILE)


FILES_DIR = load_files_dir()

# 日志跟文件库走；点开头目录，文件列表 / 哈希对账 / 打包指纹都会跳过它
LOG_DIR = os.path.join(FILES_DIR, ".logs")
LOG_FILE = os.path.join(LOG_DIR, "app.log")
setup_file_logging()

if _storage_migrated_from:
    log.info("旧布局迁移完成: %s 下的内容已全部放入 %s", _storage_migrated_from, os.path.abspath(FILES_DIR))


def normalize_username(username):
    """校验用户名：字母 / 数字 / 下划线 / 连字符 / 中文，1~20 字符；非法返回 None，空白回退 default"""
    if not username or not str(username).strip():
        return "default"
    username = str(username).strip()
    return username if _USERNAME_RE.match(username) else None


# Windows 设备名：open("NUL.txt") 也会命中设备而不是创建文件，上传会"假成功"，整类拒绝
_WIN_DEVICE_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10)),
}


def safe_filename(filename):
    """文件名校验：拒绝路径分隔符、..、隐藏文件（含 .index.json）、控制字符、冒号
    （Windows 上 name:stream 会静默写成 NTFS 数据流）、Windows 设备名、结尾点/空格
    （Windows 会静默归一化，导致哈希记录键对不上）、超长名；非法返回 None"""
    if not filename:
        return None
    filename = str(filename).strip()
    if not filename or filename in (".", ".."):
        return None
    if "/" in filename or "\\" in filename or ":" in filename or filename.startswith("."):
        return None
    if any(ord(c) < 32 for c in filename):
        return None
    if filename.split(".")[0].upper() in _WIN_DEVICE_NAMES:
        return None
    if filename != filename.rstrip(" ."):
        return None
    if len(filename) > 200:
        return None
    return filename


RELPATH_MAX_CHARS = 200   # 相对路径总长：给 Windows 260 路径上限下的基础目录留余量
RELPATH_MAX_DEPTH = 32    # 目录层数上限


def safe_relpath(relpath):
    """目录内相对路径校验：POSIX 风格 / 分段，每段过 safe_filename（挡掉 ..、隐藏段、
    设备名、冒号等），另拒绝空段、首尾斜杠、总长与层数超限。非法返回 None"""
    if not relpath:
        return None
    relpath = str(relpath).strip()
    if not relpath or relpath.startswith("/") or relpath.endswith("/"):
        return None
    parts = relpath.split("/")
    if len(parts) > RELPATH_MAX_DEPTH or len(relpath) > RELPATH_MAX_CHARS:
        return None
    if any(not part or safe_filename(part) is None for part in parts):
        return None
    return relpath


def relpath_to_disk(user_dir, relpath):
    """已通过 safe_relpath 的相对路径拼成磁盘路径（按段 join，不做字符串拼接）"""
    return os.path.join(user_dir, *relpath.split("/")) if relpath else user_dir


def relpath_from_disk(user_dir, full_path):
    """磁盘路径转回 POSIX 风格相对路径（哈希记录与接口统一用这个口径）"""
    return os.path.relpath(full_path, user_dir).replace(os.sep, "/")


def request_relpath():
    """取请求里的相对路径：path 优先，filename 回退（老 curl 命令只发根级文件名）。
    非法返回 None；空也按非法处理，调用方统一挡"""
    raw = request.args.get("path")
    if raw is None:
        raw = request.args.get("filename")
    return safe_relpath(raw or "")


def prune_empty_parents(user_dir, relpath):
    """删除文件/目录后自底向上剪掉空父目录（用户根不动），列表里不留空壳目录"""
    parent = relpath.rsplit("/", 1)[0] if "/" in relpath else ""
    while parent:
        parent_dir = relpath_to_disk(user_dir, parent)
        try:
            if not os.path.isdir(parent_dir) or os.listdir(parent_dir):
                return
            os.rmdir(parent_dir)
        except OSError:
            return
        parent = parent.rsplit("/", 1)[0] if "/" in parent else ""


def bad_request(error):
    return jsonify({"success": False, "error": error}), 400


def download_token():
    """下载审计 token：浏览器会话生成后随 query 传来；手工请求没有就记 -"""
    token = (request.args.get("token") or "").strip()
    return token if _DOWNLOAD_TOKEN_RE.match(token) else "-"


# 下载会话：分片请求彼此独立，按 (客户端 IP, token, 用户, 文件) 合成一次整文件下载，
# 所有区间拼满才记一行汇总；超时没拼满（取消/断线）在下次请求时清掉并留一行记录
DL_SESSION_TTL = 10 * 60
_dl_sessions = {}
_dl_sessions_lock = threading.Lock()


def _dl_merge(intervals, start, end):
    merged = []
    for a, b in sorted(intervals + [[start, end]]):
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _dl_covered(intervals):
    return sum(b - a + 1 for a, b in intervals)


def _dl_prune(now):
    for key in [k for k, s in _dl_sessions.items() if now - s["last"] > DL_SESSION_TTL]:
        sess = _dl_sessions.pop(key)
        log.warning(
            "下载未完成: user=%s file=%s 已传=%s/%s 区间=%d token=%s from=%s",
            sess["user"], sess["file"], human_size(_dl_covered(sess["intervals"])),
            human_size(sess["size"]), len(sess["parts"]), sess["token"], sess["ip"],
        )


def _dl_begin(token, username, filename, size, ip, started_at):
    """登记/复用一次下载会话；文件大小变了视为新一轮，丢掉旧进度"""
    key = (ip, token, username, filename)
    now = time.monotonic()
    with _dl_sessions_lock:
        _dl_prune(now)
        sess = _dl_sessions.get(key)
        if sess is None or sess["size"] != size:
            _dl_sessions[key] = {
                "user": username, "file": filename, "size": size,
                "start": started_at, "last": now, "intervals": [], "parts": set(),
                "token": token, "ip": ip,
            }
    return key


def _dl_finish(key, start, end):
    """一个分片真正发完：拼区间，凑满整个文件时记汇总并结束会话；重试的同一区间只算一次"""
    with _dl_sessions_lock:
        sess = _dl_sessions.get(key)
        if sess is None:
            return
        now = time.monotonic()
        sess["last"] = now
        sess["parts"].add((start, end))
        sess["intervals"] = _dl_merge(sess["intervals"], start, end)
        if _dl_covered(sess["intervals"]) < sess["size"]:
            return
        del _dl_sessions[key]
    elapsed = now - sess["start"]
    log.info(
        "文件下载完成: user=%s file=%s size=%s 分片=%d 总耗时=%.2fs 均速=%.2fMB/s token=%s from=%s",
        sess["user"], sess["file"], human_size(sess["size"]), len(sess["parts"]), elapsed,
        sess["size"] / 1048576 / elapsed if elapsed > 0 else 0, sess["token"], sess["ip"],
    )


def board_conn():
    conn = sqlite3.connect(BOARD_DB, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def normalize_device(device):
    """设备名只用于展示：压平空白、去掉控制字符、限长 24"""
    device = re.sub(r"\s+", " ", str(device or "")).strip()[:24]
    return "".join(c for c in device if ord(c) >= 32) or "未知设备"


def init_board():
    """建表。留言板只有 SQLite 这一个存储，代码不读旧的 clipboards/<user>.txt"""
    conn = board_conn()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  author TEXT NOT NULL,"
            "  device TEXT NOT NULL,"
            "  ts REAL NOT NULL,"
            "  text TEXT NOT NULL)"
        )
        conn.commit()
    finally:
        conn.close()


def append_message(author, device, text):
    """写入一条留言，返回自增 id"""
    conn = board_conn()
    try:
        with _board_lock:
            cur = conn.execute(
                "INSERT INTO messages (author, device, ts, text) VALUES (?, ?, ?, ?)",
                (author, device, time.time(), text),
            )
            conn.commit()
            return cur.lastrowid
    finally:
        conn.close()


def fetch_board(after_id=None):
    """最近 BOARD_VISIBLE 条（按时间正序）；after_id 等于当前最新 id 时只回「没变化」"""
    conn = board_conn()
    try:
        stat = conn.execute("SELECT COUNT(*) AS n, MAX(id) AS latest FROM messages").fetchone()
        total, latest = stat["n"], stat["latest"] or 0
        if after_id is not None and after_id == latest:
            return {"messages": [], "latest_id": latest, "total": total, "unchanged": True}
        rows = conn.execute(
            "SELECT id, author, device, ts, text FROM messages ORDER BY id DESC LIMIT ?",
            (BOARD_VISIBLE,),
        ).fetchall()
    finally:
        conn.close()
    return {"messages": [dict(r) for r in reversed(rows)], "latest_id": latest, "total": total}


def delete_message(message_id, username):
    """删除一条留言，作者必须与请求里的 username 一致。返回 'ok' / 'missing' / 'forbidden'"""
    conn = board_conn()
    try:
        with _board_lock:
            row = conn.execute("SELECT author FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                return "missing"
            if row["author"] != username:
                return "forbidden"
            conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
            conn.commit()
            return "ok"
    finally:
        conn.close()


def library_dir():
    """共享文件库根目录（所有用户同一份），确保存在"""
    if not os.path.isdir(FILES_DIR):
        os.makedirs(FILES_DIR)
    return FILES_DIR


UPLOAD_TMP = ".uploads"           # 上传中的临时目录（每个 file_id 一个）
UPLOAD_DATA = "data.bin"          # 4 路并行按片偏移写入的同一临时文件
UPLOAD_META = "meta.json"         # 文件名/大小/已收分片记录，逐片原子更新

# 同一 file_id 的 meta 读写必须串行化；data.bin 的写不拿这把锁（4 路并行的 offset 互不重叠）
_upload_locks = {}
_upload_locks_guard = threading.Lock()


def upload_lock(file_id):
    with _upload_locks_guard:
        lock = _upload_locks.get(file_id)
        if lock is None:
            lock = _upload_locks[file_id] = threading.Lock()
        return lock


def upload_dir_path(file_id):
    """上传临时目录的纯路径，不建目录；要 mkdir 用 get_upload_dir"""
    return os.path.join(FILES_DIR, UPLOAD_TMP, file_id)


_finalize_locks = {}
_finalize_locks_guard = threading.Lock()


def finalize_lock(relpath):
    """同一目标路径的上传收尾串行化：判重、替换文件、写索引必须连成一段，
    否则两个并发覆盖可能让索引的上传人/客户端修改时间配到另一个文件的内容上"""
    with _finalize_locks_guard:
        lock = _finalize_locks.get(relpath)
        if lock is None:
            lock = _finalize_locks[relpath] = threading.Lock()
        return lock


def get_upload_dir(file_id):
    """获取（必要时创建）上传临时目录"""
    upload_dir = upload_dir_path(file_id)
    os.makedirs(upload_dir, exist_ok=True)
    return upload_dir


def cleanup_upload(file_id):
    """清理上传临时目录。取消上传时可能还有分片线程握着 data.bin 在写（Windows 删不掉，改名也被挡），
    重试等写线程松手；仍删不掉只记日志，留给下次启动的 sweep 兜底"""
    upload_dir = upload_dir_path(file_id)
    for _ in range(5):
        shutil.rmtree(upload_dir, ignore_errors=True)
        if not os.path.isdir(upload_dir):
            return
        time.sleep(0.2)
    log.warning("上传临时目录清理失败（仍被占用），留待启动清扫: %s", upload_dir)


def read_upload_meta(upload_dir):
    """读 meta.json；没有返回 None，内容坏了记 warning 也按 None（下一次分片会重建）"""
    path = os.path.join(upload_dir, UPLOAD_META)
    try:
        with open(path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("上传元信息读取失败（按缺失处理）: %s: %s", upload_dir, e)
        return None
    return meta if isinstance(meta, dict) else None


def write_upload_meta(upload_dir, meta):
    """原子更新 meta：临时文件 fsync 后 os.replace，进程崩溃不会留下半截 JSON"""
    path = os.path.join(upload_dir, UPLOAD_META)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def expected_chunk_size(idx, file_size):
    """第 idx 片应有的字节数（末片按文件大小截）；序号越界返回 None。
    空文件只有第 0 片、长度为 0"""
    start = idx * CHUNK_SIZE
    if file_size == 0:
        return 0 if idx == 0 else None
    if start >= file_size:
        return None
    return min(CHUNK_SIZE, file_size - start)


def write_chunk_at(upload_dir, idx, stream, expected):
    """把请求体流式写到 data.bin 的 idx*CHUNK_SIZE 偏移处，返回实收字节数。
    写完 fsync：meta 里记下的每一片都必须真正落盘，续传才敢跳过它"""
    data_path = os.path.join(upload_dir, UPLOAD_DATA)
    if not os.path.exists(data_path):
        try:
            open(data_path, "xb").close()   # 并发首片：别人先建好就复用
        except FileExistsError:
            pass
    written = 0
    with open(data_path, "r+b") as dst:
        dst.seek(idx * CHUNK_SIZE)
        while written < expected:
            buf = stream.read(min(STREAM_CHUNK, expected - written))
            if not buf:
                break
            dst.write(buf)
            written += len(buf)
        dst.flush()
        os.fsync(dst.fileno())
    return written


def exclusive_path(user_dir, filename):
    """重名时追加时间戳与序号，返回一个当前不存在的路径。配合 open('x') 独占创建：
    并发同名也不会互相覆盖——同秒同名只加一层时间戳仍可能撞，循环序号兜底"""
    candidate = os.path.join(user_dir, filename)
    if not os.path.exists(candidate):
        return candidate
    name, ext = os.path.splitext(filename)
    base = os.path.join(user_dir, f"{name}_{int(time.time())}")
    counter = 0
    while True:
        candidate = f"{base}{'' if counter == 0 else f'_{counter}'}{ext}"
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def mark_uploaded(relpath, username, src_mtime=None):
    """覆盖写入后更新索引：上传人换成这次的操作人，记下客户端修改时间供下次判重，
    旧校验码与旧指纹一并作废（文件内容变了），由后台重新计算"""
    with _hash_lock:
        records = read_hashes()
        record = records.get(relpath)
        if not isinstance(record, dict):
            record = {}
        record["uploader"] = username
        if src_mtime is not None:
            record["src_mtime"] = src_mtime
        record.pop(HASH_ALGO, None)
        record.pop("size", None)
        record.pop("mtime", None)
        records[relpath] = record
        write_hashes(records)


def finalize_upload(username, file_id, relpath, total_chunks, src_mtime=None):
    """校验片齐全后把 data.bin 放到最终路径，返回 (相对路径, skipped, overwritten)。
    同路径、同大小、客户端修改时间一致 → 视为同一个文件直接跳过（不动已有内容与上传人）；
    否则覆盖同名文件（覆盖后上传人换成这次的操作人）。不齐/损坏抛 ValueError。"""
    upload_dir = upload_dir_path(file_id)
    if not os.path.isdir(upload_dir):
        raise ValueError("没有可合并的上传数据")

    with upload_lock(file_id):
        meta = read_upload_meta(upload_dir)
        if meta is None:
            raise ValueError("上传元信息缺失，无法合并")
        file_size = meta.get("size")
        if not isinstance(file_size, int) or file_size < 0:
            raise ValueError("上传元信息损坏")
        # 偏移是按当前 CHUNK_SIZE 算的，分片大小变了就不能拿旧 data.bin 续
        if meta.get("chunk_size") != CHUNK_SIZE:
            raise ValueError("分片大小与服务端当前配置不一致，请重新上传")

        expected_total = 1 if file_size == 0 else (file_size + CHUNK_SIZE - 1) // CHUNK_SIZE
        if total_chunks != expected_total:
            raise ValueError(f"分片数量不符: 文件大小 {file_size} 应为 {expected_total} 片，收到 {total_chunks}")
        wanted = [expected_chunk_size(i, file_size) for i in range(total_chunks)]
        received = meta.get("received") or {}
        missing = [i for i, size in enumerate(wanted) if received.get(str(i)) != size]
        if missing:
            raise ValueError(f"分片不齐全: 缺 {len(missing)} 片（首个缺第 {missing[0]} 片）")

        data_path = os.path.join(upload_dir, UPLOAD_DATA)
        try:
            data_size = os.path.getsize(data_path)
        except OSError:
            raise ValueError("上传临时文件不存在")
        if data_size != file_size:
            raise ValueError(f"临时文件大小不符: 期望 {file_size}，实际 {data_size}")

        with finalize_lock(relpath):
            root = library_dir()
            target = relpath_to_disk(root, relpath)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.isdir(target):
                raise ValueError("同名的目录已存在，无法写入同名文件")

            existed = os.path.isfile(target)
            if existed and src_mtime is not None:
                record = read_hashes().get(relpath)
                try:
                    same_size = os.path.getsize(target) == file_size
                except OSError:
                    same_size = False
                if (same_size and isinstance(record, dict)
                        and record.get("src_mtime") == src_mtime):
                    cleanup_upload(file_id)
                    return relpath, True, False

            # 覆盖同名文件：Windows 上目标正被哈希线程/下载读取时替换会失败，短重试等句柄松手
            last_error = None
            for _attempt in range(5):
                try:
                    os.replace(data_path, target)
                    last_error = None
                    break
                except FileNotFoundError:
                    last_error = None
                    break
                except PermissionError as e:
                    last_error = e
                    time.sleep(0.2)
                except OSError as e:
                    last_error = e
                    break
            if last_error is not None:
                raise ValueError("写入目标文件失败（可能正被下载或校验），请稍后重试")
            mark_uploaded(relpath, username, src_mtime)

    cleanup_upload(file_id)
    return relpath, False, existed


def index_path():
    return os.path.join(FILES_DIR, INDEX_FILE)


def read_hashes():
    """读取文件索引，格式 {相对路径: {sha256, size, mtime, uploader}}"""
    path = index_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            records = json.load(f)
        return records if isinstance(records, dict) else {}
    except (OSError, ValueError):
        log.warning("文件索引读取失败，按空处理: %s", path)
        return {}


def write_hashes(records):
    """原子写入文件索引（临时文件 + 替换），避免并发写坏"""
    path = index_path()
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except OSError:
        log.exception("文件索引写入失败: %s", path)


def set_uploader(relpath, uploader):
    """记录文件的上传人；索引里可能还没有哈希记录，单建一条也成立"""
    if not uploader:
        return
    with _hash_lock:
        records = read_hashes()
        record = records.get(relpath)
        if not isinstance(record, dict):
            record = {}
        record["uploader"] = uploader
        records[relpath] = record
        write_hashes(records)


def get_uploader(relpath):
    record = read_hashes().get(relpath)
    return record.get("uploader") if isinstance(record, dict) else None


def file_signature(file_path):
    """文件指纹 (大小, 修改时间)，取不到返回 None"""
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    return st.st_size, st.st_mtime


def record_hash(relpath, digest, signature=None):
    """记录文件的哈希，连同大小与修改时间一起存，供判断记录是否还有效。
    signature 传入计算前抓取的指纹：长耗时计算后绝不重新 stat，
    否则文件中途被换会把旧内容的哈希配上新签名，known_hash 判有效报错值。
    整体合并写：不得覆盖已有的 uploader 字段"""
    if signature is None:
        signature = file_signature(relpath_to_disk(FILES_DIR, relpath))
    if signature is None:
        return
    with _hash_lock:
        records = read_hashes()
        record = records.get(relpath)
        if not isinstance(record, dict):
            record = {}
        record.update({HASH_ALGO: digest, "size": signature[0], "mtime": signature[1]})
        records[relpath] = record
        write_hashes(records)


def drop_hash(relpath):
    """删除文件时同步清理索引记录"""
    with _hash_lock:
        records = read_hashes()
        if records.pop(relpath, None) is None:
            return
        write_hashes(records)


def drop_hashes_under(relpath_prefix):
    """删除目录时清掉该前缀下的全部索引记录"""
    with _hash_lock:
        records = read_hashes()
        stale = [k for k in records if k == relpath_prefix or k.startswith(relpath_prefix + "/")]
        if not stale:
            return
        for key in stale:
            records.pop(key, None)
        write_hashes(records)


def hash_file(file_path):
    """分块计算文件哈希，内存占用恒定"""
    hasher = hashlib.new(HASH_ALGO)
    with open(file_path, "rb") as f:
        while True:
            buf = f.read(STREAM_CHUNK)
            if not buf:
                break
            hasher.update(buf)
    return hasher.hexdigest()


def known_hash(record, signature):
    """记录与当前文件指纹一致才算有效，文件被改过则作废"""
    if signature is None or not isinstance(record, dict):
        return None
    if record.get("size") != signature[0] or record.get("mtime") != signature[1]:
        return None
    return record.get(HASH_ALGO)


def get_known_hash(relpath):
    """按相对路径取有效的哈希记录，没有则返回 None"""
    record = read_hashes().get(relpath)
    return known_hash(record, file_signature(relpath_to_disk(FILES_DIR, relpath)))


def reconcile_hashes():
    """启动对账：清掉已删除文件的记录，给没有有效记录的文件补算校验码"""
    if not os.path.isdir(FILES_DIR):
        return
    started = time.monotonic()
    hashed = pruned = failed = 0
    try:
        records = read_hashes()
        # 递归收集可见文件（跳过点开头目录/文件），键是 POSIX 相对路径
        files = {}
        for root, dirnames, filenames in os.walk(FILES_DIR):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if name.startswith("."):
                    continue
                full = os.path.join(root, name)
                files[relpath_from_disk(FILES_DIR, full)] = full

        # 删除的文件 → 清记录；无有效记录的文件 → 补算（hash_file 可能耗时几十秒，留在锁外）
        gone = [name for name in records if name not in files]
        backfill = {}
        for relpath, full in files.items():
            signature = file_signature(full)
            if signature is None or known_hash(records.get(relpath), signature) is not None:
                continue
            log.info("补算校验码: file=%s size=%s", relpath, human_size(signature[0]))
            backfill[relpath] = {HASH_ALGO: hash_file(full), "size": signature[0], "mtime": signature[1]}

        if gone or backfill:
            # 进锁后重读再合并写出：直接写手里这份旧快照会覆盖并发上传写入的新记录
            with _hash_lock:
                fresh = read_hashes()
                for name in gone:
                    fresh.pop(name, None)
                for relpath, patch in backfill.items():
                    record = fresh.get(relpath)
                    if not isinstance(record, dict):
                        record = {}
                    record.update(patch)
                    fresh[relpath] = record
                write_hashes(fresh)
            pruned = len(gone)
            hashed = len(backfill)
    except Exception:
        failed = 1
        log.exception("校验码对账失败")

    log.info(
        "校验码对账完成: 补算 %d 个, 清理 %d 条, 失败 %d 次, 耗时 %.2fs",
        hashed, pruned, failed, time.monotonic() - started
    )


def sweep_stale_uploads(max_age_hours=24):
    """清理残留的上传临时目录（中断/取消的孤儿）。以目录内最新文件的 mtime 判断，
    防止误删仍在进行中的上传——活跃上传会持续 fsync data.bin 并更新 meta"""
    if not os.path.isdir(FILES_DIR):
        return
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    uploads_root = os.path.join(FILES_DIR, UPLOAD_TMP)
    if not os.path.isdir(uploads_root):
        return
    for file_id in os.listdir(uploads_root):
        upload_dir = os.path.join(uploads_root, file_id)
        if not os.path.isdir(upload_dir):
            continue
        try:
            entries = os.listdir(upload_dir)
            newest = max(
                (os.path.getmtime(os.path.join(upload_dir, n)) for n in entries),
                default=os.path.getmtime(upload_dir)
            )
        except OSError:
            continue
        if newest < cutoff:
            meta = read_upload_meta(upload_dir) or {}
            received = meta.get("received") or {}
            try:
                received_bytes = os.path.getsize(os.path.join(upload_dir, UPLOAD_DATA))
            except OSError:
                received_bytes = -1
            log.info(
                "清理未完成上传: user=%s file_id=%s file=%s 已收分片=%d 已收=%s 最后写入=%s",
                meta.get("uploader", "-"), file_id, meta.get("filename", "?"), len(received),
                human_size(received_bytes) if received_bytes >= 0 else "?",
                time.strftime("%Y-%m-%d %H:%M", time.localtime(newest))
            )
            shutil.rmtree(upload_dir, ignore_errors=True)
            removed += 1
    if removed:
        log.info("清理过期上传临时目录: %d 个 (阈值 %d 小时)", removed, max_age_hours)


def start_hash_reconcile():
    """后台线程做启动维护：清扫过期上传 + 校验码对账，不拖慢启动
    （对账按大小+修改时间跳过没变的文件，重启基本不耗时）"""
    def _maintenance():
        try:
            sweep_stale_uploads()
        except Exception:
            log.exception("上传临时目录清扫失败")
        reconcile_hashes()
        try:
            reconcile_zips()
        except Exception:
            log.exception("zip 对账失败")
    threading.Thread(target=_maintenance, name="startup-maintenance", daemon=True).start()


# === 一次性迁移：旧「files/<用户名>/」并入共享文件库根目录 ===
# 同卷 os.replace 改名，不复制不删用户文件；失败则抛错阻止启动，避免半迁移后文件"消失"
def shared_layout_ready():
    return os.path.isfile(os.path.join(FILES_DIR, SHARED_MARKER))


def legacy_user_dirs():
    if not os.path.isdir(FILES_DIR):
        return []
    return sorted(
        name for name in os.listdir(FILES_DIR)
        if not name.startswith(".") and os.path.isdir(os.path.join(FILES_DIR, name))
    )


def _remove_empty_dirs(path):
    for walk_root, _dirnames, filenames in os.walk(path, topdown=False):
        if filenames:
            continue
        try:
            os.rmdir(walk_root)
        except OSError:
            pass


def _write_shared_marker(summary):
    marker = os.path.join(FILES_DIR, SHARED_MARKER)
    tmp = marker + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, marker)


def migrate_shared_library():
    """把旧布局迁移成共享根目录。已迁移返回 {'skipped': True}。
    返回摘要：{dirs, files, renamed, discarded_uploads, elapsed}；有文件搬不动抛 RuntimeError"""
    root = library_dir()
    if shared_layout_ready():
        log.info("共享文件库已是扁平布局，跳过迁移")
        return {"skipped": True}
    legacy = legacy_user_dirs()
    if not legacy:
        _write_shared_marker({"version": 1, "migrated_at": time.time(),
                              "dirs": 0, "files": 0, "renamed": 0, "discarded_uploads": 0})
        log.info("文件库为空，写入共享布局标记")
        return {"dirs": 0, "files": 0, "renamed": 0, "discarded_uploads": 0, "elapsed": 0.0}

    started = time.monotonic()
    moved = renamed = discarded_uploads = 0
    failures = []
    new_entries = {}   # 自上次落盘以来新增的索引条目

    def flush_index():
        if not new_entries:
            return
        with _hash_lock:
            fresh = read_hashes()
            fresh.update(new_entries)
            write_hashes(fresh)
        new_entries.clear()

    for user in legacy:
        src_root = os.path.join(root, user)
        old_records = {}
        old_hashes_path = os.path.join(src_root, ".hashes.json")
        try:
            with open(old_hashes_path, "r", encoding="utf-8") as f:
                old_records = json.load(f)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            log.warning("迁移时旧哈希记录读取失败，按空处理: %s", old_hashes_path)
            old_records = {}
        if not isinstance(old_records, dict):
            old_records = {}

        # 先收集再搬，避免遍历过程中目录被改
        files = []
        for walk_root, dirnames, filenames in os.walk(src_root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                full = os.path.join(walk_root, name)
                files.append((relpath_from_disk(src_root, full), full))

        legacy_uploads = os.path.join(src_root, UPLOAD_TMP)
        if os.path.isdir(legacy_uploads):
            try:
                count = sum(1 for entry in os.scandir(legacy_uploads) if entry.is_dir())
            except OSError:
                count = 0
            shutil.rmtree(legacy_uploads, ignore_errors=True)
            discarded_uploads += count
            log.info("迁移丢弃未完成上传: user=%s 批次数=%d", user, count)

        for relpath, src in files:
            parent_rel = relpath.rsplit("/", 1)[0] if "/" in relpath else ""
            dst_dir = relpath_to_disk(root, parent_rel) if parent_rel else root
            try:
                os.makedirs(dst_dir, exist_ok=True)
                if not os.path.isdir(dst_dir):
                    raise OSError(f"目标目录不是文件夹: {dst_dir}")
                dst = exclusive_path(dst_dir, relpath.rsplit("/", 1)[-1])
                os.replace(src, dst)
            except OSError as e:
                failures.append((user, relpath, str(e)))
                log.warning("迁移文件失败: user=%s file=%s: %s", user, relpath, e)
                continue
            final_rel = relpath_from_disk(root, dst)
            if final_rel != relpath:
                renamed += 1
            moved += 1
            old = old_records.get(relpath)
            entry = {}
            if isinstance(old, dict):
                if old.get(HASH_ALGO):
                    entry[HASH_ALGO] = old[HASH_ALGO]
                if isinstance(old.get("size"), int):
                    entry["size"] = old["size"]
                if isinstance(old.get("mtime"), (int, float)):
                    entry["mtime"] = old["mtime"]
            entry["uploader"] = user
            new_entries[final_rel] = entry
            log.info("迁移文件: user=%s %s -> %s", user, relpath, final_rel)
            if len(new_entries) >= 50:
                flush_index()

        try:
            os.remove(old_hashes_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("迁移时旧哈希记录删除失败（不影响文件）: %s: %s", old_hashes_path, e)
        _remove_empty_dirs(src_root)
        if os.path.isdir(src_root):
            log.warning("迁移后旧用户目录仍有残留（隐藏文件等），保留原地: %s", src_root)

    flush_index()

    # 旧 zip 产物与登记表整体作废（可重建）
    zroot = zip_root_dir()
    if os.path.isdir(zroot):
        for name in os.listdir(zroot):
            full = os.path.join(zroot, name)
            if os.path.isdir(full):
                shutil.rmtree(full, ignore_errors=True)
            elif name != ZIP_REGISTRY_NAME:
                _safe_unlink(full)
    with _zip_lock:
        _zip_jobs.clear()
        save_zip_registry_locked()

    if failures:
        details = "; ".join(f"{u}/{p}: {e}" for u, p, e in failures[:10])
        raise RuntimeError(
            f"共享文件库迁移失败 {len(failures)} 个文件（已迁移 {moved} 个，未写标记）。{details}"
        )

    elapsed = time.monotonic() - started
    summary = {
        "version": 1, "migrated_at": time.time(), "dirs": len(legacy),
        "files": moved, "renamed": renamed, "discarded_uploads": discarded_uploads,
    }
    _write_shared_marker(summary)
    log.info(
        "共享文件库迁移完成: 旧目录 %d 个, 文件 %d 个, 重名改名 %d 个, 丢弃上传批次 %d, 耗时 %.2fs",
        len(legacy), moved, renamed, discarded_uploads, elapsed
    )
    return {**summary, "elapsed": elapsed}


# === 后台哈希计算 ===
# 服务运行中手动放入/原地替换的文件没有哈希记录。/api/files 每次请求都 listdir，
# 扫到"无有效记录"就顺手入队；worker 串行补算，请求线程永不做整文件读盘
# （hashlib 是 C 扩展、计算时释放 GIL，后台线程与请求线程真并行）。
# /api/file/hash 无记录时返回 computing，前端轮询到算好为止。

_hash_queue = queue.Queue()
_hash_queued = set()                 # relpath 防重复入队
_hash_queued_lock = threading.Lock()

_unknown_uploader_logged = set()     # 无上传人记录的文件只记一次日志
_unknown_uploader_lock = threading.Lock()


def note_unknown_uploader(relpath):
    with _unknown_uploader_lock:
        if relpath in _unknown_uploader_logged:
            return
        _unknown_uploader_logged.add(relpath)
    log.info("文件没有上传人记录（手工放入或历史遗留）: file=%s", relpath)


def enqueue_hash(relpath):
    with _hash_queued_lock:
        if relpath in _hash_queued:
            return
        _hash_queued.add(relpath)
    _hash_queue.put(relpath)


def hash_worker_loop():
    while True:
        relpath = _hash_queue.get()
        try:
            full = relpath_to_disk(FILES_DIR, relpath)
            signature = file_signature(full)
            if signature is None or get_known_hash(relpath) is not None:
                continue             # 文件已消失，或启动对账/别的路径已算好
            started = time.monotonic()
            log.info("后台计算校验码: file=%s size=%s", relpath, human_size(signature[0]))
            digest = hash_file(full)
            record_hash(relpath, digest, signature)
            log.info("后台校验码完成: file=%s %s=%s 耗时=%.2fs",
                     relpath, HASH_ALGO, digest, time.monotonic() - started)
        except Exception:
            log.exception("后台计算校验码失败: %s", relpath)
        finally:
            with _hash_queued_lock:
                _hash_queued.discard(relpath)


threading.Thread(target=hash_worker_loop, name="hash-worker", daemon=True).start()


def human_size(num_bytes):
    """字节数转可读字符串"""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024 or unit == "TB":
            return f"{num_bytes:.2f}{unit}" if unit != "B" else f"{num_bytes}B"
        num_bytes /= 1024


# === 服务端打包 zip ===
# 用户主动发起；单 worker 串行打包（磁盘友好），登记表落 files/.zips/registry.json，
# 进度只在内存里高频更新、状态变化才写盘。五条对账链路见 docs/2026-11-30-spec-directory-zip.md §5.3。
ZIP_ROOT_NAME = ".zips"
ZIP_REGISTRY_NAME = "registry.json"
ZIP_REGISTRY_VERSION = 2         # v1 是按用户分子目录的旧登记表，升级时整体丢弃
ZIP_TTL_SECONDS = 24 * 3600      # 产物保留窗口，与上传临时目录清扫阈值一致
_zip_lock = threading.Lock()
_zip_queue = queue.Queue()
_zip_jobs = {}                   # job_id -> 记录；启动时从 registry.json 恢复


def zip_root_dir():
    return os.path.join(FILES_DIR, ZIP_ROOT_NAME)


def _zip_registry_path():
    return os.path.join(zip_root_dir(), ZIP_REGISTRY_NAME)


def load_zip_registry():
    try:
        with open(_zip_registry_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.warning("zip 登记表读取失败，按空处理: %s", _zip_registry_path())
        return {}
    if not isinstance(data, dict) or data.get("version") != ZIP_REGISTRY_VERSION:
        log.info("zip 登记表版本过旧，丢弃旧记录: %s", _zip_registry_path())
        return {}
    jobs = data.get("jobs")
    return jobs if isinstance(jobs, dict) else {}


def save_zip_registry_locked():
    """原子写登记表；调用方必须持有 _zip_lock"""
    try:
        os.makedirs(zip_root_dir(), exist_ok=True)
        path = _zip_registry_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": ZIP_REGISTRY_VERSION, "jobs": _zip_jobs}, f,
                      ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        log.exception("zip 登记表写入失败: %s", _zip_registry_path())


def _zip_full_path(zip_name):
    return os.path.join(zip_root_dir(), zip_name) if zip_name else None


def _safe_unlink(path):
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        # Windows 下正被下载占用的 zip 删不掉，留给定时清扫重试
        log.debug("zip 文件暂时删不掉，留待清扫: %s", path)


def _zip_summary(job):
    return {
        "job_id": job.get("job_id"),
        "path": job.get("path"),
        "state": job.get("state"),
        "progress": job.get("progress", 0),
        "bytes_done": job.get("bytes_done", 0),
        "bytes_total": job.get("bytes_total", 0),
        "files_done": job.get("files_done", 0),
        "files_total": job.get("files_total", 0),
        "zip_size": job.get("zip_size"),
        "error": job.get("error"),
        "created": job.get("created"),
        "finished": job.get("finished"),
    }


def iter_dir_files(root, relpath):
    """遍历目录内可见文件（跳过点开头文件/目录），产出 (目录内 posix 路径, 完整路径, stat)"""
    base = relpath_to_disk(root, relpath)
    for walk_root, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            full = os.path.join(walk_root, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            yield relpath_from_disk(base, full), full, st


def dir_fingerprint(root, relpath):
    """目录指纹：文件数 + 总字节 + 最大 mtime。打包前后、下载前各算一次做比对"""
    files = total = 0
    max_mtime = 0.0
    for _inner, _full, st in iter_dir_files(root, relpath):
        files += 1
        total += st.st_size
        max_mtime = max(max_mtime, st.st_mtime)
    return {"files": files, "bytes": total, "max_mtime": max_mtime}


def invalidate_zips(changed_relpath):
    """目录内容变化后调用：凡打包范围覆盖该路径（自身或祖先）的已完成 zip 一律失效并删产物"""
    stale = []
    with _zip_lock:
        for job in _zip_jobs.values():
            if job.get("state") != "done":
                continue
            scope = job.get("path") or ""
            if changed_relpath == scope or changed_relpath.startswith(scope + "/"):
                job["state"] = "invalid"
                job["error"] = "目录已更新"
                job["finished"] = job.get("finished") or time.time()
                stale.append(job.get("zip_name"))
        if stale:
            save_zip_registry_locked()
    for name in stale:
        _safe_unlink(_zip_full_path(name))
    if stale:
        log.info("zip 失效: changed=%s 条数=%d", changed_relpath, len(stale))


def _zip_job_fail(job_id, error):
    with _zip_lock:
        job = _zip_jobs.get(job_id)
        if job is None:
            return
        job["state"] = "failed"
        job["error"] = error
        job["finished"] = time.time()
        save_zip_registry_locked()


def _run_zip_job(job_id):
    with _zip_lock:
        job = _zip_jobs.get(job_id)
        if job is None or job.get("state") != "queued":
            return
        requested_by, relpath = job.get("requested_by", "-"), job["path"]
    try:
        root = library_dir()
        target = relpath_to_disk(root, relpath)
        if not os.path.isdir(target):
            _zip_job_fail(job_id, "目录不存在")
            return
        start_fp = dir_fingerprint(root, relpath)
        if start_fp["files"] == 0:
            _zip_job_fail(job_id, "目录是空的，没有可打包的文件")
            return
        free = shutil.disk_usage(FILES_DIR).free
        if free < start_fp["bytes"] * 1.05:
            _zip_job_fail(job_id, f"磁盘剩余空间不足（打包约需 {human_size(start_fp['bytes'])}，可用 {human_size(free)}）")
            return
        with _zip_lock:
            job = _zip_jobs.get(job_id)
            if job is None:
                return
            job.update(state="building", progress=0, bytes_done=0, files_done=0,
                       bytes_total=start_fp["bytes"], files_total=start_fp["files"],
                       fingerprint=start_fp, error=None)
            save_zip_registry_locked()

        os.makedirs(zip_root_dir(), exist_ok=True)
        zip_name = f"{job_id}.zip"
        part_path = _zip_full_path(zip_name + ".part")
        final_path = _zip_full_path(zip_name)
        top = relpath.rsplit("/", 1)[-1]   # zip 内顶层文件夹名，解压即还原
        started = time.monotonic()
        done_bytes = done_files = 0
        with zipfile.ZipFile(part_path, "w", zipfile.ZIP_STORED) as zf:
            for inner, full, st in iter_dir_files(root, relpath):
                zf.write(full, arcname=f"{top}/{inner}")
                done_bytes += st.st_size
                done_files += 1
                with _zip_lock:
                    job = _zip_jobs.get(job_id)
                    if job is None:
                        raise RuntimeError("打包任务已被移除")
                    job["bytes_done"] = done_bytes
                    job["files_done"] = done_files
                    job["progress"] = (round(done_bytes * 100 / start_fp["bytes"], 1)
                                       if start_fp["bytes"] else 100)
        with open(part_path, "rb+") as f:
            os.fsync(f.fileno())
        if dir_fingerprint(root, relpath) != start_fp:
            _safe_unlink(part_path)
            _zip_job_fail(job_id, "打包期间目录发生变化，请重试")
            log.warning("zip 打包期间目录变化，本次作废: requested_by=%s path=%s", requested_by, relpath)
            return
        os.replace(part_path, final_path)
        zip_size = os.path.getsize(final_path)
        with _zip_lock:
            job = _zip_jobs.get(job_id)
            if job is None:
                _safe_unlink(final_path)
                return
            job.update(state="done", progress=100, bytes_done=done_bytes, files_done=done_files,
                       zip_name=zip_name, zip_size=zip_size, fingerprint=start_fp,
                       finished=time.time(), error=None)
            save_zip_registry_locked()
        elapsed = time.monotonic() - started
        log.info("zip 打包完成: requested_by=%s path=%s files=%d size=%s 耗时=%.2fs 均速=%.1fMB/s",
                 requested_by, relpath, done_files, human_size(zip_size), elapsed,
                 done_bytes / 1048576 / elapsed if elapsed > 0 else 0)
    except Exception:
        log.exception("zip 打包失败: job=%s", job_id)
        _safe_unlink(_zip_full_path(f"{job_id}.zip.part"))
        _zip_job_fail(job_id, "打包失败，详情见服务端日志")


def zip_worker_loop():
    while True:
        job_id = _zip_queue.get()
        try:
            _run_zip_job(job_id)
        except Exception:
            log.exception("zip worker 异常: job=%s", job_id)
        finally:
            _zip_queue.task_done()


def reconcile_zips():
    """启动对账：死任务清掉、done 逐条验 zip/目录/指纹，孤儿产物删除。
    整个过程持锁做，避免和启动后新入队的任务互相覆盖"""
    keep = {}
    referenced = set()
    changed = False
    with _zip_lock:
        jobs = load_zip_registry()
        root = library_dir()
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                changed = True
                continue
            state = job.get("state")
            relpath, zip_name = job.get("path"), job.get("zip_name")
            if not relpath or safe_relpath(relpath) is None:
                _safe_unlink(_zip_full_path(zip_name))
                changed = True
                continue
            if state in ("queued", "building"):
                # 进程重启后没人再推进它，按失败清掉；.part 一并删除
                _safe_unlink(_zip_full_path(f"{job_id}.zip.part"))
                changed = True
                continue
            zip_full = _zip_full_path(zip_name)
            target = relpath_to_disk(root, relpath)
            if state == "done":
                if not zip_full or not os.path.isfile(zip_full) or not os.path.isdir(target):
                    job["state"] = "invalid"
                    job["error"] = "zip 或目录已不存在"
                    _safe_unlink(zip_full)
                    changed = True
                elif dir_fingerprint(root, relpath) != job.get("fingerprint"):
                    job["state"] = "invalid"
                    job["error"] = "目录已更新"
                    _safe_unlink(zip_full)
                    changed = True
            elif state == "invalid":
                _safe_unlink(zip_full)
            if job.get("zip_name"):
                referenced.add(job["zip_name"])
            keep[job_id] = job
        zroot = zip_root_dir()
        if os.path.isdir(zroot):
            for name in os.listdir(zroot):
                full = os.path.join(zroot, name)
                if name == ZIP_REGISTRY_NAME:
                    continue
                if os.path.isdir(full):
                    # v1 遗留的按用户子目录，产物可重建，直接清掉
                    shutil.rmtree(full, ignore_errors=True)
                    changed = True
                elif name not in referenced:
                    _safe_unlink(full)
                    changed = True
        _zip_jobs.clear()
        _zip_jobs.update(keep)
        if changed:
            save_zip_registry_locked()
    if changed:
        log.info("zip 对账完成: 保留 %d 条记录", len(keep))


def sweep_zip_artifacts(max_age=ZIP_TTL_SECONDS):
    """定时清扫：过期记录连产物删除；无主文件（含 .part 残留）删除；被占用的下轮再试"""
    now = time.time()
    removed = 0
    with _zip_lock:
        for job_id, job in list(_zip_jobs.items()):
            if job.get("state") in ("queued", "building"):
                continue
            ts = job.get("finished") or job.get("created") or 0
            if now - ts <= max_age:
                continue
            _safe_unlink(_zip_full_path(job.get("zip_name")))
            _zip_jobs.pop(job_id, None)
            removed += 1
        if removed:
            save_zip_registry_locked()
        referenced = set()
        for job in _zip_jobs.values():
            if job.get("zip_name"):
                referenced.add(job["zip_name"])
            referenced.add(f"{job.get('job_id')}.zip.part")
    zroot = zip_root_dir()
    if os.path.isdir(zroot):
        for name in os.listdir(zroot):
            full = os.path.join(zroot, name)
            if name == ZIP_REGISTRY_NAME:
                continue
            if os.path.isdir(full):
                shutil.rmtree(full, ignore_errors=True)
            elif name not in referenced:
                _safe_unlink(full)
    if removed:
        log.info("zip 清扫: 删除过期记录 %d 条", removed)


def zip_maintenance_loop():
    while True:
        time.sleep(3600)
        try:
            sweep_zip_artifacts()
        except Exception:
            log.exception("zip 定时清扫失败")


_zip_jobs.update(load_zip_registry())
threading.Thread(target=zip_worker_loop, name="zip-worker", daemon=True).start()
threading.Thread(target=zip_maintenance_loop, name="zip-maintenance", daemon=True).start()


_LOCAL_ADDRS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
_server_ref = None   # 管理台「重启」要关闭监听；waitress 实例创建后回填


@app.before_request
def _guard_admin_local_only():
    """管理台没有鉴权，只认本机回环地址；其它来源一律 403"""
    path = request.path
    if path == "/admin" or path.startswith("/admin/") or path.startswith("/api/admin"):
        if request.remote_addr not in _LOCAL_ADDRS:
            log.warning("拒绝非本机访问管理台: from=%s %s", request.remote_addr, path)
            if path.startswith("/api/"):
                return jsonify({"success": False, "error": "管理台仅限本机访问"}), 403
            return "<h1>403 Forbidden</h1><p>管理台仅限本机访问</p>", 403
    return None


@app.before_request
def _request_start():
    g.request_start = time.monotonic()


@app.after_request
def _request_end(resp):
    """访问日志：客户端 IP、方法、路径、状态码、响应体大小、耗时、Range"""
    start = getattr(g, "request_start", None)
    elapsed = time.monotonic() - start if start else 0.0
    content_length = resp.headers.get("Content-Length")
    size_text = human_size(int(content_length)) if content_length else "-"
    byte_range = request.headers.get("Range")
    # 页面与静态资源禁缓存（靠 ETag 重校验取 304），防止刷新后拿到旧页面旧 CSS/JS；
    # /api/download* 的 ETag/Last-Modified 是断点续传在用的，不能碰
    if request.path == "/" or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    elif request.path.startswith("/api/") and request.path not in ("/api/download", "/api/download/chunk"):
        resp.headers["Cache-Control"] = "no-store"
    # 分片级请求量大（30GB ≈ 960 条），降为 DEBUG；关键事件（完成/取消/中断）仍为 INFO
    # 管理台的日志轮询与重启探活同样降噪，否则日志里全是它们自己
    _quiet = ("/api/upload/chunk", "/api/download/chunk", "/api/admin/logs",
              "/api/ping", "/api/zip/jobs", "/api/file/hash", "/api/board")
    log_fn = log.debug if request.path in _quiet else log.info
    log_fn(
        "%s %s %s -> %s %s %.2fs%s",
        request.remote_addr,
        request.method,
        request.full_path.rstrip("?"),
        resp.status_code,
        size_text,
        elapsed,
        f" Range={byte_range}" if byte_range else "",
    )
    return resp


@app.errorhandler(Exception)
def _uncaught_error(e):
    """兜底异常处理：记录完整堆栈，HTTP 异常（404/416 等）按原状态码返回"""
    if isinstance(e, HTTPException):
        log.warning("HTTP %s: %s %s", e.code, request.method, request.full_path.rstrip("?"))
        return e
    log.exception("未捕获异常: %s %s", request.method, request.full_path.rstrip("?"))
    return jsonify({"success": False, "error": "服务器内部错误，详情见服务端日志"}), 500


@app.route('/')
def index():
    """主页"""
    return render_template('index.html')


@app.route('/api/session', methods=['POST'])
def session_event():
    """记录进入/自动进入/切换用户：登录本身纯前端，服务端日志需要这条事件"""
    data = request.json or {}
    username = normalize_username(data.get('username', 'default'))
    if username is None:
        return bad_request("用户名不合法")
    mode = data.get('mode') if data.get('mode') in ('enter', 'auto', 'switch') else 'enter'
    device = normalize_device(data.get('device'))
    log.info("用户会话: user=%s mode=%s device=%s from=%s",
             username, mode, device, request.remote_addr)
    return jsonify({"success": True})


@app.route('/api/board', methods=['GET'])
def get_board():
    """共享留言板：任何人登录看到的都是同一块板，只回最近 BOARD_VISIBLE 条"""
    username = normalize_username(request.args.get('username', 'default'))
    if username is None:
        return bad_request("用户名不合法")
    after = request.args.get('after', '')
    after_id = int(after) if after.isdigit() else None
    return jsonify(fetch_board(after_id))


@app.route('/api/board', methods=['POST'])
def post_board():
    """发一条留言（全员可见）"""
    data = request.json or {}
    username = normalize_username(data.get('username', 'default'))
    if username is None:
        return bad_request("用户名不合法")
    text = str(data.get('text') or '').strip()
    if not text:
        return bad_request("留言不能为空")
    if len(text) > BOARD_TEXT_MAX:
        return bad_request(f"留言过长，上限 {BOARD_TEXT_MAX} 字")
    device = normalize_device(data.get('device'))
    message_id = append_message(username, device, text)
    log.info("新留言: user=%s device=%s id=%d 字数=%d", username, device, message_id, len(text))
    return jsonify({"success": True, "id": message_id})


@app.route('/api/board/delete', methods=['POST'])
def delete_board():
    """删除一条留言，只能删自己发的（作者须与请求里的 username 一致）"""
    data = request.json or {}
    username = normalize_username(data.get('username', 'default'))
    message_id = data.get('id')
    if username is None or not isinstance(message_id, int) or message_id < 1:
        return bad_request("参数不合法")
    result = delete_message(message_id, username)
    if result == "missing":
        log.warning("删除留言失败(不存在): user=%s id=%d", username, message_id)
        return jsonify({"success": False, "error": "留言不存在或已被删除"}), 404
    if result == "forbidden":
        log.warning("删除留言被拒(非本人): user=%s id=%d", username, message_id)
        return jsonify({"success": False, "error": "只能删除自己发送的留言"}), 403
    log.info("留言已删除: user=%s id=%d", username, message_id)
    return jsonify({"success": True})


@app.route('/api/file/info', methods=['GET'])
def file_info():
    """获取文件大小与校验码（用于分片下载规划）"""
    username = normalize_username(request.args.get('username', 'default'))
    relpath = request_relpath()
    if username is None or not relpath:
        return bad_request("参数不合法")
    root = library_dir()
    file_path = relpath_to_disk(root, relpath)

    if not os.path.isfile(file_path):
        log.warning("文件信息查询失败(不存在): user=%s file=%s", username, relpath)
        return jsonify({"success": False, "error": "文件不存在"}), 404

    file_size = os.path.getsize(file_path)
    digest = get_known_hash(relpath)
    log.info("文件信息: user=%s file=%s size=%s %s=%s", username, relpath, human_size(file_size), HASH_ALGO, digest or "未记录")
    return jsonify({"success": True, "size": file_size, "path": relpath,
                    "name": relpath.rsplit('/', 1)[-1], HASH_ALGO: digest})


@app.route('/api/file/hash', methods=['GET'])
def file_hash():
    """获取文件校验码；无记录时入队交后台计算并返回 computing，请求线程不整读文件"""
    username = normalize_username(request.args.get('username', 'default'))
    relpath = request_relpath()
    if username is None or not relpath:
        return bad_request("参数不合法")
    root = library_dir()
    file_path = relpath_to_disk(root, relpath)

    if not os.path.isfile(file_path):
        log.warning("校验码查询失败(文件不存在): user=%s file=%s", username, relpath)
        return jsonify({"success": False, "error": "文件不存在"}), 404

    file_size = os.path.getsize(file_path)
    digest = get_known_hash(relpath)
    if digest is None:
        enqueue_hash(relpath)
        log.debug("校验码未就绪，转后台计算: user=%s file=%s size=%s", username, relpath, human_size(file_size))
        return jsonify({"success": True, "path": relpath, "name": relpath.rsplit('/', 1)[-1],
                        "size": file_size, HASH_ALGO: None, "computing": True})
    return jsonify({"success": True, "path": relpath, "name": relpath.rsplit('/', 1)[-1],
                    "size": file_size, HASH_ALGO: digest})


@app.route('/api/upload/chunk', methods=['POST'])
def upload_chunk():
    """接收单个分片，按 index*CHUNK_SIZE 偏移写进同一个 data.bin。
    数据写在锁外（4 路真正并行），只有 meta.json 的读改写被同一 file_id 的锁串行化"""
    try:
        # username/path 走 query（可能含中文，请求头只允许 latin-1）；file_id/index/size 为 ASCII 走头
        username = normalize_username(request.args.get('username', 'default'))
        file_id = request.headers.get('X-File-Id', '')
        chunk_index = request.headers.get('X-Chunk-Index', '0')
        file_size_raw = request.headers.get('X-File-Size', '')
        # 相对路径只进 query，仅用于日志与 meta.json，落盘时才按段拼接
        display_name = request_relpath()

        if username is None or not display_name or not _FILE_ID_RE.match(file_id or ''):
            return bad_request("参数不合法")
        try:
            idx = int(chunk_index)
            file_size = int(file_size_raw)
            if idx < 0 or file_size < 0:
                raise ValueError
        except (TypeError, ValueError):
            return bad_request("chunk_index 或文件大小不合法")
        if file_size > app.config['MAX_CONTENT_LENGTH']:
            return bad_request("文件大小超出上限")
        expected = expected_chunk_size(idx, file_size)
        if expected is None:
            return bad_request("chunk_index 超出文件大小")

        upload_dir = get_upload_dir(file_id)

        # 认领：建 meta / 判重都在锁内；同片重复写直接回 already，不再覆盖一遍
        with upload_lock(file_id):
            meta = read_upload_meta(upload_dir)
            if meta is None:
                meta = {
                    "filename": display_name, "size": file_size, "chunk_size": CHUNK_SIZE,
                    "uploader": username, "received": {}, "started": time.time(),
                }
                write_upload_meta(upload_dir, meta)
                log.info("上传开始: user=%s file=%s file_id=%s size=%s",
                         username, display_name, file_id, human_size(file_size))
            elif meta.get("size") != file_size or meta.get("chunk_size") != CHUNK_SIZE:
                return bad_request("文件大小或分片大小与本次上传记录不一致")
            if (meta.get("received") or {}).get(str(idx)) == expected:
                log.debug("分片已收，跳过写入: user=%s file_id=%s index=%d", username, file_id, idx)
                return jsonify({"success": True, "chunk_index": idx, "already": True})

        written = write_chunk_at(upload_dir, idx, request.stream, expected)
        if written != expected:
            log.warning("分片大小不符(rejected): user=%s file_id=%s index=%d 期望=%d 实收=%d",
                        username, file_id, idx, expected, written)
            return jsonify({"success": False, "error": f"分片大小不符: 期望 {expected}，实收 {written}"}), 400

        with upload_lock(file_id):
            if not os.path.isdir(upload_dir):
                return jsonify({"success": False, "error": "上传已取消"}), 400
            meta = read_upload_meta(upload_dir) or {
                "filename": display_name, "size": file_size, "chunk_size": CHUNK_SIZE,
                "uploader": username, "received": {}, "started": time.time(),
            }
            meta.setdefault("received", {})[str(idx)] = written
            meta["updated"] = time.time()
            write_upload_meta(upload_dir, meta)

        log.debug("分片完成: user=%s file_id=%s index=%d bytes=%s",
                  username, file_id, idx, human_size(written))
        return jsonify({"success": True, "chunk_index": idx})
    except Exception:
        log.exception("分片上传失败: %s", request.full_path.rstrip("?"))
        return jsonify({"success": False, "error": "分片写入失败，详情见服务端日志"})


@app.route('/api/upload/merge', methods=['POST'])
def upload_merge():
    """校验齐全后把临时文件放到最终路径：同名同大小且客户端修改时间一致 → 跳过，
    否则覆盖同名文件（不再追加时间戳改名）"""
    try:
        started = time.monotonic()
        data = request.json
        username = normalize_username(data.get('username', 'default'))
        file_id = data.get('file_id', '')
        relpath = safe_relpath(data.get('path') or data.get('filename') or '')

        if username is None or not relpath or not _FILE_ID_RE.match(file_id or ''):
            return bad_request("参数不合法")
        total_chunks = data.get('total_chunks')
        # 上限 4096：30GB/32MB 分片只有 960 片；无上限时 list(range(total_chunks)) 会被恶意大值撑爆内存
        if not isinstance(total_chunks, int) or not (1 <= total_chunks <= 4096):
            return bad_request("total_chunks 缺失或超出范围")
        src_mtime = data.get('src_mtime')
        if isinstance(src_mtime, (int, float)) and not isinstance(src_mtime, bool) and src_mtime >= 0:
            src_mtime = float(src_mtime)
        else:
            src_mtime = None

        log.info("开始完成上传: user=%s file=%s file_id=%s", username, relpath, file_id)
        root = library_dir()
        try:
            final_relpath, skipped, overwritten = finalize_upload(
                username, file_id, relpath, total_chunks, src_mtime)
        except ValueError as e:
            cleanup_upload(file_id)
            log.warning("完成上传被拒(分片不齐): user=%s file=%s file_id=%s: %s",
                        username, relpath, file_id, e)
            return bad_request(str(e))
        if skipped:
            log.info("跳过相同文件: user=%s file=%s", username, final_relpath)
            return jsonify({"success": True, "path": final_relpath, "skipped": True})
        final_size = os.path.getsize(relpath_to_disk(root, final_relpath))
        enqueue_hash(final_relpath)   # 哈希转后台算，不占这次上传的等待时间
        invalidate_zips(final_relpath)   # 目录内容变了，已有 zip 失效
        log.info(
            "上传完成: uploader=%s file=%s size=%s 覆盖=%s 耗时=%.2fs (校验码转后台计算)",
            username, final_relpath, human_size(final_size), overwritten, time.monotonic() - started
        )
        return jsonify({"success": True, "path": final_relpath, "filename": final_relpath.rsplit('/', 1)[-1],
                        "overwritten": overwritten,
                        HASH_ALGO: None, "hash_pending": True})
    except Exception:
        log.exception("完成上传失败: %s", request.full_path.rstrip("?"))
        return jsonify({"success": False, "error": "完成上传失败，详情见服务端日志"})


@app.route('/api/upload/status', methods=['GET'])
def upload_status():
    """断点续传：返回 meta.json 里已收的分片（前端核对大小后只补缺的）"""
    username = normalize_username(request.args.get('username', 'default'))
    file_id = request.args.get('file_id', '')
    if username is None or not _FILE_ID_RE.match(file_id or ''):
        return bad_request("参数不合法")
    meta = read_upload_meta(upload_dir_path(file_id)) or {}
    received = []
    for key, size in (meta.get("received") or {}).items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(size, int) and size >= 0:
            received.append({"index": idx, "size": size})
    received.sort(key=lambda x: x["index"])
    return jsonify({
        "success": True, "received": received,
        "size": meta.get("size"), "chunk_size": meta.get("chunk_size"),
    })


@app.route('/api/upload/abort', methods=['POST'])
def upload_abort():
    """取消上传：丢弃该 file_id 的临时目录（前端取消按钮调用）"""
    try:
        data = request.json
        username = normalize_username(data.get('username', 'default'))
        file_id = data.get('file_id', '')
        if username is None or not _FILE_ID_RE.match(file_id or ''):
            return bad_request("参数不合法")
        meta = read_upload_meta(upload_dir_path(file_id)) or {}
        cleanup_upload(file_id)
        log.info("上传已取消，清理临时目录: user=%s file=%s file_id=%s",
                 username, meta.get("filename", "?"), file_id)
        return jsonify({"success": True})
    except Exception:
        log.exception("取消上传清理失败: %s", request.full_path.rstrip("?"))
        return jsonify({"success": False, "error": "清理失败"}), 500


@app.route('/api/download/chunk', methods=['GET'])
def download_chunk():
    """支持 Range 的分片下载"""
    username = normalize_username(request.args.get('username', 'default'))
    relpath = request_relpath()
    if username is None or not relpath:
        return bad_request("参数不合法")
    token = download_token()
    root = library_dir()
    file_path = relpath_to_disk(root, relpath)

    if not os.path.isfile(file_path):
        log.warning("下载失败(文件不存在): user=%s file=%s token=%s from=%s",
                    username, relpath, token, request.remote_addr)
        return jsonify({"error": "文件不存在"}), 404

    file_size = os.path.getsize(file_path)
    range_header = request.headers.get('Range', None)

    if not range_header:
        # 无 Range 头则返回整个文件（兜底）
        log.info("整文件下载: user=%s file=%s size=%s token=%s from=%s",
                 username, relpath, human_size(file_size), token, request.remote_addr)
        resp = send_file(
            file_path,
            as_attachment=True,
            download_name=os.path.basename(file_path),
            mimetype='application/octet-stream'
        )
        resp.headers['Accept-Ranges'] = 'bytes'
        return resp

    # 解析 Range: bytes=start-end；支持 bytes=-N 后缀语义（取末 N 字节），非法一律 416
    spec = range_header.strip()
    if not spec.startswith("bytes="):
        return Response(status=416)
    try:
        first, _, last = spec[6:].partition("-")
        first, last = first.strip(), last.strip()
        if first == "" and last == "":
            raise ValueError
        if first == "":
            suffix = int(last)
            if suffix <= 0:
                raise ValueError
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(first)
            end = int(last) if last else file_size - 1
    except ValueError:
        return Response(status=416)

    if start < 0 or start >= file_size or start > end:
        log.warning(
            "下载越界(416): user=%s file=%s size=%s Range=%s token=%s from=%s",
            username, relpath, human_size(file_size), range_header, token, request.remote_addr
        )
        return Response(status=416)

    end = min(end, file_size - 1)
    length = end - start + 1

    # 生成器在请求上下文之外执行，先把日志需要的字段取出来
    client_ip = request.remote_addr
    key = _dl_begin(token, username, relpath, file_size, client_ip,
                    getattr(g, "request_start", None) or time.monotonic())

    # 流式发送指定范围，使用大缓冲区
    def generate():
        sent = 0
        started_at = time.monotonic()
        try:
            with open(file_path, 'rb') as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(DOWNLOAD_READ_CHUNK, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    sent += len(chunk)
                    yield chunk
        finally:
            elapsed = time.monotonic() - started_at
            if sent < length:
                # 客户端提前断开（关页面/内存不足导致中止）会在这里暴露出来
                log.warning(
                    "下载中断: user=%s file=%s start=%d 已发送=%s/期望=%s token=%s from=%s",
                    username, relpath, start, human_size(sent), human_size(length), token, client_ip
                )
            else:
                # after_request 记不到响应体耗时（0.0x s），真吞吐在这里记
                log.info(
                    "分片下载完成: user=%s file=%s start=%d 已发送=%s 耗时=%.2fs 均速=%.1fMB/s token=%s from=%s",
                    username, relpath, start, human_size(sent), elapsed,
                    sent / 1048576 / elapsed if elapsed > 0 else 0, token, client_ip
                )
                _dl_finish(key, start, end)

    resp = Response(generate(), status=206, mimetype='application/octet-stream')
    resp.headers['Content-Range'] = f'bytes {start}-{end}/{file_size}'
    resp.headers['Content-Length'] = str(length)
    resp.headers['Accept-Ranges'] = 'bytes'
    # RFC 5987：中文等非 ASCII 文件名需百分号编码进 filename*，否则 HTTP 头用 latin-1 编码会崩
    basename = os.path.basename(file_path)
    ascii_fallback = basename.encode("ascii", "ignore").decode("ascii") or "download"
    resp.headers['Content-Disposition'] = (
        f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(basename)}"
    )
    return resp


@app.route('/api/disk', methods=['GET'])
def disk_info():
    """查询存储盘剩余空间（前端上传前预检用，无路径参数）"""
    try:
        usage = shutil.disk_usage(FILES_DIR)
    except OSError:
        log.exception("查询磁盘空间失败")
        return jsonify({"success": False, "error": "查询磁盘空间失败"}), 500
    return jsonify({"success": True, "free": usage.free, "total": usage.total})


@app.route('/api/server-addr', methods=['GET'])
def server_addr():
    """返回服务器局域网 IP，供前端拼"发给别人"的下载命令（页面用 localhost 打开时替换主机名）"""
    ip = get_primary_lan_ip()
    if not ip:
        lan_ips = get_lan_ips()
        ip = lan_ips[0] if lan_ips else None
    return jsonify({"ip": ip})


@app.route('/api/files', methods=['GET'])
def list_files():
    """获取用户的文件列表（递归含子目录，排除点开头的临时/隐藏项）"""
    username = normalize_username(request.args.get('username', 'default'))
    if username is None:
        return bad_request("用户名不合法")
    root = library_dir()
    records = read_hashes()
    result = []
    for walk_root, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for name in sorted(filenames):
            if name.startswith('.'):
                continue
            full = os.path.join(walk_root, name)
            relpath = relpath_from_disk(root, full)
            signature = file_signature(full)
            record = records.get(relpath)
            digest = known_hash(record, signature)
            uploader = record.get("uploader") if isinstance(record, dict) else None
            if uploader is None:
                note_unknown_uploader(relpath)
            if digest is None:
                enqueue_hash(relpath)   # 搭遍历的便车，交给后台 worker 补算
            result.append({
                "path": relpath,
                "name": name,
                "size": signature[0] if signature else 0,
                "mtime": signature[1] if signature else 0,
                "uploader": uploader,
                "src_mtime": record.get("src_mtime") if isinstance(record, dict) else None,
                HASH_ALGO: digest,
            })
    result.sort(key=lambda x: x["path"])
    return jsonify({"files": result})


@app.route('/api/download', methods=['GET'])
def download_file():
    """下载文件（>1GB 交给浏览器下载管理器；每次请求都记 ip / 用户名 / token）"""
    username = normalize_username(request.args.get('username', 'default'))
    relpath = request_relpath()
    if username is None or not relpath:
        return bad_request("参数不合法")
    token = download_token()
    root = library_dir()
    file_path = relpath_to_disk(root, relpath)
    if not os.path.isfile(file_path):
        log.warning("下载失败(文件不存在): user=%s file=%s token=%s from=%s",
                    username, relpath, token, request.remote_addr)
        return jsonify({"error": "文件不存在"}), 404
    log.info("整文件下载(浏览器): user=%s uploader=%s file=%s size=%s token=%s from=%s",
             username, get_uploader(relpath) or "-", relpath,
             human_size(os.path.getsize(file_path)), token, request.remote_addr)
    return send_from_directory(os.path.dirname(file_path), os.path.basename(file_path), as_attachment=True)


@app.route('/api/delete', methods=['POST'])
def delete_file():
    """删除文件或目录（目录递归删除）"""
    try:
        data = request.json
        username = normalize_username(data.get('username', 'default'))
        relpath = safe_relpath(data.get('path') or data.get('filename') or '')
        if username is None or not relpath:
            return bad_request("参数不合法")

        root = library_dir()
        target = relpath_to_disk(root, relpath)
        records = read_hashes()

        def _uploaders_under(prefix):
            names = {
                rec.get("uploader") for key, rec in records.items()
                if isinstance(rec, dict) and rec.get("uploader")
                and (key == prefix or key.startswith(prefix + "/"))
            }
            return ",".join(sorted(names)) if names else "-"

        if os.path.isdir(target):
            count = sum(len(files) for _root, _dirs, files in os.walk(target))
            uploaders = _uploaders_under(relpath)
            failed = []

            def _on_error(_func, path, _exc):
                failed.append(os.path.relpath(path, root))

            # 哈希线程/杀毒软件可能正握着文件（Windows 删不掉），短重试等句柄松手
            for _attempt in range(5):
                failed = []
                shutil.rmtree(target, onexc=_on_error)
                if not failed:
                    break
                time.sleep(0.2)
            if failed:
                log.warning("删除目录部分失败: by=%s path=%s 失败条目=%s", username, relpath, failed[:10])
                return jsonify({"success": False, "error": "有文件正在使用或权限不足", "failed": failed})
            drop_hashes_under(relpath)
            prune_empty_parents(root, relpath)
            invalidate_zips(relpath)
            log.info("删除目录: by=%s uploaders=%s path=%s files=%d", username, uploaders, relpath, count)
            return jsonify({"success": True, "deleted_files": count})

        if os.path.isfile(target):
            uploader = _uploaders_under(relpath)
            removed = False
            for _attempt in range(5):
                try:
                    os.remove(target)
                    removed = True
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    time.sleep(0.2)   # 哈希线程刚打开该文件时等它读完
            if not removed and os.path.exists(target):
                log.warning("删除文件失败(仍被占用): by=%s file=%s", username, relpath)
                return jsonify({"success": False, "error": "文件正在使用，请稍后再试"}), 409
            drop_hash(relpath)
            prune_empty_parents(root, relpath)
            invalidate_zips(relpath)
            log.info("删除文件: by=%s uploader=%s file=%s", username, uploader, relpath)
            return jsonify({"success": True})

        log.warning("删除失败(不存在): by=%s file=%s", username, relpath)
        return jsonify({"success": False, "error": "文件不存在"})
    except Exception:
        log.exception("删除文件异常: %s", request.full_path.rstrip("?"))
        return jsonify({"success": False, "error": "删除失败，详情见服务端日志"})


@app.route('/api/zip/build', methods=['POST'])
def zip_build():
    """用户主动发起目录打包：已有有效 zip 直接复用，打包中返回当前任务"""
    try:
        data = request.json or {}
        username = normalize_username(data.get('username', 'default'))
        relpath = safe_relpath(data.get('path') or '')
        if username is None or not relpath:
            return bad_request("参数不合法")
        root = library_dir()
        if not os.path.isdir(relpath_to_disk(root, relpath)):
            return jsonify({"success": False, "error": "目录不存在"}), 404
        fp = dir_fingerprint(root, relpath)
        if fp["files"] == 0:
            return bad_request("目录是空的，没有可打包的文件")
        free = shutil.disk_usage(FILES_DIR).free
        if free < fp["bytes"] * 1.05:
            return jsonify({
                "success": False,
                "error": f"磁盘剩余空间不足（打包约需 {human_size(fp['bytes'])}，当前可用 {human_size(free)}）",
            }), 400

        with _zip_lock:
            same = [j for j in _zip_jobs.values() if j.get("path") == relpath]
            for job in same:
                if job.get("state") in ("queued", "building"):
                    return jsonify({"success": True, "job": _zip_summary(job)})
                if job.get("state") == "done" and job.get("fingerprint") == fp:
                    return jsonify({"success": True, "job": _zip_summary(job)})
                if job.get("state") == "done":
                    job["state"] = "invalid"
                    job["error"] = "目录已更新"
            # 同一目录只留一条记录：旧任务（含失效/失败）连同产物一起清掉
            for job in same:
                _safe_unlink(_zip_full_path(job.get("zip_name")))
                _zip_jobs.pop(job.get("job_id"), None)
            job_id = uuid.uuid4().hex[:12]
            job = {
                "job_id": job_id, "requested_by": username, "path": relpath,
                "state": "queued", "progress": 0, "bytes_done": 0,
                "bytes_total": fp["bytes"], "files_done": 0, "files_total": fp["files"],
                "zip_name": None, "zip_size": None, "fingerprint": fp,
                "created": time.time(), "finished": None, "error": None,
            }
            _zip_jobs[job_id] = job
            save_zip_registry_locked()
            summary = _zip_summary(job)
        _zip_queue.put(job_id)
        log.info("zip 打包入队: requested_by=%s path=%s files=%d bytes=%s",
                 username, relpath, fp["files"], human_size(fp["bytes"]))
        return jsonify({"success": True, "job": summary})
    except Exception:
        log.exception("zip 打包请求失败: %s", request.full_path.rstrip("?"))
        return jsonify({"success": False, "error": "打包请求失败，详情见服务端日志"}), 500


@app.route('/api/zip/jobs', methods=['GET'])
def zip_jobs():
    """全部 zip 任务状态（共享文件库，所有浏览器看到同一份）"""
    username = normalize_username(request.args.get('username', 'default'))
    if username is None:
        return bad_request("用户名不合法")
    with _zip_lock:
        rows = [_zip_summary(j) for j in _zip_jobs.values()]
    rows.sort(key=lambda r: r.get("created") or 0)
    return jsonify({"jobs": rows})


@app.route('/api/zip/download', methods=['GET'])
def zip_download():
    """下载已完成的目录 zip；下载前重算指纹，过期即失效并拒绝"""
    username = normalize_username(request.args.get('username', 'default'))
    relpath = safe_relpath(request.args.get('path') or '')
    if username is None or not relpath:
        return bad_request("参数不合法")
    token = download_token()
    root = library_dir()
    with _zip_lock:
        candidates = [j for j in _zip_jobs.values()
                      if j.get("path") == relpath and j.get("state") in ("done", "invalid")]
        job = max(candidates, key=lambda j: j.get("created") or 0) if candidates else None
    if not job:
        return jsonify({"error": "没有可下载的 zip，请先打包"}), 404
    zip_full = _zip_full_path(job.get("zip_name"))
    target = relpath_to_disk(root, relpath)
    fp = dir_fingerprint(root, relpath) if os.path.isdir(target) else None
    if (job.get("state") != "done" or not zip_full or not os.path.isfile(zip_full)
            or fp is None or fp != job.get("fingerprint")):
        with _zip_lock:
            if job.get("state") == "done":
                job["state"] = "invalid"
                job["error"] = "目录已更新"
                save_zip_registry_locked()
        _safe_unlink(zip_full)
        log.warning("zip 下载被拒(已失效): by=%s path=%s token=%s from=%s",
                    username, relpath, token, request.remote_addr)
        return jsonify({"error": "目录已更新，请重新打包"}), 409
    zip_size = os.path.getsize(zip_full)
    log.info("整目录 zip 下载: by=%s path=%s size=%s token=%s from=%s",
             username, relpath, human_size(zip_size), token, request.remote_addr)
    return send_file(zip_full, as_attachment=True,
                     download_name=relpath.rsplit('/', 1)[-1] + ".zip",
                     mimetype="application/zip")


try:
    init_board()
except Exception:
    log.exception("留言板初始化失败（建表），留言接口将不可用")


# ============================== 管理台 ==============================
# 全部接口只对本机开放（见 _guard_admin_local_only）；无鉴权，这是唯一的安全边界

@app.route('/admin')
def admin_page():
    return render_template('admin.html')


@app.route('/api/ping')
def api_ping():
    """存活探测：管理台重启后轮询；将来单实例判断也复用它"""
    return jsonify({"ok": True, "app": "QuickFilesSharing"})


@app.route('/api/admin/config', methods=['GET'])
def admin_get_config():
    return jsonify({
        "files_dir": os.path.abspath(FILES_DIR),
        "default_files_dir": os.path.abspath(DEFAULT_FILES_DIR),
        "app_dir": APP_DIR,
        "config_file": CONFIG_FILE,
        "config_exists": os.path.isfile(CONFIG_FILE),
        "native_pick": os.name == "nt",
    })


@app.route('/api/admin/config', methods=['POST'])
def admin_set_config():
    data = request.get_json(silent=True) or {}
    raw = data.get("files_dir")
    if not isinstance(raw, str) or not raw.strip():
        return bad_request("请填写目录")
    path = os.path.normpath(raw.strip())
    if not os.path.isabs(path):
        return bad_request("必须是绝对路径")
    if not os.path.isdir(path):
        return bad_request("目录不存在")
    # 所选目录只当"上级目录"：内容统一放进它下面的 qfs 子目录，不散在用户目录里；
    # 配置里存的就是所选目录本身，qfs/ 由启动时自动建（选的本身是 qfs 目录就直接用它）
    target = _storage_root_for(path)
    reason = _files_dir_reject_reason(target)
    if reason:
        return bad_request(reason)
    try:
        os.makedirs(target, exist_ok=True)
    except OSError:
        log.exception("存储目录创建失败: %s", target)
        return bad_request("无法创建 qfs 子目录，请换一个目录")
    probe = os.path.join(target, f".qfs-write-test-{os.getpid()}")
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
    except OSError:
        log.exception("存储目录写入测试失败: %s", target)
        return bad_request("该目录不可写，请换一个")
    if os.path.normcase(target) == os.path.normcase(os.path.abspath(FILES_DIR)):
        return jsonify({"ok": True, "need_restart": False, "files_dir": target})
    save_files_dir(path)
    log.info("存储目录已改为: %s（所选目录 %s，内容固定放在其下 qfs；重启生效，原目录 %s）",
             target, path, os.path.abspath(FILES_DIR))
    return jsonify({"ok": True, "need_restart": True, "files_dir": target})


@app.route('/api/admin/fs')
def admin_fs():
    """服务端目录浏览器：只列目录，不列文件；仅本机可达"""
    raw = (request.args.get("path") or "").strip()
    if not raw:
        if os.name == "nt":
            entries = [
                {"name": f"{letter}:\\", "path": f"{letter}:\\"}
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                if os.path.exists(f"{letter}:\\")
            ]
        else:
            entries = [{"name": "/", "path": "/"}]
        return jsonify({"path": None, "parent": None, "entries": entries})
    if not os.path.isabs(raw):
        return bad_request("必须是绝对路径")
    path = os.path.normpath(raw)
    if not os.path.isdir(path):
        return bad_request("目录不存在或不可访问")
    entries = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_dir():
                        entries.append({"name": entry.name, "path": os.path.join(path, entry.name)})
                except OSError:
                    continue
    except OSError:
        return bad_request("无法读取该目录（权限不足）")
    entries.sort(key=lambda e: e["name"].lower())
    parent = os.path.dirname(path)
    if os.path.normcase(parent) == os.path.normcase(path):
        parent = ""   # 盘符根：上级回到盘符列表
    return jsonify({"path": path, "parent": parent, "entries": entries})


_pick_dialog_lock = threading.Lock()


def _native_folder_dialog():
    """弹 Windows 原生「选择文件夹」框（IFileOpenDialog + FOS_PICKFOLDERS）。
    必须在自己的 STA 线程里调用：文件对话框是单元线程 COM 对象，fetch 请求线程的
    COM 初始化状态不可控。返回绝对路径；用户取消返回 None。仅 Windows 下可调。"""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def guid(text):
        a, b, c, d, e = text.split("-")
        tail = bytes.fromhex(d + e)
        return GUID(int(a, 16), int(b, 16), int(c, 16), (ctypes.c_ubyte * 8)(*tail))

    def vcall(iface, index, restype, argtypes, *args):
        vtable = ctypes.cast(iface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])(iface, *args)

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = wintypes.HWND

    hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    if hr not in (0, 1):
        raise OSError(f"CoInitializeEx 失败: 0x{hr & 0xFFFFFFFF:08X}")
    try:
        dialog = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")), None, 1,
            ctypes.byref(guid("d57c7288-d4ad-4768-be02-9d969532d960")), ctypes.byref(dialog),
        )
        if hr != 0:
            raise OSError(f"CoCreateInstance 失败: 0x{hr & 0xFFFFFFFF:08X}")
        try:
            vcall(dialog, 9, ctypes.c_long, [ctypes.c_uint32], 0x20 | 0x40 | 0x800)
            hr = vcall(dialog, 3, ctypes.c_long, [wintypes.HWND],
                       wintypes.HWND(user32.GetForegroundWindow()))
            if (hr & 0xFFFFFFFF) == 0x800704C7:  # ERROR_CANCELLED
                return None
            if hr != 0:
                raise OSError(f"IFileDialog::Show 失败: 0x{hr & 0xFFFFFFFF:08X}")
            item = ctypes.c_void_p()
            hr = vcall(dialog, 20, ctypes.c_long,
                       [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(item))
            if hr != 0:
                raise OSError(f"IFileDialog::GetResult 失败: 0x{hr & 0xFFFFFFFF:08X}")
            try:
                buf = ctypes.c_wchar_p()
                hr = vcall(item, 5, ctypes.c_long,
                           [ctypes.c_uint32, ctypes.POINTER(ctypes.c_wchar_p)],
                           0x80058000, ctypes.byref(buf))  # SIGDN_FILESYSPATH
                if hr != 0:
                    raise OSError(f"IShellItem::GetDisplayName 失败: 0x{hr & 0xFFFFFFFF:08X}")
                try:
                    return buf.value
                finally:
                    ole32.CoTaskMemFree(buf)
            finally:
                vcall(item, 2, ctypes.c_ulong, [])
        finally:
            vcall(dialog, 2, ctypes.c_ulong, [])
    finally:
        ole32.CoUninitialize()


@app.route('/api/admin/pick-dir', methods=['POST'])
def admin_pick_dir():
    """系统原生文件夹选择框；管理台仅本机可达，框就弹在用户自己的桌面上"""
    if os.name != "nt":
        return bad_request("原生目录选择仅在 Windows 下可用，请用下方目录列表选择")
    if not _pick_dialog_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "已有一个选择框打开，请先完成它"}), 409
    result = {}
    done = threading.Event()

    def _run():
        try:
            result["path"] = _native_folder_dialog()
        except Exception:
            log.exception("原生目录选择框打开失败")
            result["error"] = "无法打开系统选择框，请用下方目录列表选择"
        finally:
            done.set()
            _pick_dialog_lock.release()

    try:
        threading.Thread(target=_run, name="admin-pick-dir", daemon=True).start()
    except Exception:
        _pick_dialog_lock.release()
        raise
    done.wait()
    if "error" in result:
        return jsonify({"ok": False, "error": result["error"]}), 500
    path = result.get("path")
    log.info("管理台原生目录选择：%s", path or "（取消）")
    return jsonify({"ok": True, "path": path})


def _library_usage():
    """文件库可见文件的数量、总字节、未完成上传批次数，以及按上传人的统计"""
    records = read_hashes()
    count = size = 0
    by_name = {}
    for walk_root, dirnames, filenames in os.walk(FILES_DIR):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            full = os.path.join(walk_root, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            count += 1
            size += st.st_size
            record = records.get(relpath_from_disk(FILES_DIR, full))
            who = record.get("uploader") if isinstance(record, dict) else None
            key = who or "—"
            item = by_name.setdefault(key, {"name": key, "file_count": 0, "size": 0})
            item["file_count"] += 1
            item["size"] += st.st_size
    pending = 0
    try:
        with os.scandir(os.path.join(FILES_DIR, UPLOAD_TMP)) as it:
            pending = sum(1 for entry in it if entry.is_dir())
    except OSError:
        pass
    uploaders = sorted(by_name.values(), key=lambda u: (-u["size"], u["name"]))
    return count, size, pending, uploaders


@app.route('/api/admin/library')
def admin_library():
    count, size, pending, uploaders = _library_usage()
    log.info("管理台读取文件库概览: files=%d size=%s pending=%d uploaders=%d",
             count, human_size(size), pending, len(uploaders))
    return jsonify({
        "files": count,
        "size": size,
        "pending_uploads": pending,
        "uploaders": uploaders,
        "files_dir": os.path.abspath(FILES_DIR),
    })


LOG_TAIL_BYTES = 256 * 1024   # 日志只看尾部，不整读


@app.route('/api/admin/logs')
def admin_logs():
    try:
        tail = int(request.args.get("tail", "200"))
    except ValueError:
        tail = 200
    tail = max(1, min(tail, 2000))
    if not os.path.isfile(LOG_FILE):
        return jsonify({"lines": [], "missing": True, "size": 0, "mtime": 0})
    try:
        size = os.path.getsize(LOG_FILE)
        mtime = os.path.getmtime(LOG_FILE)
        with open(LOG_FILE, "rb") as f:
            start = max(0, size - LOG_TAIL_BYTES)
            f.seek(start)
            data = f.read()
    except OSError:
        log.exception("读取日志文件失败: %s", LOG_FILE)
        return jsonify({"lines": [], "missing": True, "size": 0, "mtime": 0})
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]   # 丢掉被截断的首行
    return jsonify({"lines": lines[-tail:], "missing": False, "size": size, "mtime": mtime})


@app.route('/api/admin/restart', methods=['POST'])
def admin_restart():
    """先回执，再由后台线程关监听、起新进程、退出旧进程"""
    if "gunicorn" in sys.modules:
        return jsonify({"success": False, "error": "当前由 gunicorn 托管，请在服务管理器里重启"}), 409
    if _server_ref is None:
        return jsonify({"success": False, "error": "当前不是 waitress 生产模式，请手动重新运行程序"}), 409

    def _restart():
        time.sleep(0.5)   # 让 HTTP 响应先发完
        args = (
            [sys.executable]
            if getattr(sys, "frozen", False)
            else [sys.executable, os.path.abspath(__file__)]
        )
        env = dict(os.environ, QFS_NO_BROWSER="1", QFS_RESTART="1")
        try:
            if _server_ref is not None:
                _server_ref.close()
            subprocess.Popen(args, cwd=APP_DIR, env=env, close_fds=True)
        except Exception:
            log.exception("重启失败：新进程未能启动，请手动重新打开程序")
        else:
            log.info("管理台触发重启，旧进程退出")
        os._exit(0)

    threading.Thread(target=_restart, name="admin-restart", daemon=True).start()
    return jsonify({"ok": True})


def check_port_in_use(port, timeout=1.0):
    """探测端口是否已有服务在听。waitress 在 Windows 上允许双绑同一端口
    （SO_REUSEADDR 语义），旧实例还在跑时新代码不会生效，启动前先拦下"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def get_lan_ips():
    """枚举本机所有 IPv4（排除回环）。虚拟网卡多时 gethostbyname 只给一个，可能打错"""
    import socket
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    return sorted(ips)


def get_primary_lan_ip():
    """UDP connect 探测默认路由出口 IP（不实际发包），通常就是真正的局域网 IP"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def open_browser_when_ready(url):
    """延迟 1 秒在服务器本机打开浏览器（等监听就绪），失败静默"""
    if os.environ.get("QFS_NO_BROWSER") == "1":
        log.info("已跳过自动打开浏览器: %s", url)
        return
    def _open():
        try:
            webbrowser.open(url)
        except Exception:
            pass
    t = threading.Timer(1.0, _open)
    t.daemon = True
    t.start()


def browser_start_url():
    """打包后双击先进管理台（主机要配目录）；开发态仍进主站"""
    if getattr(sys, "frozen", False):
        return "http://localhost:5000/admin"
    return "http://localhost:5000"


def run_dev_server(ip):
    """开发服务器 (Werkzeug) — 仅限本地测试"""
    log.warning("使用开发服务器 (Werkzeug)，仅适合本地测试")
    print("  [警告] 当前使用开发服务器 (Werkzeug)，仅适合本地测试！")
    print("  生产环境请使用:")
    print("    Linux:   gunicorn -c gunicorn.conf.py http_messages_share:app")
    print("=" * 60)
    open_browser_when_ready(browser_start_url())
    app.run(debug=False, host='0.0.0.0', port=5000)


def run_prod_server(ip):
    """生产服务器 — 自动选择平台适配的 WSGI 服务器"""
    import platform
    import socket as sock_mod

    system = platform.system()

    if system == "Windows":
        try:
            from waitress.server import create_server

            print(f"  [Waitress] Windows 生产服务器")
            print(f"  最大请求体: 30GB")
            print(f"  线程数: 8")
            print(f"  Socket 收发缓冲: {SOCKET_SEND_BUF // (1024*1024)}MB")
            print(f"  分片大小(上传): {CHUNK_SIZE // (1024*1024)}MB")
            print("=" * 60)

            server = create_server(
                app,
                host='0.0.0.0',
                port=5000,
                threads=8,
                max_request_body_size=30 * 1024 * 1024 * 1024,
                channel_timeout=7200,
                cleanup_interval=60,
                # 调大 socket 收发缓冲以跑满带宽
                recv_bytes=SOCKET_RECV_BUF,
                send_bytes=WAITRESS_FLUSH_BYTES,
                # 压低未发送缓冲上限：默认 16MB 时应用线程能先把整片数据塞进内存，
                # 计时变成"内存拷贝速度"，客户端实际还在慢速接收（见 outbuf_high_watermark 默认值）
                outbuf_high_watermark=OUTBUF_HIGH_WATERMARK,
            )
            global _server_ref
            _server_ref = server

            # 设置 socket 选项：增大缓冲 + 禁用 Nagle
            # create_server 单 socket 时返回 TcpWSGIServer（有 .socket），
            # 多 socket 时返回 MultiSocketServer（无 .socket，底层 socket 在 .map 中），需兼容两者
            primary_sock = getattr(server, "socket", None)
            if primary_sock is not None:
                listen_sockets = [primary_sock]
            else:
                server_map = getattr(server, "map", None) or {}
                listen_sockets = [getattr(s, "socket", None) for s in server_map.values()]
            for sock in listen_sockets:
                if sock is None:
                    continue
                sock.setsockopt(sock_mod.SOL_SOCKET, sock_mod.SO_SNDBUF, SOCKET_SEND_BUF)
                sock.setsockopt(sock_mod.SOL_SOCKET, sock_mod.SO_RCVBUF, SOCKET_RECV_BUF)
                sock.setsockopt(sock_mod.IPPROTO_TCP, sock_mod.TCP_NODELAY, 1)
                try:
                    sock.setsockopt(sock_mod.IPPROTO_TCP, 12, 1)  # TCP_QUICKACK (Linux)
                except OSError:
                    pass

            print("  [Waitress] 正在监听 http://0.0.0.0:5000 ...")
            log.info("Waitress 启动: 0.0.0.0:5000 threads=8 存储目录=%s", os.path.abspath(FILES_DIR))
            open_browser_when_ready(browser_start_url())
            server.run()
        except ImportError:
            print("  [错误] 未安装 waitress，请执行: pip install waitress")
            print("  回退到开发服务器...")
            run_dev_server(ip)
    else:
        run_dev_server(ip)


if __name__ == '__main__':
    if "--migrate-shared" in sys.argv:
        if check_port_in_use(5000):
            print("  [错误] 端口 5000 有服务在运行，请先停服再迁移。")
            sys.exit(1)
        try:
            summary = migrate_shared_library()
        except Exception:
            log.exception("共享文件库迁移失败")
            print(f"  [错误] 共享文件库迁移失败，详见日志: {LOG_FILE}")
            sys.exit(1)
        print(f"迁移结果: {summary}")
        sys.exit(0)

    primary_ip = get_primary_lan_ip()
    lan_ips = get_lan_ips()

    print("=" * 60)
    print("  QuickFilesSharing 服务")
    print("  本地访问:   http://localhost:5000")
    if primary_ip:
        print(f"  局域网访问: http://{primary_ip}:5000  ← 推荐（默认路由出口）")
    for ip in lan_ips:
        if ip != primary_ip:
            print(f"              http://{ip}:5000")
    if not lan_ips:
        print("  局域网访问: （未检测到局域网 IP，仅本机可访问）")
    print("  支持最大上传: 30GB")
    print("=" * 60)

    if check_port_in_use(5000):
        port_busy = True
        if os.environ.get("QFS_RESTART") == "1":
            # 管理台重启：旧进程刚退出时端口可能还没完全释放，等一等再判
            for _ in range(20):
                time.sleep(0.25)
                if not check_port_in_use(5000):
                    port_busy = False
                    break
        if port_busy:
            print("  [错误] 端口 5000 已有服务在运行，本次启动退出。")
            print("  很可能是旧实例没关（它仍在跑旧代码，改动不会生效）：")
            print("    netstat -ano | findstr :5000   ← 找到 PID")
            print("    taskkill /PID <PID> /F         ← 结束后再启动")
            log.error("端口 5000 已被占用，拒绝启动")
            sys.exit(1)

    try:
        migrate_shared_library()
    except Exception:
        log.exception("共享文件库迁移失败，终止启动")
        print(f"  [错误] 共享文件库迁移失败，详见日志: {LOG_FILE}；处理占用/权限后重新启动。")
        sys.exit(1)

    log.info("服务启动: 局域网IP=%s 最大上传=30GB", lan_ips or ["未知"])
    start_hash_reconcile()
    run_prod_server(primary_ip)
