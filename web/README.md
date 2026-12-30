# web

两件事：注入脚本（网页用一个，解密 Worker 用一个），和 M2 起的 dashboard（keystream 自 M1 起在 Python 侧）。注意这里的职责和讨论里的描述不一样，见 `docs/project-background.md`：

1. 代理把网页注入脚本 `inject.js` 加到视频号 H5 页面里。脚本 hook `window.WeixinJSBridge.invoke`，从 JSAPI 响应里取出每一条 `media[]` 的 `url + url_token`、`decode_key`、`file_size`，回传给 wx-dlh（实测一次 8 条，参考实现只取 `media[0]`，选哪一条由 `wx-dlh capture --index/--all` 决定）。被动抓视频请求拿不到 `decode_key`。参考实现见 `electron/proxyServer.js` 里的 `injection_script`。

   实现上和参考实现有意不同的三点：脚本与回传都走**页面同源**的 `/__wx-dlh/*`（代理自己应答）；`decode_key` 用正则从响应**原文**里抠出来，绝不经过 `JSON.parse`（裸数字会静默变 float）；不靠 `err_msg` 筛选媒体响应，而是记录每一次 `invoke` 的 `err_msg`，靠响应里有没有 `decode_key` 判断 —— M0 之后已经知道 Linux 上是 `finderH5ExtTransfer` + `H5ExtTransfer:ok`（见 `evals/jsapi-response-linux-20260911.md`），但这条判据不改：它不依赖任何一个客户端的字符串。

   `__WX_DLH_CAPTURE_PATH__` / `__WX_DLH_VERSION__` / `__WX_DLH_INCLUDE_SNIPPET__` 三个占位符由 `wx_dlh.inject.hook_script()` 在服务时替换。改这个文件前后跑 `node tools/check-inject.mjs`（`make test` 在有 node 时会带上它）。

   **`worker-hook.js`** 管没有 HTML 可注入的客户端（macOS 微信 4.2.1 的视频号页面是微信自带的本地包，见 issue #46）：代理把它加在 `res.wx.qq.com` 上 `decrypt-video-core/<版本号>/worker_release.js` 的前面，从页面发给解密 Worker 的 `CUT` 消息里取链接、`seed`（就是 `decode_key`）和文件大小，回传格式和 `inject.js` 相同。它和微信自己的脚本拼在一个文件里，所以必须是 ASCII、不能抛异常，也不能给 `self.onmessage` 赋值（会被后面的脚本覆盖）。

   Worker 跳过两类 `CUT` 消息时会发出 `worker_skip` 诊断。`disableDecrypt` 为真值时只记 `unencrypted`，即使 `seed` 也无效。否则，消息有字符串地址，但 `seed` 缺失或不符合 1 至 20 位十进制数字字符串的要求时，记 `invalid_seed`。诊断正文只含事件类型、原因和累计次数，不含地址、令牌、密钥、原消息或客户端信息。

   每个 Worker 按原因分别计数，只在累计次数达到 2 的幂（1、2、4、8 等）时回传，发送失败不重试。终端显示 `[worker_skip] reason=invalid_seed count=2`，表示某个 Worker 已因该原因跳过两条消息。最后一次回传的计数可能低于实际次数。各次快照不能相加，也不能当作视频数或用来认定哪条视频漏抓。单凭没有诊断回传，无法判断脚本是否运行、消息是否到达或回传是否成功。

2. ~~**keystream 模块**~~ —— **M1 已经移到 Python**，`web/` 这边不再有它的位置。参考实现的 [`decrypt.js`](https://github.com/harrysun2006/WeChatVideoDownloader/blob/master/electron/decrypt.js)（5.2 MB Emscripten 产物，导出 `getDecryptionArray(seedString)` → 131072 字节 ISAAC64 keystream）里的算法就是标准 ISAAC64，已实现为 `wx_dlh/keystream.py`，输出逐字节一致。它现在只剩一个角色：`evals/README.md` 黄金样本表的来源，用 `tools/keystream-golden.mjs` 生成与比对。

3. **dashboard** —— `dashboard.html` + `dashboard.js`，由 `wx-dlh serve` 提供的管理与下载面板（`wx_dlh/server.py`）。原生 DOM，一个页面加一个脚本，没有框架、没有 CDN、没有构建步骤：它从 localhost 发出来、列的是隔壁目录里的文件，断网也该照样能用。

   两条不能破的规矩：**`decode_key` 永远是文本**（64 位整数，`Number()` 或任何算术都会静默丢精度，页面里用不到它的值）；**从 WeChat 页面来的文本一律走 `textContent` / `createElement`，不碰 `innerHTML`**（说明、昵称、文件名都属于此列）。

   `GET /api/state` 轮询面板，忙时每秒一次，闲时每 3 秒一次。`POST /api/download` 只回传已展示的捕获记录的裸 `url` 和是否重下的 `overwrite`。`GET /files/<name>` 用于播放或另存，支持 Range。`GET /pictures/<摘要>/<页码或 text>` 只提供已登记的图文。

   配置有效时，「本地视频和图文」增加流水线名称和成品 MP4 的临时 ID。页面用 `GET /api/workflow/state?ids=…` 查询当前页 1 至 50 个 ID（逗号分隔）的进度，包括面板单独登记的等待状态。点击「详情」才发 `GET /api/workflow/detail?video=…&pipeline=…`，只查看该视频和流水线各步的日志字段及本轮文字，不读取程序标准输出或错误输出。结果限本轮目录直接包含的普通 UTF-8 文本（`.md`、`.txt`、`.json`，每个最多 256 KiB），排除链接、隐藏文件、内部清单及备份。标题、诊断和结果一律按纯文本显示。

   勾选一个或多个成品后，`POST /api/workflow` 只提交 `pipeline`（配置名）、`videos`（按勾选顺序排列的 ID 数组）和 `mode`（`resume` 续跑或 `force` 全部重跑）。只执行机主配置的步骤，重复外部操作可能再次收费。受理返回 202，输入无效返回 400，文件或配置已变更、已有同一任务时返回 409，登记或启动失败返回 503。无配置时不请求流水线接口，配置错误只显示提示。

   独立进程与命令行共用运行锁。面板在配置旁的 `workflows/panel/` 记录请求和进程号，重启后不会重发。进程意外退出时显示受阻，可以重新提交。无法确认进程是否还在时保留等待状态。进度读取失败时，本页仍在列的视频保留上次进度和展开的详情。清空选择或提交成功后也是如此。

   面板再次受理同一视频、同一条流水线的请求后，旧的失败或受阻提示会消失。面板能确认这条流水线又运行了一次时，也会清除提示。提交时已经在跑的那次不算。找不到记录或无法判断时保留提示。如果提交时读不到状态文件，即使后来用命令行跑成功了，提示也可能保留到面板再次受理请求。返回 503 时恢复提交前的记录。磁盘写满导致恢复失败时，后台进程退出后可能显示受阻。

   替换视频后只显示新版进度，面板仍用旧版的运行记录判断提示是否过期。如果另一条流水线先运行，原流水线的运行记录会被清掉，旧提示可能重新出现。原流水线再运行一次，或面板再次受理这条流水线的请求后，旧提示就会消失。

   本机的 `workflows/batches/blocked.log` 按视频列出本批受阻的原因和出错位置。下一批写入时会覆盖它。接口不返回这些内容。进程突然退出或日志不可写时可能没有新记录。

   两个 POST 均先检查唯一的 `Host` 和 `Origin`。主机只接受 `localhost`、标准点分十进制 IPv4 回环地址或 `[::1]`，可带 1 至 65535 的十进制端口。`Origin` 须逐字等于 `http://` 加完整 `Host`，否则返回 403。Compose 回环发布和 SSH 本地转发都用浏览器看到的端口。此检查不提供身份认证。

构建工具与是否上 TypeScript：M2 的结论是都不要 —— 面板这个体量用原生 DOM 更省事，所以 `package.json` 和依赖仍然没有铺。真需要了再说。构建产物（`dist/`、`node_modules/`）不进 Git。
