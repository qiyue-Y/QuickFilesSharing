# SPEC：目录上传 + 服务端打包下载（审阅稿，2026-11-30）

> 本文只描述要做什么、怎么做、怎么验收。审阅拍板后按第 7 节的顺序实施。
> 状态字母含义见 AGENTS.md「归档方法」；本文不是 `review-issues.md` 条目（功能类改动，完工后归档到 `docs/2026-11-30.md`）。

## 0. 一句话

文件库支持整目录上传（保留目录结构）；任意目录可主动发起服务端打包 zip，打包进度全站可见，完成后该目录标记「ZIP 已完成」可直接下载；文件行加多选与全选，选中文件按顺序逐个下载。

## 1. 目标与不做的事

### 做

1. 上传：支持选择文件夹与拖入文件夹，保留子目录结构；单文件上传行为不变。
2. 列表：目录以可折叠树形展示；目录行带聚合信息（文件数、总大小）与 zip 状态区。
3. 打包：目录行点「打包」→ 服务端后台 zip（stored 不压缩）→ 进度条显示在该目录名称正下方 → 完成后标记、可下载 zip。
4. 批量下载：文件行加复选框 + 列表上方「全选」；选中后串行逐个下载。
5. 后端对账：zip 的登记、失效、清扫、启动核对四条链路齐全，任何路径下不出现「标记已完成但 zip 缺失/内容过期」的可见状态。

### 不做

- 不做浏览器端打包（StreamSaver 在局域网 HTTP 无 secure context，不可用）。
- 不支持指定接收方绝对路径：zip 走浏览器原生下载，脚本无法决定落盘路径；用户可选「另存为」。
- 不做目录重命名/移动、不做「只打包目录里勾选的部分文件」（勾选只用于下载，不参与打包）。
- 空目录不参与（浏览器不会把空文件夹交给页面，无法上传；磁盘上不存在空目录）。
- zip 不支持断点续传（无 Content-Length）；失败重来。

## 2. 现状事实（改之前确认过）

- 文件平铺在 `files/<用户名>/`，所有入口用 `safe_filename` 校验单段名字；重名走 `exclusive_path()+open('xb')`。
- 上传协议：分片裸 body POST `/api/upload/chunk?username=&filename=`，file_id 由前端 `FNV-1a(名|大小|lastModified)` 派生，偏移写同一 `data.bin`；`/api/upload/merge` 原子改名落盘。
- 哈希记录 `.hashes.json` 以文件名作键；`hash-worker` 串行补算；列表轮询 3s。
- 写操作与入口均无鉴权，按用户名隔离；单进程（waitress 多线程 / gunicorn 单 worker），进程内状态可用。
- 登录页与文件库每浏览器只展示一个用户；文件可按直链被他人在浏览器打开（现有模型，不收紧）。

## 3. 路径与存储规则

### 3.1 相对路径（relpath）

- 前后端统一用 POSIX 风格 `/` 分隔（`webkitRelativePath` 原生如此），后端拼盘时再按段 `os.path.join`。
- 新函数 `safe_relpath(relpath)`：
  - 按 `/` 切段，段数 1~32，总长 ≤ 200 字符；
  - 每段沿用 `safe_filename` 现有规则（拒绝 `..`、`.`、`/`、`\`、控制字符、首字符 `.`、Windows 设备名、结尾点/空格、单段 > 200）；
  - 新增：段内拒绝 `:`（Windows 数据流 `a.txt:evil` 会静默写成 NTFS 流）；
  - 拒绝空段（`a//b`、首尾 `/`）。
- 单文件上传的 `filename` 也并入 `safe_relpath` 校验（单段即原行为，外加拒绝 `:`）。
- 文件行、接口参数统一叫 `path`；`filename` 仅作为老命令行的回退（见 4.2）。

### 3.2 存储布局

```
files/<用户名>/<子目录>/<文件>          # 用户文件树（不变，只是多了层级）
files/.zips/<用户名>/<job_id>.zip       # 打包产物（.zips 以点开头，不进列表/对账遍历）
files/.zips/registry.json               # zip 登记表（原子写：tmp + os.replace）
```

- 目录删除后向上剪掉空父目录（直到用户根），因此列表里不会出现无文件的空目录。
- 管理台「删除用户」需同时删除 `files/.zips/<用户名>/` 并从登记表移除该用户的行；管理台目录浏览排除以点开头的目录。

## 4. 后端接口

### 4.1 目录上传相关

| 接口 | 变更 |
|---|---|
| `POST /api/upload/chunk` | query 新增 `path`（相对路径）；meta.json 增记 `relpath`（日志用）；`filename` 作兼容回退（仅根级单文件） |
| `POST /api/upload/merge` | body 新增 `path`；落盘前 `os.makedirs(父目录, exist_ok=True)`，重名改名仍用 `exclusive_path` 在父目录内做；返回 `path`（可能被改名） |
| `GET /api/upload/status` | 不变（按 file_id） |
| `POST /api/upload/abort` | 不变 |

file_id 派生规则改为 `FNV-1a(relpath|大小|lastModified)`——否则不同目录下同名同大小的两个文件会共用 file_id，断点续传互相串片。

### 4.2 文件/目录通用接口

`/api/file/info`、`/api/file/hash`、`/api/download`、`/api/download/chunk`、`/api/delete` 统一接受 `path`；`path=None` 时回退读 `filename`（仅老 curl 命令根级场景，README 里已发的命令不失效）。

- `/api/files`：改为 `os.walk` 递归（跳过点开头目录/文件），返回 `files: [{path, name, size, mtime, sha256}]`，按 path 排序。
- 哈希记录键改为 relpath；根级旧键（纯文件名）恰好与 relpath 相同，天然兼容，子目录新键不影响旧记录。
- `/api/delete`：`path` 指向目录时递归删除（`shutil.rmtree`，Windows 被占用失败就返回错误并提示）；删除后清掉哈希记录中该前缀的所有键（目录情形），并触发第 5.3 节 zip 失效。
- 目录删除的确认框文案写明「将递归删除 N 个文件」。

### 4.3 zip 接口（新增）

| 接口 | 说明 |
|---|---|
| `POST /api/zip/build` `{username, path}` | 用户主动发起。校验目录存在且有文件、磁盘剩余 ≥ 总量×1.05；若已有有效 done 记录直接返回 done（不重复打包）；building/queued 中返回现有 job；否则入队。返回 job 摘要 |
| `GET /api/zip/jobs?username=` | 返回该用户全部 job 摘要（所有访问该用户页面的浏览器都能看到同一份状态） |
| `GET /api/zip/download?username=&path=&token=` | 仅 done 可下；下载前重算目录指纹，不一致则登记失效并回 409 `{error:"目录已更新，请重新打包"}`；成功则 `send_file(as_attachment, download_name="<目录名>.zip")`，记 INFO 下载日志（user / path / size / token / from） |

job 摘要字段：

```
{job_id, path, state, progress(0-100), bytes_done, bytes_total,
 files_done, files_total, zip_size, error, created, finished}
```

- zip 内条目命名：`<目录名>/<目录内相对路径>`，解压即还原顶层文件夹。
- 压缩方式 `ZIP_STORED`（不压缩）：CPU 开销接近零，速度≈磁盘读，进度按字节精确。
- 单 worker 串行打包（进程内队列），多目录同时点 = 排队；进度只在内存里高频更新（≤2 次/秒），登记表只在状态变化时落盘。
- 每次打包产物用新 job_id 命名（`<job_id>.zip`），完成后登记换新；旧 zip 文件尽力删除，删不掉（正被下载占用）留给定时清扫——Windows 打开中的文件删不掉，这是已知平台行为。

## 5. zip 生命周期与对账

### 5.1 状态机

```
(无) --build--> queued --worker--> building --成功--> done
                                           --失败--> failed --build--> queued
done --目录任何变更--> invalid --build--> queued ...
queued/building --进程重启--> 不复活（启动对账清掉，删 .part）
```

UI 文案：排队中 / 打包中 34% / ZIP 已完成 / 目录已更新，需重新打包 / 打包失败（悬停看原因）。

### 5.2 登记表内容（registry.json）

每个 job：`user, path, state, zip(相对路径), zip_size, fingerprint{files, bytes, max_mtime}, created, finished, error`。
指纹在打包开始时算一次（遍历目录 sum 文件数/字节/最大 mtime），完成后重新算一次比对。

### 5.3 对账点（这是「数据不一致」的防线，缺一不可）

1. **打包过程中**：写完 zip 前重算目录指纹，与开始时不一致 → 状态 failed（error「打包期间目录发生变化，请重试」），删除 `.part`，不产出可下载文件。
2. **目录变更时**：merge 成功、文件/目录删除后，调用 `invalidate_zips(user, changed_path)`——对所有「path 等于变更路径或是其祖先」的 done 记录：标记 invalid + 尽力删除 zip 文件。building/queued 不受影响（它们结束时会走第 1 条）。
3. **下载时**：进入下载前重算指纹，不一致 → 登记 invalid、返回 409（防止第 2 条漏网或手工改盘）。
4. **启动对账**（塞进现有 `startup-maintenance` 线程，哈希对账之后）：丢弃 building/queued 残留并删 `.part`；done 记录逐条核对 zip 文件存在、目录存在、指纹一致，任一不满足 → 删 zip、行改 invalid 或移除；删除 `.zips` 下无登记引用的孤儿文件。
5. **定时清扫**（新常驻线程，1 小时间隔）：done/invalid/failed 超过 24 小时的记录连同 zip 删除（TTL 与上传临时目录清扫窗口一致）；重试删除被占用未删掉的旧 zip；清理目录已不存在的登记行。

所有 zip 文件操作失败只记日志不抛给请求线程（下载/删除接口自身除外），与现有「清理写入中的上传目录只能重试等句柄松手」同一套处理方式。

## 6. 前端

### 6.1 目录上传（upload.js + index.html）

- 文件库面板头新增「上传文件夹」按钮：`<input type="file" webkitdirectory multiple>`。
- 整页拖放支持文件夹：优先用 `DataTransferItem.webkitGetAsEntry()` 递归收集，取 `entry.fullPath` 去首 `/` 作 relpath；无 items 时回退现有 `dataTransfer.files`。
- 每个文件带 relpath 后：`deriveFileId` 入参加 relpath；chunk URL 带 `path`；merge body 带 `path`。
- 批量仍逐文件串行（每个文件内部 4 路分片并行），沿用现有磁盘预检与「第 i/N 个」进度前缀。
- 上传中的临时行插在列表最上方（保持现状），完成后列表刷新变树形。

### 6.2 树形列表（files.js）

- 由 `/api/files` 的扁平 path 列表在前端拼树：目录优先、同级按名称排序；缩进 18px/层，≤32 层。
- 目录行：展开箭头、文件夹图标、名称、聚合信息（N 个文件 · 大小）、右侧操作（打包类按钮、删除目录）。
- 文件行：新增复选框；其余按钮（下载/链接/删除/校验码）保持现状。
- `?u=&f=` 直链定位改为匹配 path；哈希轮询、行内进度等以 `data-path` 为键（替换现在的 `data-filename`）。

### 6.3 zip 进度与下载（新模块 zip.js）

- 新 `static/js/zip.js`：轮询 `GET /api/zip/jobs`（2s 一次，只在有 queued/building 时轮询；页面加载取一次），用代际号防切用户残留（同 `createGeneration` 模式）。
- 进度条直接渲染在目录名称正下方（一条 4px 细轨道 + 百分比 + 已处理/总量），颜色用现有金色令牌；done 状态显示绿色系 chip「ZIP 已完成 · 大小 · 时间」+ 主按钮「下载 zip」；invalid 显示「重新打包」；failed 红字 + 「重试」。
- 下载 zip：`<a>` 指向 `/api/zip/download?…&token=…`，交浏览器保存；点之前用最近一次 poll 状态快速判一次，避免 409 落地成 JSON 页面。
- 打包按钮防重复：点击后立即置「排队中」，以服务端返回为准。

### 6.4 全选与串行下载（files.js + download.js）

- 列表上方固定工具条：`全选` 复选框（支持 indeterminate）+ 「已选 N 项」 + 按钮「下载选中（串行）」。
- 全选范围 = 当前列表全部文件（跨目录、与折叠状态无关）；勾选只针对文件行，目录行不可勾选。
- 串行下载（真正排队，不并发）：
  - 按 path 排序逐个处理，`≤1GB` 走现有页内分片下载（占传输闸门，行内可见进度），**等这个完成**再发起下一个；
  - `>1GB` 交给浏览器下载管理器，等 1s 再发下一个（网页无法得知浏览器何时下完，这是唯一能做到的「串行」口径）；
  - 工具条显示「批量下载中 i/N」；当前文件点取消 → 整批停止；全部结束 toast 汇总成功/失败。
  - 注：Chrome 对连续多文件的自动下载可能弹一次「允许下载多个文件」，属浏览器行为，接受。
- 重新渲染/切换用户时不保留勾选（简单可预期）。

### 6.5 UI 规范

- 只用现有 `tokens.css` 通道颜色，不新增裸色值；新增样式收进 `ui.css`（文件库区域）。
- 目录行、勾选框、工具条、zip 进度条、状态 chip 都有 hover/focus 态；窄屏（≤720px）操作按钮换行、工具条不吸顶。
- 进度条加 `role="progressbar"` + `aria-valuenow`；打包/下载按钮带 `aria-label`。
- `tools/check_dead_css.py` 的 `DYNAMIC` 登记新动态类名（如 `zip-*` 状态类、`dpick`）。

## 7. 实施顺序

1. **路径层**：`safe_relpath`、`:` 拒绝、path 拼接/回退封装；全部文件接口改收 `path`；`/api/files` 改 walk；哈希键改 relpath（含对账与删除补丁）。
2. **上传链路**：chunk/merge 带 path、建父目录、file_id 入参；前端文件夹选择 + 拖放遍历 + 传参。
3. **树形列表**：后端不动，前端拼树、目录行、勾选框、工具条骨架（先不做 zip）。
4. **zip 后端**：登记表 + worker + 三接口 + 对账五条链路 + 管理台用户删除联动 + 启动/定时线程。
5. **zip 前端**：`zip.js` 轮询与目录行状态区；打包/下载/重试交互。
6. **批量下载**：串行队列 + 工具条状态 + 取消。
7. **UI 收口**：样式、窄屏、aria、死 CSS 登记。
8. **文档**：README（目录上传、zip、参数改名）、AGENTS.md（布局/模块数/接口/对账点）、`docs/2026-11-30.md` 四要素归档。

## 8. 验收清单

静态：

```bash
.venv/Scripts/python.exe -m py_compile http_messages_share.py
for f in static/js/*.js; do node --check "$f" || echo "FAIL $f"; done
.venv/Scripts/python.exe tools/check_dead_css.py
```

手工（临时实例跑 5001，不占 5000；浏览器实测）：

1. 上传：单文件、根级多文件、嵌套目录（中文名/深 3 层/同名文件不同目录）、拖放文件夹；中断后续传；不同目录同名同大小文件各自完整（file_id 不串）。
2. 路径安全：curl 构造 `../`、`a/../../b`、`a//b`、`C:`、`a.txt:evil`、`CON.txt`、点开头段，全部 400；合并后磁盘上不出现越界路径。
3. zip：小目录打包 → 进度条出现 → 完成标记 → 下载解压还原结构；另一个浏览器会话同步看到进度；打包中加入文件 → 结束后为 failed，无残留 zip；完成后删文件/加文件 → 目录行变「需重新打包」；直接请求旧下载链接 → 409。
4. 对账：打包/排队中重启服务 → 无幽灵 job、无 `.part` 残留；手工删 zip 文件后重启 → 状态纠正；把 TTL 临时调小验证清扫（验证后改回 24h）。
5. 删除：删单文件、删目录（递归 + 确认文案计数）、删后空父目录被剪掉、zip 状态失效。
6. 批量：全选跨目录下载（≤1GB 分片串行 + >1GB 原生混合）、中途取消整批停止、勾选计数准确、重新渲染后勾选清空。
7. 性能口径：准备 ~1GB 目录，记录打包耗时与 MB/s（stored 应接近磁盘读速），页面 2s 内看到进度；zip 下载速度对照单文件下载。数字写进归档。
8. 回归：留言板、登录/切换用户、二维码、校验码弹窗与页面内校验、管理台（日志、用户删除联动清理 `.zips`）。

## 9. 风险与限制（已知，接受或写明）

- zip 是目录的完整副本，占双份空间；靠磁盘预检 + 24h TTL 控制，不做增量。
- 大 zip 无断点续传，断线重下。
- 目录恰好在打包期间被上传/删除 → 该次打包失败，用户重试即可（不是静默错包）。
- Windows 被占用 zip 删不掉 → 延迟清扫，期间登记已是 invalid，不会误导下载。
- 长路径：Windows 260 限制下，relpath 总长限制 200，隐藏文件库基准路径自身过长时可能仍触顶，属环境问题。
- 批量下载的「串行」对 >1GB 文件只能做到「间隔 1s 依次发起」，并发度由浏览器决定；≤1GB 是真串行。
- 目录内 Web 无法感知文件系统权限；上传合并依赖现有 `xb` 占名，不加额外机制。

## 10. 待拍板（默认值已写进正文，不同意即改）

1. 列表形态用**树形可折叠**（而非平铺带路径前缀）。理由：zip 进度要「在目录名称下方」，目录行是落点。
2. zip 产物保留 **24 小时**（与上传临时目录清扫同窗口），到期清扫删除、目录行回到「可重新打包」；有效期内目录一变即失效。
3. 「全选」范围 = 当前用户**全部文件**（跨目录、与折叠无关）；目录行只能打包、不可勾选。
4. 批量下载 >1GB 文件按 1s 间隔依次触发浏览器原生下载（无法得知完成时间）；≤1GB 页内分片真串行。
