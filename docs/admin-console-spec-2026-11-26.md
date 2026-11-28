# 管理台 SPEC

- 编号：C-1127-1（原 B-1126-1）
- 日期：2026-11-26
- 状态：已实施，待验收（2026-11-27）
- 关联：`review-issues.md` 状态总表；实施与验证记录 `docs/2026-11-27.md`；打包 exe 另议（本 spec 的 `APP_DIR` 改动已为它铺路）

## 0. 一句话

在现有站点上加一个只有本机能打开的 `/admin` 页面：改上传文件的存储目录（重启生效）、查看并清理各用户的文件、看服务日志尾部。

## 1. 目标与非目标

**目标**

- 不碰命令行就能把文件目录换到 `D:\...` 这类位置。
- 看清每个用户名占多少空间、有多少文件，能一键清掉某个用户的全部文件。
- 不打开日志文件就能看到最近 200 行运行日志。
- 维持"无鉴权"的定位：管理面只在本机暴露。

**非目标**

- 不做密码/账号体系，不做局域网管理。
- 不做用户准入控制（黑名单）、配额、限速。
- 不做留言板管理（删他人留言）。
- 不做换目录时的文件迁移或复制，只改指针。
- 不做端口、上传大小等其它可配置项。
- 不做自动更新、不做打包（打包单独做）。

## 2. 需求确认（2026-11-26 已拍板）

| 问题 | 结论 | 后果 |
|---|---|---|
| 换目录时旧文件 | 只改指针 | 不移动任何文件，页面显示旧路径 |
| 管理页准入 | 仅 127.0.0.1 | 中间件拦截，其它机器 403 |
| 删用户范围 | 只删 `files/<用户名>` | 留言保留；删除需输入用户名确认 |
| 日志能力 | 尾部 200 行 + 2 秒刷新 | 不做级别过滤、下载、搜索 |
| 目录选择 | 服务端目录浏览器 | 纯 web，不引入 tkinter/PowerShell |
| 生效方式 | 重启生效 | 不做热切换 |

## 3. 关键设计

### 3.1 配置与路径

新增 `qfs-config.json`（与程序同目录）：

```json
{ "files_dir": "D:\\QFS\\files" }
```

- `APP_DIR`：打包运行（`getattr(sys, "frozen", False)`）时取 `os.path.dirname(sys.executable)`；开发时取本文件所在目录。现有 `_BASE_DIR` 改为引用它。**打包后 `__file__` 指向临时解压目录，不能再用它定位数据。**
- 启动顺序：读配置 → 校验 `files_dir`（绝对路径、存在、是目录、可写）→ 不合法记 WARNING 回退默认目录（`<下载目录>/qfs`，不可写再退 `APP_DIR/files`）；目录不存在则尝试创建。
- `clipboards/`、`logs/` 永远在 `APP_DIR` 下（小文件，跟程序走），只有上传文件跟着 `files_dir` 走。
- 写配置用"临时文件 + `os.replace`"原子替换。配置里只存 `files_dir` 一项，端口等继续写死，避免出现第二个配置源。

### 3.2 访问控制

`@app.before_request`：路径以 `/admin` 或 `/api/admin` 开头时，`request.remote_addr` 必须是 `127.0.0.1` / `::1` / `::ffff:127.0.0.1`，否则返回 403 并记 WARNING（带来源 IP）。

不做 CSRF token、不校验 Host：状态变更接口只接受 `application/json`，跨站表单（form-encoded）打不进来，带 JSON 的跨站请求会被 CORS 预检拦下；本机无代理，`remote_addr` 可信。按 P2 报备，可选加固是校验 Host 头为 localhost。

### 3.3 重启机制

`POST /api/admin/restart` 先返回 200，然后后台线程执行：

1. `time.sleep(0.5)` 让响应发完；
2. 关闭监听：新增模块级 `_server` 引用（waitress 实例现在建在 `run_prod_server` 局部变量里）→ `_server.close()`；
3. 启动新进程：打包用 `[sys.executable]`，开发用 `[sys.executable, 本文件绝对路径]`；`cwd=APP_DIR`；子进程环境加 `QFS_NO_BROWSER=1`，避免重复开标签页；
4. `os._exit(0)`。

前端：点"重启"后盖遮罩，每 1 秒轮询 `GET /api/ping`，连续成功 3 次后刷新页面；15 秒仍未成功则提示"重启可能失败，请看控制台"。

正在进行的上传会被中断，断点续传可接着传——按钮旁要写这句。

gunicorn 托管或非 waitress 模式（开发态）下不允许自动重启：接口返回 409 + 提示，避免在 5000 端口起一个野实例抢数据目录。

### 3.4 目录浏览器

`GET /api/admin/fs?path=`：

- 不带 `path`：Windows 列举存在的盘符（`A:\`…`Z:\`），其它平台列 `/`。
- 带 `path`：必须是绝对路径且是目录，返回其子目录（只列目录，不列文件）。
- 无权限的子目录跳过；不递归、不缓存。
- 返回 `{"path": 当前, "parent": 上级或 null, "entries": [{"name", "path"}]}`，按名称排序。
- 这个接口确实能浏览整台机器的目录结构，但仅本机可达，属于设计接受面。

### 3.5 用户列表与删除

"用户"= `FILES_DIR` 下一级目录（名字不以 `.` 开头）。目录是懒创建的（进过页面或调过列表接口就有），所以这份列表等于"最近活跃过的用户名"。

`GET /api/admin/users` 每行：

- `name`、`file_count`（顶层非隐藏文件数）、`size`（上述文件字节和，不含 `.uploads`）、`pending_uploads`（`.uploads` 下子目录数，用于提示"有未完成上传"）。
- 按 `size` 降序。

`POST /api/admin/users/delete`，body `{"username": "..."}`：

- 用户名必须**精确等于**扫描结果中的一项，不走 `normalize_username` 的宽松映射，杜绝路径拼接。
- `shutil.rmtree` 删除整个用户目录（连带 `.hashes.json` 和 `.uploads`）。
- 文件被占用（上传进行中）会抛 `PermissionError`：收集失败项，返回 `{"ok": false, "failed": [...]}`，页面提示"有文件正在使用，等上传结束或重启后再删"。
- 成功记 INFO：用户名、释放字节数。

### 3.6 日志

`GET /api/admin/logs?tail=200`：

- 文件不存在 → `{"lines": [], "missing": true}`。
- 从尾部读最多 256KB（`seek(max(0, size-256KB))`），丢弃首行残片，取最后 N 行，UTF-8 容错解码。
- 返回 `{"lines": [...], "size", "mtime"}`。
- 前端 2 秒轮询；`size` 与 `mtime` 都没变就不重绘，避免滚动条跳动。只有视图停在底部才自动滚到底，向上滚动即暂停并显示"已暂停"。
- 日志行用 DOM 节点 + `textContent` 渲染，按 `[DEBUG|INFO|WARNING|ERROR]` 加级别色（颜色只取 `tokens.css` 的通道令牌）。**不用 innerHTML 拼日志**——日志里有用户上传的文件名。
- 轮转后 `app.log` 变小，按新文件处理即可。

### 3.7 页面与入口

- 新增 `templates/admin.html`、`static/css/admin.css`、`static/js/admin.js`（第 14 个模块，独立页面，不进 `main.js` 初始化链）。
- 复用 `tokens.css` / `ui.css` 的字体与按钮样式；管理页专属规则收在 `#admin-shell` 作用域，不污染主页面。
- 三张卡片：存储目录 / 用户 / 日志。顶部显示当前存储目录与局域网访问地址。
- 删除确认由管理页自己做：弹框要求输入用户名，输入匹配才启用"永久删除"按钮，不复用主站弹窗模块，避免依赖主页面 DOM。
- 主页面顶栏在 `location.hostname` 属于 `localhost` / `127.0.0.1` / `::1` 时显示"管理台"链接（HTML 预置 `hidden`，`main.js` 条件去掉）；局域网用户看不到入口。

## 4. 接口汇总

| 方法 | 路径 | 作用 | 返回要点 |
|---|---|---|---|
| GET | `/api/ping` | 存活探测（重启后轮询；将来单实例判断复用） | `{"ok": true, "app": "QuickFilesSharing"}` |
| GET | `/api/admin/config` | 读当前配置 | `{"files_dir", "default_files_dir", "app_dir"}` |
| POST | `/api/admin/config` | 保存新目录 | `{"ok": true, "need_restart": bool}`；失败 400 + 中文原因 |
| POST | `/api/admin/restart` | 重启服务 | `{"ok": true}` |
| GET | `/api/admin/fs` | 目录浏览 | 见 3.4 |
| GET | `/api/admin/users` | 用户占用列表 | 见 3.5 |
| POST | `/api/admin/users/delete` | 删用户全部文件 | 见 3.5 |
| GET | `/api/admin/logs` | 日志尾部 | 见 3.6 |

`POST /api/admin/config` 校验规则：

- 去空白后非空、绝对路径、存在且是目录；
- 写测试：在该目录建临时文件再删，失败则 400「该目录不可写」；
- 拒绝选择 `APP_DIR` 本身（会把用户名目录混进程序目录）；
- 与当前目录相同 → `need_restart: false`。

## 5. 失败处理

| 场景 | 行为 |
|---|---|
| 配置文件损坏/不可读 | WARNING + 回退默认目录，管理页提示"配置读取失败，当前使用默认目录" |
| 保存前新目录被删 | 400「目录不存在」 |
| 重启后新目录不可写 | 启动时回退默认目录并记 ERROR，管理页显示回退提示 |
| 删用户时文件被占用 | 返回失败清单，目录保留，提示等上传结束 |
| 日志文件不存在/被锁 | 返回空列表 + `missing`，页面显示"暂无日志" |
| 非本机访问管理页 | 403，不泄露目录信息 |
| 换目录后旧目录里残留 `.uploads` | 启动清扫只扫当前目录，旧的不会再清——这是"只改指针"的已知后果，页面在显示旧路径时提示可手动删除 |

## 6. 验收清单（本机浏览器实测）

1. 本机打开 `/admin` 正常；手机/另一台电脑访问 `/admin` 与 `/api/admin/*` 得 403。
2. 目录浏览器：列盘符、进二级目录、返回上级；选 `D:\...` 保存后 `qfs-config.json` 内容正确。
3. 点重启：页面自动恢复，控制台打印新存储目录；之后上传的新文件落在新目录。
4. 重启前正在上传的文件：重启后 `GET /api/upload/status` 能续传，已收分片不丢。
5. 用户列表的大小/文件数与实际一致（拿资源管理器对照）；删除某用户后列表行消失、磁盘目录消失、留言板上该用户的留言仍在。
6. 上传进行中删除该用户：提示部分失败，目录不丢。
7. 日志 2 秒内追加可见；向上滚动不被拉回底部；日志里带文件名不产生 HTML 注入。
8. 主页面 localhost 有"管理台"入口，用局域网 IP 打开时没有。
9. `py_compile` + `node --check` + `tools/check_dead_css.py` 全过（`admin.css` 纳入检查范围）。

## 7. 改动文件

- `http_messages_share.py`：`APP_DIR`、配置读写、8 个接口、本机中间件、`_server` 引用与重启、`/api/ping`、`QFS_NO_BROWSER` 开关。
- 新增 `templates/admin.html`、`static/css/admin.css`、`static/js/admin.js`。
- `templates/index.html`、`static/js/main.js`：localhost 时显示管理台入口。
- `review-issues.md`：状态总表与已完结表各加一行（C-1127-1，原 B-1126-1）。
- `docs/2026-11-27.md`：实施当天归档（问题/原因/解决方法/验证四要素）。

## 8. 工作量

- 后端：1 天（配置、目录浏览、用户、日志、重启）
- 前端：1 天（三个区块 + 入口）
- 联调与验收：0.5 天