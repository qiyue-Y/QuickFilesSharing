# QuickFilesSharing

[![checks](https://github.com/qiyue-Y/QuickFilesSharing/actions/workflows/ci.yml/badge.svg)](https://github.com/qiyue-Y/QuickFilesSharing/actions/workflows/ci.yml)
[![Python 3.13](https://img.shields.io/badge/python-3.13-blue)](https://www.python.org/downloads/)
[![MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![no build step](https://img.shields.io/badge/build%20step-none-informational)

<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="QuickFilesSharing：局域网留言板与大文件快传，一个 Python 文件启动，免客户端、免账号">
</p>

> **LAN message board + big-file transfer, one Python file.** Start it on a Windows PC and every other machine or phone on the same network can push files and paste text from a browser — no client to install, no account, no build step, no cloud. One shared file library and one shared board for everyone; the user name only records who uploaded a file. **Trusted-LAN only: it has no authentication, so don't expose it to the internet** (see [Security boundaries](#安全边界部署前请读这一段)).

局域网留言板 + 大文件快传服务。Windows 电脑上启动，同一局域网的电脑 / 手机用浏览器打开即可互传文本与文件，无需账号密码，无需装客户端。

当前版本：**1.6**（版本号同时记在 git tag 与 `pyproject.toml`，规矩见 [`AGENTS.md`](AGENTS.md)「版本与发布」；许可证 MIT，见 [`LICENSE`](LICENSE)）

![登录页：睡莲池背景 + 拱框展品 + 宣纸登录卡](assets/login.jpg)

![主界面：文件库与留言板](assets/main.jpg)

> 下图中的文件名、校验码与留言均为**演示数据**（临时沙箱里造的假文件假消息），顶栏地址也是示例段 `198.51.100.7`，不是任何真实机器。

## 快速开始

Windows 用户可以直接用打包好的单文件程序：到 [Releases](https://github.com/qiyue-Y/QuickFilesSharing/releases/latest) 下载 `QuickFilesSharing.exe`，双击启动（首次运行在防火墙弹窗里选「专用网络」，浏览器会自动打开管理台）。上传的文件默认保存在「下载/qfs」，留言库与日志在 exe 旁边的文件夹。下面是源码运行方式：

1. 首次安装依赖（任选其一）：
   - `uv sync`（推荐，仓库自带 uv.lock）
   - `pip install -r requirements.txt`
2. 启动：命令行执行 `python http_messages_share.py`（建议用项目自带虚拟环境：`.venv\Scripts\python.exe http_messages_share.py`）；Windows 也可双击 `start.ps1`（一键启动 + 桌面快捷方式）
3. 启动后自动打开浏览器；控制台列出本机所有局域网地址（标"推荐"的是默认路由出口），其他设备访问 `http://<局域网IP>:5000`

Linux 服务器：`gunicorn -c gunicorn.conf.py http_messages_share:app`

## 功能

- **留言板**：全员共用一块板，随手贴链接 / 命令 / 文本；页面只展示最近 5 条，更早的留在数据库里不显示，5 秒内自动收到别人的新留言。长留言折叠到 10 行、末尾省略号，点「展开」看全文；自己发的留言带「删除」按钮，别人发的删不掉
- **大文件传输**：最大 30GB；上传 4 路分片并行，各片直接写到同一个临时文件的对应偏移（不再逐片合并复制），开始前自动检查服务器剩余空间（不够直接拒传，页面显示剩余量）；单次选择合计超过 10GB 会先弹窗确认再开始；整个页面都是投放区，文件拖进来即可上传（弹窗开着时的投放除外）；**断点续传**——中断后重传同一个文件，服务端已收的合格分片自动跳过，只补缺的（续传窗口 = 24 小时清扫周期）；≤1GB 下载走页内并行分片（带进度和速度），>1GB 自动交给浏览器下载管理器接管（支持断点续传）
- **目录上传与打包下载**：可整文件夹上传，保留目录结构（空文件夹不会被上传；把文件夹拖进页面同样有效）；重复上传同一目录时，与库中完全一致的文件（同路径、同大小、同修改时间）自动跳过不重传，同名但不同的文件直接覆盖、上传人标签随之更新。文件库按目录树展示，点目录行即可展开/收起，文件名后面带上传人标签（目录显示其下文件的上传人，多个人时折叠成 +N）。下载选中的目录时，服务端会**自动打包 zip**：24 小时内且目录没变过的产物直接复用，目录一变就重新打包，进度实时显示在目录名下（所有打开页面的浏览器看到同一份）。zip 保留 24 小时
- **批量选择下载 / 删除**：文件和目录行都带复选框，勾选目录等于勾选其下全部文件；行内不再摆单独的下载/删除按钮（文件行只保留「链接」图标），操作统一由工具条的「下载选中」「删除选中」执行，工具条右侧的「全部下载」不用勾选即可一次拿走整库（目录各打一个 zip，根级文件逐个下）。下载串行逐个进行——≤1GB 走页内分片（等一个完成再下一个，行内可见进度），>1GB 和目录 zip 交给浏览器下载管理器后间隔 1 秒发起下一个（浏览器何时下完网页无从得知，这是能做到的最接近"串行"的口径）；删除前统一确认，目录会连同内部全部文件一起删除
- **完整性校验**：每个文件记录 SHA-256（上传完成后转后台线程计算，不占上传等待时间；手动放进目录的文件同样由后台补算，请求线程永不整读文件）。点校验码打开弹窗：可**把下载好的文件直接拖进弹窗**，页面用内置的纯 JS SHA-256 现场算给你看并比对（≤2GB，✅/❌ 直说）；更大的文件弹窗也备好 certutil / sha256sum 校验命令与 curl / aria2 命令行下载命令
- **分享链路**：顶栏地址芯片显示并复制的就是局域网 IP（本机用 localhost 打开也会换成真实 IP，发给别人直接能用）；「二维码」按钮离线生成纯访问地址的二维码（不带用户名）。登录页链接可带 `?u=<用户名>` 预填身份，留空则以 `default` 进入；用户名只决定「新上传的文件记在谁名下」，不再决定能看到哪些文件。登录成功后用户名自动记住 **72 小时**（期间再打开页面直接进入；过期后回登录页），不再提供「记住我 / 清除记住的用户」按钮；顶栏用户弹层只提供「取消 / 切换」，切换用户会重新计时。文件行的「链接」按钮复制该文件的直达地址（`?f=<相对路径>`，子目录里的文件带 `/`），对方用任意用户名打开都会自动滚到这一行并闪三下高亮（文件不存在会提示，不会自动开始下载）
- **传输可取消**：上传 / 下载均可中途取消（危险操作统一走页内确认框，不用浏览器原生弹窗），临时文件自动清理（启动时也会清扫超过 24 小时的残留上传，逐条记日志）

## 目录说明

| 路径 | 用途 |
|---|---|
| `assets/` | README 用的界面截图（不参与运行时） |
| `clipboards/messages.db` | 留言板（SQLite，WAL；开着库时同目录会有 `-wal` / `-shm` 附属文件）。旧的 `clipboards/<用户名>.txt` 已不再被读取，改名 `.migrated` 留在原地（旧文本备份；其内容不在当前数据库里，仅此一份） |
| `files/` | 共享文件库（可含子目录，全员可见）；`.uploads/<file_id>/` 为上传临时目录（`data.bin` 按片偏移写入，`meta.json` 记录相对路径、大小、上传人与已收分片，24h 自动清扫）；`.index.json` 为文件索引（校验码、大小、修改时间、上传人、客户端修改时间，键是相对路径）；`.qfs-shared` 是旧「按用户名分目录」布局的一次性迁移标记 |
| `files/.zips/` | 目录打包产物（`<job_id>.zip`）与登记表 `registry.json`；24 小时清扫，被下载占用的旧文件留给定时清扫重试 |
| `<文件库>/.logs/app.log` | 运行日志（20MB × 5 滚动；跟存储目录走，默认 `<下载目录>/qfs/.logs/app.log`） |
| [`review-issues.md`](review-issues.md) | 问题清单：状态总表 + 已完结表 + 待实施正文（问题 / 解决方案 / 重要性 / 影响评估） |
| [`review-p2.md`](review-p2.md) | 评审判定为"理论风险、不修"的报备清单 |
| [`docs/`](docs/) | 按日期归档的改动记录（问题 / 原因 / 解决方法 / 日期，含实测验证），如 [`docs/2026-10-26.md`](docs/2026-10-26.md) |
| [`docs/todo.md`](docs/todo.md) | 尚未排期的待办：影响力（让别人搜得到、看得懂、试得快）+ 同类项目借鉴清单 |

## 注意事项

- 用户名限 1~20 个字符，只能是字母 / 数字 / 下划线 / 连字符 / 中文，**不含空格和点**；用户名只记录「这个文件是谁传的」，不再作为存储目录；旧版本按用户名分的目录会在首次启动时自动并入共享文件库（重名文件自动加时间戳，不删任何用户文件）
- 目录上传不保留空文件夹（浏览器不会把它们交给页面）；目录与文件名每段 ≤200 字符、总相对路径 ≤200 字符、层级 ≤32，避免撞上 Windows 260 路径上限
- 端口固定 5000，启动时若发现已被占用（多半是旧实例没关）会拒绝启动并提示排查命令
- 局域网 HTTP 下浏览器禁用剪贴板 API 等安全特性，页面已做 `execCommand` 兜底
- 程序放在普通用户目录即可，不建议放进 `C:\Program Files`：那里写入 `files/` 需要管理员权限，上传会失败
- 首次运行时 Windows 可能弹出防火墙授权，请选「允许访问」（至少勾选「专用网络」），否则同一局域网的手机 / 电脑连不上

## 安全边界（部署前请读这一段）

本服务**设计上就是无鉴权的局域网内部工具**，不是面向公网的产品。它防不住任何已经在同一网络里的人：

- **没有任何登录 / 权限校验**：同网段设备只要知道服务端 IP 和端口 5000，就能打开页面、看到并下载**所有用户**上传的文件（用户名不是密码，任何人可以填任何用户名）。
- **不要暴露到公网**：不要做端口转发 / 反向代理 / NAT 穿透 / 放 DMZ，也不要在公共 Wi-Fi、机房共享网段上裸跑。需要跨网传输请换用带端到端加密的工具（如 croc、magic-wormhole）。
- **传输不加密**：局域网 HTTP 明文，链路抓包即可还原内容与文件名。
- **留言板是全员的**：所有人可见，「删除」只能删自己发的那条；但用户名是自填的，这条限制只是界面上的约定，不是安全边界。
- **文件落盘不加密**：`files/` 就是服务器上的普通目录（子目录同理），服务器上的任何账号都能直接读到；`.zips/` 里的打包产物也一样。想对页面隐藏某个文件，给它加个点前缀即可（`safe_filename` 拒绝点前缀名，列表与下载接口都取不到）。
- **下载会留审计日志**：每次下载（含整目录 zip）在 `.logs/app.log`（文件库目录下）记录访问 IP、用户名和浏览器会话 token（16 位随机串，只用于把同一台设备的多次下载串起来，不是登录凭据）；手工 curl 不带 token 时记 `-`。

结论：**只在你自己信任的局域网里用**。加鉴权、加加密不在本项目的取舍范围内，这条边界不会通过加功能来改变。

## 许可证

MIT，见 `LICENSE`。内置的离线二维码库 `static/js/vendor/qrcode.js` 版权归 Kazuhiko Arase（MIT），其声明随文件保留。

页面自托管的三款字体（`static/fonts/`）按各自授权随本项目分发，条款全文见 [`static/fonts/LICENSES.md`](static/fonts/LICENSES.md)：

- **Space Grotesk、Cormorant Garamond、Cascadia Code**：SIL Open Font License 1.1（Cascadia Code 另有 Microsoft 附加条款）。
- **霞鹜新致宋（LXGW Neo ZhiSong）**：衍生于 IPA 字体，按 [IPA Font License 1.0](https://opensource.org/licenses/ipa) 使用与分发。按该协议 FAQ §3.3.2，网站需提供让用户换回 IPA 原始字体的方法：如果你更希望看到 IPA 原始字体，可以用浏览器设置或扩展禁用/覆盖网页字体——Firefox 把 `about:config` 里的 `gfx.downloadable_fonts.enabled` 设为 `false` 即停用网页字体；Chrome / Edge 等可用 Stylus 一类扩展把页面字体强制为本地安装的 [IPAex明朝 / IPAmj明朝](https://moji.or.jp/ipafont/ipafontdownload)。其余字体均可通过同样的方式替换。
