# AGENTS.md — QuickFilesSharing

局域网留言板 + 大文件快传服务。文件与留言全员共享，用户名只用来记录上传人，无鉴权，仅限可信局域网使用。

## 布局

- `http_messages_share.py` — 后端全部（Flask + waitress/gunicorn），端口固定 5000
- `templates/index.html` — 前端骨架（247 行，只有标记，无内联 style/script）
- `templates/admin.html` — 管理台页面（独立页面，不进 `main.js`；样式与脚本各自独立）
- `static/css/` — `tokens.css`（色板/字体栈/@font-face；色相只在这里定义一次：11 个 `--rgb-*` 通道三元组是唯一的源，整色令牌由它派生 `--gold-glint: rgb(var(--rgb-gold))`，界面里带透明度一律写 `rgba(var(--rgb-gold), .55)`，**不要再落新的 `rgba(242,207,143,…)` 字面量**；例外是 E-0925-1 挂起的 14 处深墨色裸值（通道 `4,11,15`～`11,26,32`，拍板接受现状，见 `review-issues.md`），这 14 处之外不许再添加裸色值）、`pond.css`（背景层/粒子/画廊）、`ui.css`（topbar/panel/文件行/弹窗/toast/媒体查询）、`login.css`（登录台：拱框展品 + 宣纸登录卡 + 鎏金 QFS 字标（右侧小号「文件共享」），规则全部收在 `#login-gate` 作用域内；转场不用整屏遮挡层，进入/退出两个方向共用 `body[data-stage]` 驱动的一组 opacity 过渡）、`admin.css`（管理台，规则收在 `#admin-shell` 与 `.admin-*`）
- `static/js/` — 原生 ES Module，无构建无框架（15 个模块 + `vendor/qrcode.js` 自托管 MIT 库，末尾补了 ESM 导出行），`main.js` 汇总并按 hud→files→zip→upload→download→board→login 顺序 `init(ctx)` 初始化；`api.js` 收口 19 个接口（含 `/api/session` 登录/切换留痕与 `shareOrigin()`：页面用 localhost 打开时把复制给别人的地址换成局域网 IP），`ui.js` 管 toast/复制/焦点圈定弹窗与通用确认框 `confirmDialog()`（危险操作一律用它，不用原生 confirm），`format.js` 收口格式化与文件图标，`transfer.js` 是单传输闸门，`upload.js` 是分片上传 + 整页拖放 + 整文件夹上传（`webkitdirectory` 与 entries 递归；提示层 `.drop-veil`；弹窗开着时投放不触发上传；单次选择合计 >10GB 先弹确认框），`download.js` 是单文件下载 + 批量串行队列（≤1GB 页内分片等完成、>1GB 原生下载间隔 1s；目录项先备 zip 再交浏览器），`files.js` 管目录树渲染/上传人标签/目录勾选/整行展开收起（默认收起，展开状态跨列表重绘保留在内存里）/批量下载与删除/校验码弹窗与轮询，`zip.js` 管目录打包状态轮询、目录行 zip 状态区与 `ensureZip()`（下载前复用或重建），`verify.js` 是页面内一键校验（纯 JS SHA-256 跑在 Blob URL Worker 里——非安全上下文没有 `crypto.subtle`），`board.js` 是留言板（5s 轮询 + `after` 增量 + 长留言折叠 / 删自己那条 / 导出 `deviceName()`），`admin.js` 只服务 `/admin`（目录浏览 / 文件库概览 / 日志尾部 / 重启），独立加载、不进 `main.js`。模块作用域里的函数不在 `window` 上，**事件一律在模块内 `addEventListener`（列表行用委托），不写内联 `onclick`；文件行嵌在目录的 `.dchildren` 里，委托时先判 `.fcell` 再判 `.dcell`，否则目录分支会吞掉文件行按钮**
- `static/img/` `static/fonts/` — 睡莲池背景/画廊图、`app.ico`（多尺寸应用图标，favicon 与 exe 共用）+ 自托管 woff2
- `files/` — 共享文件库（全员可见，可含子目录，相对路径按段校验后逐级建目录）；`.uploads/<file_id>/` 上传临时目录（`data.bin` 是 4 路按片偏移写入的同一文件，`meta.json` 记录相对路径/大小/上传人/已收分片，逐片 fsync 后原子更新；完成后 `os.replace` 改名进库根，启动清扫 mtime>24h，逐条记日志）；`.index.json` 文件索引（`sha256/size/mtime/uploader/src_mtime`，键是 POSIX 相对路径；`src_mtime` 是客户端 lastModified，用于判重）；`.qfs-shared` 旧布局一次性迁移标记
- `files/.zips/` — 目录打包产物 `<job_id>.zip` 与登记表 `registry.json`（原子写，`version: 2`；旧按用户分子目录的 v1 登记表启动时整体丢弃）。点开头目录不进列表/对账遍历；24h 清扫，被下载占用删不掉的留给下一轮
- `clipboards/messages.db` — 留言板（SQLite，标准库 `sqlite3`，WAL）。全员共享一块板，页面只展示最近 5 条（`BOARD_VISIBLE`），更早的留在库里。**代码不读旧的 `clipboards/<user>.txt`**（旧文件已改名 `.migrated` 留在原地，内容不在当前数据库里、仅此一份；别再往启动流程里加兼容迁移）
- `<files_dir>/.logs/app.log` — 运行日志（20MB×5 滚动；跟文件库走，默认 `<下载目录>/qfs/.logs/app.log`。点开头目录，列表/对账/打包都会跳过）
- `qfs-config.json` — 管理台写的运行配置（只含 `files_dir`，已 gitignore；不存在就用 `<下载目录>/qfs`，Windows 取已知文件夹、拿不到退 `~/Downloads/qfs`）。保存时把所选目录当**上级目录**存下来（`files_dir` 记的就是所选目录本身）；实际存储固定为其下 `qfs/`，启动时自动创建；旧布局（内容散放在所选目录里、带 `.qfs-shared`/`.index.json` 标记）启动时一次性全部挪进 `qfs/`（标记文件最后搬，中途失败拒启动、下次重试）；选中的本身是 qfs 目录时直接用它，避免 qfs/qfs。程序目录 `APP_DIR` 开发时 = py 所在目录，打包（`sys.frozen`）= exe 所在目录
- `review-issues.md` — **三块**：状态总表（每个编号一行：状态/重要性/详情在哪）→ 已完结表（一行一条，详情在 `docs/`）→ 待实施正文（四要素，代码缺陷类未完成事项的详细来源）。**改敏感区域前先读**；一件事做完 = 正文删掉 + `docs/` 当天写记录 + 两张表各加一行。**影响力 / 试用手续类待办不写在这里**，收在 `docs/todo.md`，本文件状态总表只留一行指针（2026-10-26 用户指定的分工）
- `review-p2.md` — P2 报备清单：评审判定"理论风险、不修"的项（分级规矩见「代码评审分级」）。路过顺带消除时从本文件删除并在归档记一笔
- `design-archive/` — 前端样式归档留存（demo-v1/v2/v3 竞稿 + qfs-waterlilies 定稿，~14MB 纯静态页面与参考图，不参与运行时；2026-09-26 由根目录合并入库）。`.gitattributes` 已把它标成 `linguist-documentation`，否则 GitHub 按体积把整个仓库的语言显示成 HTML（竞稿 HTML 0.21MB > 后端 Python 0.05MB）
- `assets/` — README 用的界面截图 `login.jpg` / `main.jpg`（1920 宽 JPEG，2 倍像素密度截取；**图内文件与留言全是演示数据**，不参与运行时）；应用图标源 `app-icon.svg`（主版）/ `app-icon-flat.svg`（小尺寸纯色版）/ `app-icon-16.svg`（16px 两片版）
- `docs/<日期>.md` — 改动记录归档（见下节），如 `docs/2026-09-19.md`
- `docs/todo.md` — 影响力待办（`A-1026-*`）：让别人搜得到、看得懂、试得快的事项 + 同类项目借鉴清单（quickshare、b0pass）。做完一条就删正文、进当天归档，并在 `review-issues.md` 状态总表改状态
- `.github/workflows/ci.yml` — 三条检查的线上副本（见「常用命令」）：push 与 PR 时跑 `py_compile` + `static/js/*.js` 通配 `node --check` + 死 CSS。本地检查命令改了要同步改它；README 顶部徽章指向它
- `tools/` — 仓库内的开发辅助脚本（不参与运行时）：`check_dead_css.py`（扫 `templates/*.html` 与 `static/js/*.js`；动态拼出的类名登记在脚本的 `DYNAMIC`）、`build_exe.py`（PyInstaller 单文件打包）
- `README.md` — 面向使用者的说明（顶部有英文一句话简介与徽章，中英双栏；GitHub 仓库搜索只认 name/description/topics，描述里要留中文关键词）

## 归档方法（docs/）

- **一份文件只写一天**：文件名就是日期 `docs/YYYY-MM-DD.md`，只放当天做完的改动。跨天的改动各归各天，不要合并成一份"总记录"。
- **一条记录四要素**：问题 / 原因 / 解决方法 / 日期。有实测就补一行 `验证`（跑了什么命令、拿到什么数字或结果）。**2026-10-14 起不附提交号**：1.3 重写过全部历史，旧哈希集体失效（实测 0/25 仍可达），归档只按日期定位。
- **做完即移**：事情做完就从 `review-issues.md` 的待实施正文里删掉、写进当天的归档文件，同时在 `review-issues.md` 的「已完结」表加一行、状态总表那行改成已完结。明确否决的决定也归档（写清原因），正文不占条目，只在总表留一行状态。
- **表与正文不重复写结论**：已完结表只放"一行改动 + 归档在哪"，四要素详情只在 `docs/`；状态总表只放状态与指针，不复制待实施正文的方案描述。加了重复就一定会漂移。
- **编号用状态前缀**（2026-09-25 起）：`A` 待定（有/无方案但未拍板）/ `B` 待实施（已拍板未执行）/ `C` 待验收（已实施未验收）/ `D` 已验收 / `E` 挂起（拍板挂起），格式 `字母-MMDD-序号`（如 `A-0925-1`）；状态变化即换字母重编号，旧编号在正文标注。2026-09-25 前完结的历史条目（`P0-2`、`R3-P1-3` 等）保留原编号。

### 写法：说人话、给例子，不要堆抽象名词

- 用常见的计算机词汇（端口、进程、请求头、锁、磁盘剩余空间……），不要造抽象名词——"健壮性增强""可诊断性提升""链路的优化"这类。**抽象概念必须落回具体对象**：文件名、函数名、接口名、命令、数字。
- 一句一件事，主谓宾写清楚。禁止空壳动词："进行了…的优化""实现了…的提升""围绕…建立了…机制"。
- 能写数字就写数字：阈值、耗时、速度、行数、实测值。
- 不写过程叙述（"经过分析发现""综合考虑后"），直接给结论和证据。
- 一条 5~10 行够用；写不下通常说明还没想清楚。

同一件事的两种写法：

坏的（一堆抽象名词，读完不知道到底改了什么）：

```
针对启动阶段的端口冲突场景，建立了前置感知与可诊断性增强机制，
有效提升了异常场景下的运维体验与链路可靠性。
```

好的（具体到接口、命令、数字）：

```
- 问题：Windows 下两个进程能同时绑 5000，旧实例还在跑时新代码"改了没生效"。
- 原因：Windows 的 SO_REUSEADDR 允许重叠绑定，而启动前没做检查。
- 解决方法：启动时先连一次 127.0.0.1:5000，通则打印 netstat / taskkill 命令并 exit(1)。
- 日期：2026-09-19
- 验证：占住 5000 再启动，退出码 1，提示文案正确。
```

## 常用命令

```bash
# 启动（Windows 生产 = waitress；被占用会守门拒绝启动）
.venv/Scripts/python.exe http_messages_share.py

# 语法检查（仓库无测试套件，验证以 py_compile + node --check + 接口实测为主）
.venv/Scripts/python.exe -m py_compile http_messages_share.py
# 前端逐个语法检查（15 个模块）
for f in static/js/*.js; do node --check "$f" || echo "FAIL $f"; done

# 死 CSS 核对：类选择器与 HTML/JS 引用做集合差，零命中退出码 1
.venv/Scripts/python.exe tools/check_dead_css.py

# 打包单文件 exe（产物 dist/QuickFilesSharing.exe；需先装 PyInstaller：
# VIRTUAL_ENV=.venv uv pip install pyinstaller）
.venv/Scripts/python.exe tools/build_exe.py

# Linux: gunicorn -c gunicorn.conf.py http_messages_share:app
# 配置固定单 worker + 不预加载（哈希线程/进程内锁的要求，理由见 conf 注释），勿调高
```

上面前三条就是 `.github/workflows/ci.yml` 的全部内容（2026-10-26 加入，push / PR 触发，不装依赖、不启服务）；打包命令不进 CI（产物不入库）。**本地命令改了要同步改 workflow**，否则线上徽章与规矩漂移；新模块（第 15 个 js）不用改它——CI 里是 `static/js/*.js` 通配。

验证/调试时**不要占用 5000**（可能有用户实例在跑），临时实例用 `python -c "from http_messages_share import app; app.run(port=5001)"` 方式起在别的端口。

## 版本与发布

- **版本号有两处，必须同步**：git tag（`1.0` / `1.1` / `1.2` …）与 `pyproject.toml` 的 `version`（写成 `X.Y.Z`）。历史上两者从没对齐过（tag 已到 1.2，`pyproject.toml` 停在 0.1.0），2026-10-14 起每次发版一起改。
- **发版步骤**：① 确认工作区干净、当天归档已写；② 改 `pyproject.toml` 的 version；③ commit（message 形如 `Bump version to X.Y for release`）；④ `git tag -a X.Y -m "<这版做了什么>"`；⑤ `git push && git push --tags`。
- **重写历史的两件连带后果**：`git filter-repo` 会**摘掉 `origin`**（推之前要重新 `git remote add`），并且**让归档里所有提交号引用作废**（本仓库已因此改用"只记日期"，见「归档方法」）。重写区间要用备份 bundle 按提交信息比对来数，别用减法算——我算错过两次。
- **README 顶部那行"当前版本"跟着 tag 一起改**（漏了就是文档漂移，见「归档方法」的同类教训）。
- **已经推过的泄露，force-push 清不掉**：ref 移走后 GitHub 仍按完整 SHA 提供旧对象（实测能从旧树取回文件）。唯一可靠做法是**删除仓库后重建、再首推**；验证要用陌生人视角：全新 `git clone` 搜旧值 + 无凭据访问旧提交 URL（应 404）。判"是否失效"要问"能不能真取回内容"，别匹配 404 字样——GitHub 对不存在的提交返回 422。
- **GitHub Release 不等于 tag**：Release 是网页层产物，要单独建；只推 tag 时仓库只显示标签不显示发布说明。
- **脱敏必须在"进入 commit 之前"做，不是之后**。`git log --all -S<字符串>` 能捞出任何曾经提交过的内容——改工作区文件清不掉历史。转公开前的必查项：局域网 IP、本机绝对路径（家目录 / 项目路径）、真实用户名、邮箱、`files/` 与 `clipboards/` 内容。已经进历史的用重写历史处理，别指望"改一个新提交"就够了。
- **重写历史后要立刻设本仓库身份**：`git config --local user.name/user.email`。全局配置仍是旧邮箱，重写后我新提交的两笔又把旧邮箱带了回去（2026-10-14 实测：`git log --all` 58 条里揪出 1 条漏网）。本仓库现用 `qyy <GitHub noreply 邮箱>`。
- **验收脱敏别用 `git log -S`**：它会把"写进去又删掉"的 diff 也算命中，虚报。改用两条：遍历 `master` 各提交做 `git grep`（查文件内容）+ `git cat-file --batch-all-objects --batch` 全量搜（查对象库），再用 `git fsck --no-reflogs --unreachable` 区分"可达"与"仅悬空残留"。
- **归档文字里不要保留刚清除的旧值字面量**：既等于重新泄露，又会让脱敏回调在重放时咬到自己（2026-10-14 真实姓名与家目录路径形态各踩过一次）。

## 架构与协议要点

- 上传协议（前端↔后端必须一致）：分片 = 裸 body POST `/api/upload/chunk?username=<u>&path=<相对路径>`（path 仅进日志与 `meta.json`，落盘时才按 `safe_relpath` 分段拼接；请求头只允许 latin-1 所以中文名走 query；`filename` 仅作老 curl 命令的回退，只对根级单文件有效），`X-File-Id` / `X-Chunk-Index` / `X-File-Size` 走请求头；首片到达即建 `.uploads/<file_id>/meta.json` 并记 INFO「上传开始」，"只有开始没有完成"= 中断签名。**按片偏移写入**：每片 `seek(index*CHUNK_SIZE)` 写同一个 `data.bin`（4 路并行的 offset 互不重叠，数据写入不拿锁），写完 `fsync` 后在 `upload_lock()` 里用「临时文件 + fsync + os.replace」原子更新 meta 的 `received`；同片重复写按幂等直接回 `already`。完成 POST `/api/upload/merge` 必带 `total_chunks`（前端还带 `src_mtime` = 客户端 lastModified），后端校验 0..N-1 齐全、每片长度分毫不差、`data.bin` 大小 == 文件大小；同路径已有文件且大小与索引里的 `src_mtime` 都一致 → 直接跳过（保留原内容与上传人），否则 `os.replace` 覆盖同名文件（`mark_uploaded()` 把上传人换成这次的操作人、记下新的 `src_mtime`、作废旧校验码交后台重算并让 zip 失效），目标被读取时替换失败按 5×200ms 重试，缺片/损坏 400 并清理临时目录。前端上传前先取 `/api/files` 比对，同路径+同大小+同 `src_mtime` 直接在页面侧跳过，不重传。**断点续传**：file_id 由 `FNV-1a(用户名|相对路径|大小|lastModified)` 派生（同一用户同一文件恒同 id；用户名与路径入参保证不同用户/不同目录下同名同大小的文件不会串片），`GET /api/upload/status` 返回 meta 里的已收分片 `[{index,size}]`，前端只复用大小分毫不差的片（截断片自动重传），meta 落后于磁盘时那片会重传覆盖，续传窗口即 sweep 的 24h。合并成功时把操作人写进 `.index.json` 的 `uploader`（写索引必须合并字段，别整条覆盖，否则后台重算会抹掉上传人）
- **username 只能走 query/body，绝不能放请求头**（HTTP 头仅 latin-1，中文用户名会炸）
- 同名文件按「相同就跳过、不同就覆盖」处理（判据见上一条）；`exclusive_path()` 只留给迁移旧目录合并时改名，不会覆盖任何用户文件
- 哈希计算全在后台，请求线程永不整读文件：完成上传时只入队（不在 merge 等待路径上）+ 启动对账 + 常驻 `hash-worker` 线程（`/api/files` 每次递归遍历时把无有效记录的文件搭便车入队，键是 POSIX 相对路径；`/api/file/hash` 无记录时入队并返回 `computing: true`）。前端在文件列表渲染后对仍无值的行每 3s 问一次，取到就回写并停止问该行，全部有值后停表；打开校验码弹窗时另有同节奏轮询
- 文件行按钮：行内不再有下载/删除按钮，只留「链接」图标（`.flink`，文件行）；操作统一走批量工具条（`#batch-dl` 下载选中 / `#batch-del` 删除选中 / `#batch-all` 全部下载，`allTargets()` 取库根一级目录与根级文件，与勾选无关）。传输中（`.fcell.transferring`）只显示「取消」（`.fp-cancel` 在 `.factions` 第一位），链接按钮隐藏；传输结束恢复。取消按钮由 `makeRow()` 固定渲染，`progress.js` 只切换显隐，不再往每 200ms 重刷的 `.fp-meta` 里塞按钮
- 下载：≤1GB 前端分片并行（内存约束，勿改回整文件驻留）；>1GB 走 `/api/download` 交给浏览器下载管理器（阈值 `NATIVE_DL_LIMIT`），其 ETag/Range 是断点续传依赖，勿动。批量下载串行：≤1GB 等页内分片完成再下一个，>1GB 与目录 zip 触发原生下载后间隔 1s（网页无法得知浏览器何时下完）；批量目标由勾选推导——整选中的目录取最外层一个走 zip（`ensureZip` 先复用有效产物、目录变了自动重打包），其余文件逐个下载；批量期间 `batchDepth>0`，进度行回调不逐文件刷新列表，否则勾选与当前行会被冲掉
- 下载审计：`/api/download`、`/api/download/chunk` 与 `/api/zip/download` 的 query 带 `token`（每浏览器会话 16 位 hex，存 `localStorage.qfs_client_token`，**只用于日志关联，不是鉴权**）；每条下载日志固定带 user / file / token / from（`request.remote_addr`），手工请求没带 token 记 `-`。命令行的 curl/aria2 链接同样带这个 token
- 目录打包 zip：`POST /api/zip/build` 由「下载选中」里的目录项触发（`zip.ensureZip()`；同目录有效产物直接复用，目录变了重建）→ 单 worker 队列串行打包（`ZIP_STORED` 不压缩，进度按字节算）；`GET /api/zip/jobs` 返回全站任务（所有浏览器看到同一份；前端有任务 2s、空闲 10s；after_request 的 `_quiet` 里已降噪）；`GET /api/zip/download` 下载前重算目录指纹。任务只按目录 `path` 去重与失效，`requested_by` 仅用于日志。状态 `queued→building→done`；目录任何变更（merge / 删除）把覆盖该路径（自身或祖先）的 done 记录标 `invalid` 并尽力删产物；下载时指纹不一致回 409。**五条对账**：打包结束重算指纹（中途变化判 failed）、变更时失效、下载前验证、启动对账（死任务 / 孤儿文件 / 指纹）、每小时清扫（24h TTL + 重试删除被下载占用的旧文件）。登记表 `files/.zips/registry.json` 原子写、只在状态变化时落盘（`version: 2`，v1 丢弃）；产物每次用新 `job_id.zip`，替换旧的尽力删
- `safe_relpath`（逐段复用 `safe_filename`，另拒绝 `:`——Windows 上 `name:stream` 会静默写成 NTFS 数据流；总长 ≤200、层数 ≤32）/ `normalize_username`（1~20 字符：字母 / 数字 / 下划线 / 连字符 / 中文，前端 `format.js` 的 `validUsername` 同口径）是所有入口的路径安全防线，新接口必须接入
- 留言板：`GET/POST /api/board`（username 仍走 query/body），全员一块板、`BOARD_VISIBLE = 5` 只取最近 5 条，更早的留在 `messages.db` 不删；INSERT 用 `_board_lock` 串行化，`GET ?after=<latest_id>` 命中最新返回 `unchanged: true`；删除走 `POST /api/board/delete`，`delete_message()` 在 `_board_lock` 里比对 `author == username`，不匹配 403、不存在 404（用户名是自选的，这条只是"界面上删自己的"，不是安全边界）；前端删完调 `reload()` 而不是 `load()`——删中间那条时 `latest_id` 不变，带 `after` 的请求会被判成"没变化"；留言文本与设备名只进 `textContent`（设备名过 `normalize_device`：压平空白、去控制字符、限长 24），长留言靠 `.clip-text.collapsed` 折到 10 行，`fitClamps()` 量过 `scrollHeight` 才决定显不显「展开」
- 分享链路：登录页读 `?u=<用户名>` 只用于预填身份（文件全员共享，它不再决定能看到什么）；本地记住的用户（`localStorage.clipboard_last_user` 存 `{u, exp}`，自登录/切换起固定 72h，自动进入不续期）命中时直接自动进入，过期即删并回登录页；**文件链接不再做「链接用户 ≠ 当前用户」的切换确认**。顶栏不再提供「记住我 / 清除记住的用户」，用户弹层只留「取消 / 切换」，也不提供「退出登录」（2026-11-30 的临时入口已撤），切换用户时写新的 72h 记录。顶栏"二维码"按钮弹 `shareOrigin()+'/'` 的离线纯地址二维码（vendor/qrcode.js 现画 SVG，无在线服务依赖）。文件行的「链接」按钮复制 `?f=<相对路径>`（子目录带 `/`）：`login.js` 的 `consumeLink()` 在进入用户时交给 `files.js` 的 `locateFile()`，列表渲染完展开祖先目录、滚动到该行并闪三下；**只消费一次**，找不到只 toast 提示，不自动下载。进入 / 自动进入 / 切换各发一次 `POST /api/session` 落日志
- 路径锚定：`APP_DIR` 开发时 = py 文件目录，打包（`sys.frozen`）= exe 目录；`clipboards/` 永远在 `APP_DIR`，日志跟文件库走（`<files_dir>/.logs/`，默认 `<下载目录>/qfs/.logs`），上传目录默认 `<下载目录>/qfs`（Windows 已知文件夹，不可写回退 `APP_DIR/files`），可在管理台改（`files_dir`，重启生效；所选目录只当上级目录——配置存的就是所选目录本身，实际存储是其下 `qfs/` 子目录，旧布局内容在启动时自动搬入；不安全目标（盘符根、程序目录等）会被拒绝，启动时读到这类配置也回退默认目录）。**勿改回 CWD 相对路径**，会复现"/api/download 与其他接口基准分裂"
- 共享文件库迁移：旧 `files/<用户名>/` 布局在启动时（端口守门之后、维护线程之前）一次性并入库根，`os.replace` 同卷改名、重名走 `exclusive_path`、上传人取原目录名；只丢弃 QFS 自己的 `.uploads` 与旧 zip 产物，不删用户文件；成功后写 `.qfs-shared` 标记，失败则打印清单并 `sys.exit(1)`（不写标记，重启重试剩余部分）。gunicorn 不吃 `__main__`，停服后手动 `python http_messages_share.py --migrate-shared`
- 日志要求：用户可感知的动作（进入/切换、上传完成、下载、删除、打包、留言、管理台改动、迁移）一律 INFO 并带操作人/对象/结果；列表刷新、哈希轮询、留言轮询、zip 状态轮询、分片请求等高频道量保持 DEBUG/`_quiet`（留言/校验码轮询已加入 `after_request` 的 `_quiet`），别把日志刷屏。下载日志里有 user（请求人），删除日志同时记请求人与上传人
- 管理台 `/admin`：**仅 127.0.0.1**（`before_request` 拦截，其它来源 403；无鉴权，这是安全边界）；`/api/admin/*` 只收 JSON；改存储目录（所选目录只当上级并原样存进配置，内容放其下 `qfs/`，旧布局启动时自动搬入，重启生效）；目录浏览只列目录不列文件，另可弹系统原生「选择文件夹」框（`/api/admin/pick-dir`，ctypes 调 `IFileOpenDialog`，独立 STA 线程，仅 Windows）；文件库概览（`/api/admin/library`）按递归统计文件数/体积/未完成上传，并按 `.index.json` 的 `uploader` 汇总（无记录归「—」），**不再有按用户删除文件的入口**；日志只读尾部 256KB；「重启」= 关监听 + 起新进程（子进程 `QFS_NO_BROWSER=1` 避免重复开标签页、`QFS_RESTART=1` 让新进程等旧端口释放）+ `os._exit(0)`；状态变更靠重启，不做热切换；页面顶部显示局域网/本机访问地址并可一键复制；**打包版启动直接打开 `/admin`**（`browser_start_url()`，开发态仍进主站）；`QFS_NO_BROWSER=1` 会跳过自动开浏览器并记一行日志

## 约定

- git：提交前先展示变更摘要；commit message 简洁英文；未经用户明确要求不 commit/push
- 日志：落文件 + 控制台，异常必须 `log.exception` 带堆栈，禁止静默 except；对客户端只给友好文案，细节进日志
- 分片级请求日志用 DEBUG（降噪），上传完成/取消/中断等关键事件保持 INFO；传输测试必须记录并报告时间与速度（curl `-w` / aria2 摘要）
- 测试用一次性用户名（pytest9/pytest10 风格）并**事后清理**产生的文件与目录；`files/`、`clipboards/` 是用户数据（已 gitignore），不得移动或删除其中内容（共享库根与子目录下含用户私有文件）；迁移/接口测试一律拿临时目录副本跑，不要直接拿真实 `files/` 验证
- 命名：元素 id 一律 kebab-case（HTML 惯例，2026-09-26 已把 1.0 遗留的 27 个驼峰 id 全部改掉），JS 变量保持 camelCase；改 HTML 不许漂回驼峰
- 沟通：中文回复，结论先行；改动需用户点头后才动手，先报告问题与方案
- **汇报评审 / 方案问题必须分四段**：① 问题本身（现象 + 证据，写到不懂前情也能看懂）② 原本方案（引用原话，不要转述）③ 方案问题（具体到哪一步、哪个判断、哪种时序）④ 我的想法（推荐做法 + 为什么不选另一条）。多条问题**逐条重复这四段**，不要先总述一遍再逐条点评——直接讲"方案不对"，没有上下文的用户读不懂
- **清单三块各司其职**：状态总表 = 每个编号一行（状态/重要性/详情在哪），改状态只动这一行；已完结表 = 一行一条改动指向 `docs/`；待实施正文 = 四要素写全，是**代码缺陷类**未完成事项的详细来源。正文与表不复述结论，否则改了正文忘改表，读表的人被误导。**影响力 / 试用手续类待办放 `docs/todo.md`**（2026-10-26 用户指定），状态总表给它一行指针即可，不要把同一条写两处。
- 改了结论或后果描述，同一次编辑里把引用它的地方（`review-issues.md`、`README.md`、本文件、当天的归档）一并改掉

## 代码评审分级（工程权衡）

- 评审先区分【必须修复】与【低风险理论缺陷】；每项按 **触发概率 × 故障后果 × 修复带来的维护成本** 三因子评估。
- 输出分三级：**P0 必须修复 / P1 建议优化 / P2 理论风险（可接受）**；低概率、业务上不可能触发的边界 case 只单独列为 P2 报备，不要求修改。
- 禁止建议过度防御式编码：不为极小概率场景往代码里加复杂度；P2 项不顺手改。

## 平台坑（实测踩过）

- waitress 在 Windows 允许双绑同端口（SO_REUSEADDR）→ 启动守门 `check_port_in_use`，勿移除
- `threading.Timer` 不接受 `daemon` 参数；`cmd.exe` 按 GBK 解析 .bat（本项目不使用 .bat，若引入必须纯 ASCII）
- 局域网 http 无 secure context：`crypto.subtle` / StreamSaver / showSaveFilePicker 全不可用；复制用 `execCommand` 兜底；前端落盘只能靠浏览器原生下载
- `send_from_directory` 以 `app.root_path` 为基准，与其他接口的 CWD 基准曾经分裂（已修，勿回退）
- Windows 下被打开的文件删不掉，**父目录改名也不行**（Python 内置 `open()` 的句柄不带 FILE_SHARE_DELETE，`os.rename` 同样撞 WinError）——清理写入中的上传目录只能重试等句柄松手（`cleanup_upload` 的 5×200ms 就是为此），别想用 rename 绕过（R4-P1-1 实测）。删除文件/目录接口对「哈希线程正读该文件」同样加了 5×200ms 重试，仍失败回 409；zip 产物被下载占用时删不掉，替换时用新文件名、旧的留给清扫重试（2026-11-30 实测：上传后立即删除会撞哈希线程）
- 本机 IDM 的浏览器集成会劫持带 `Range` 的分片下载：页面侧收到它自造的 `HTTP 204`（`connection: close`、无 `Content-Range`），服务端日志仍是 206。实测 19.5KB 单分片正常、200MB 七分片必断。测前端分片下载前先关 IDM 集成
