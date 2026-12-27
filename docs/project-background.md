# 项目背景

来源：https://github.com/amyteq/at_wxclip/discussions/2 （项目介绍；讨论里用的是旧名 wxclip）

## 参考

- https://github.com/harrysun2006/WeChatVideoDownloader
- keystream 模块（讨论里称 decoder）：https://github.com/harrysun2006/WeChatVideoDownloader/blob/master/electron/decrypt.js

## 产品功能

- 开发一个 headless tool（with a light web server）and frontend as GUI
- 启动一个代理服务器并在 wechat for Linux app 中设置使用此代理
- 这样在 wechat 中播放此视频就能捕捉到请求地址
- 再经过 decoder 来解析出真实的下载地址
- 这样通过本 python tool 可以直接下载视频（不走代理）
- 视频可以进一步做截屏，文字提取，总结等操作

## 主要技术栈

- main tech stack: python + javascript / typescript
  - assumption: wechat running on linux box
  - python: implement a proxy server so we can capture the target links; also implement a server to serve admin and download dashboard
  - javascript: some frontend pages, also to decode the actual address of video contents

## 与参考实现核对后的更正（2026-09-11）

已逐行读过 `harrysun2006/WeChatVideoDownloader`（v2.0.1，上游 lecepin）的 `electron/` 全部代码，并在本机用纯 Node v24 跑过 `decrypt.js`。上面讨论原文里有两处与代码不符，**以代码为准**：

1. **「再经过 decoder 来解析出真实的下载地址」** —— 不对。下载地址不需要解析，它直接来自 JSAPI 响应里的 `media[0].url + media[0].url_token`。`decrypt.js` 做的是另一件事：用 `decode_key` 生成 keystream，**解密已下载文件的头部**。decoder 在下载之后，不在下载之前。
2. **「在 wechat 中播放此视频就能捕捉到请求地址」** —— 不够。光有地址下载到的文件前 128 KiB 是密文。参考实现之所以要注入脚本，就是因为 `decode_key` 不出现在任何网络请求里，只出现在 `WeixinJSBridge` 的 JSAPI 响应中。

### 参考实现的真实流程

| 步骤 | 代码位置 | 做什么 |
|------|----------|--------|
| 代理 | `electron/proxyServer.js` | `hoxy` MITM 代理，带自签 CA（`public/keys/`） |
| 注入点 1 | 同上，`channels.weixin.qq.com` | 改写 `/web/pages/feed` 响应，在 `</body>` 前插入 `<script src="//res.wx.qq.com/.../wvds.inject.js">` |
| 注入点 2 | 同上，`res.wx.qq.com` | 该脚本 URL 的响应体被整体替换成自己的 `injection_script` |
| 抓取 | 注入脚本 | hook `window.WeixinJSBridge.invoke`，在回调里筛 `err_msg` 含 `H5ExtTransfer:ok`（Win）/ `finderH5ExtTransfer:ok`（Mac），解析 `jsapi_resp.resp_json` 取 `object.object_desc.media[0]` 的 `decode_key`、`url`、`url_token`、`file_size`，外加 `description` 与 `nickname` |
| 回传 | 注入脚本 → 代理 | POST 到哨兵域名 `https://aaaa.com`，代理以 `phase:'request'` 拦下并经 IPC `VIDEO_CAPTURE` 交给界面 |
| 下载 | `electron/utils.js` | `axios.get(url, {responseType:'stream'})` + 桌面版 Chrome UA，**不走代理** |
| 解密 | `electron/utils.js` + `decrypt.js` | 流经 `xorTransform`：前 `131072` 字节与 keystream 逐字节 XOR，其后原样透传，写入 `<savePath>/<fileName>.mp4` |
| CA 安装 | `electron/cert.js` | Windows 用 `w_c.exe -c -add ... -s root`；macOS 把 `sudo security add-trusted-cert` 命令复制到剪贴板让人手动执行 |
| 代理设置 | `electron/setProxy.js` | macOS `networksetup -setsecurewebproxy`；否则写 Windows 注册表 `HKCU\...\Internet Settings`。**没有 Linux 分支** |

### `decrypt.js` 实测结论

- 它是 **Emscripten 产物**，5.2 MB，wasm 以 base64 内嵌在 `wasmData` 变量里（`wasmBinaryFile` 为空），`ENVIRONMENT_IS_NODE = true`，只导出一个 `getDecryptionArray`。
- 内部：`new Module.WxIsaac64(seed)` → `.generate(131072)` → 取出 heap 上的字节并 **reverse()** 后返回 `Uint8Array`。即 **ISAAC64 keystream，131072 字节（128 KiB）**。
- **可以脱离 Electron**：在纯 Node v24 里 import 即用，无任何 Electron 依赖。
- 运行时是**异步初始化**的：import 后立刻调用会抛 `Module.WxIsaac64 is not a constructor`，要等运行时就绪（等待或挂 `onRuntimeInitialized`）。
- **seed 必须是字符串**：wasm 侧签名是 `std::string`，传 number 直接抛 `Cannot pass non-string to std::string`。
- **精度陷阱**：`decode_key` 是 64 位整数，一旦被当成 JS number 解析就会静默丢精度。实测 `"13835058055282163712"` 与 number 化后的 `"13835058055282164000"` 生成的 keystream 毫无关系，且不会报错。全程当字符串传。
- 同一 seed 输出确定、不同 seed 输出不同，可以作为移植到 Python 的黄金样本。

## 本机 Linux 客户端的实测形态（2026-09-11，M0）

`flatpak info com.tencent.WeChat` + `pgrep -af wechat` 看到的：

- WeChat 是 **Flatpak 包**：`com.tencent.WeChat` 4.0.1.11，runtime `org.freedesktop.Platform 25.08`；沙箱权限只有 `shared=ipc;network`、`sockets=pulseaudio;x11`、`filesystems=xdg-download:ro`。**它没有宿主机家目录的访问权**，HOME 实际落在 `~/.var/app/com.tencent.WeChat/`。同机还装了 `wechat-bin`（`/opt/wechat`），当前运行的是 Flatpak 那个。
- 视频号相关的渲染跑在 `RadiumWMPF/runtime/WeChatAppEx` 这组进程里，进程参数是 Chromium 的（`network.mojom.NetworkService`、`gpu-process`、`--enable-features=...`），UA 片段为 `MicroMessenger/7.0.20.1781(0x6700143B) ... UnifiedPCLinuxWechat(0xf274010b)`。**即 webview 是 Chromium 内核**，这是注入路线在 Linux 上还有戏的原因。
- 因此 CA 的信任位置和 Win/Mac 都不一样。Flatpak 沙箱的 `/etc/pki` 来自 runtime 自带的证书包，**宿主机 `update-ca-trust` 装进去的 CA 它看不到**；`wx-dlh ca --install`（shell 版 `scripts/trust-ca.sh`）覆盖了沙箱 NSS / 用户 NSS / 系统信任库三处，这对**主进程**有效。但 webview 不吃这一套 —— 它的根证书是编译在二进制里的，见下面那一节。
- **应用内代理设置可用**（issue #4 的截图）。Flatpak 默认 `shared=network`，和宿主机共享网络命名空间，所以沙箱内的 `127.0.0.1:8899` 就是宿主机上的代理。**但它只作用于主进程**：`WeChatAppEx` 的 renderer 进程既无 `--proxy-server` 参数也无 proxy 环境变量，webview 直连（2026-09-11 实测，下面第 2 条）。
- 主进程的网络长这样：`sgshort.wechat.com:80` 上大量 `POST /mmtls/<id>`（mmtls 套在 HTTP 里，body 不可读），加上 `wx.qlogo.cn`、`mmhead.c2c.wechat.com`、`dl.wechat.com`、`inews.gtimg.com` 的普通 HTTPS。**host 是 `*.wechat.com`，不是参考实现那套 `*.weixin.qq.com`。**
- **本地 CA 会被接受**：上面那些 HTTPS 全部被成功 MITM 出明文，一次 TLS 失败都没有（CA 装在沙箱内的 NSS 库里，见 `wx_dlh/trust.py`）。注意这说的是**主进程**；webview 的证书校验是另一条路，见下。
- **Flatpak 家目录只持久化 metadata 列出的子目录**：WeChat 是 `.xwechat` 和 `xwechat_files`。往 `~/.var/app/com.tencent.WeChat/.pki/nssdb` 写证书**不会**被应用看到，因为沙箱里的 `$HOME/.pki` 压根没挂载。必须 `flatpak override --user com.tencent.WeChat --persist=.pki`。这个坑完全静默：certutil 全部成功，应用照样报 `tls alert certificate unknown`（webview 上显示「您的连接不是私密连接」）。
- **webview 的代理只能靠环境变量**：应用内设置管不到它，`flatpak override --env=http_proxy=…` 之后 renderer 进程才带上代理（2026-09-11 实测，进程 environ 里能看到）。桌面图标/托盘启动走的是 systemd app scope，终端里 `flatpak run --env=…` 那一次性写法对它无效，所以要用 override。

### webview 的证书校验：根证书编译在二进制里（2026-09-11 定论）

第二轮把 webview 塞进代理之后，页面仍然报「您的连接不是私密连接」，代理侧是 `Client TLS handshake failed … does not trust the proxy's certificate`。把三处信任库都装上、并用 `--persist=.pki` 确认沙箱里能看到 `cert9.db` 之后依然如此。逐项排查的结论是 **这条路走不通，而且是设计如此**：

- `WeChatAppEx` 是 **Chromium 122.0.6261.156**（2024-12 构建），二进制里带着 `Chrome Root Store`、`chrome_root_store` 以及一批公共根 CA 的名字（`DigiCert Global Root`、`GlobalSign Root CA`、`ISRG Root X1` …）——**它自带一份根证书列表**。
- 真正做校验的那个进程**从来没打开过 NSS 数据库**：`network.mojom.NetworkService` 进程的 `/proc/<pid>/maps` 里只有 `libnss3`/`libnssutil3`，**没有 `libsoftokn3`（sql 数据库后端）也没有 `libnssckbi`（内置根模块）**。只有 browser 进程加载了完整的 NSS 栈并打开着 `$HOME/.pki/nssdb/{cert9,key4}.db`（那是给客户端证书用的）。
- 所以 `~/.pki/nssdb`、系统信任库、p11-kit（沙箱里 `libnssckbi.so → load-p11-kit-trust.so`）对 webview 全部无效。**Linux 上不存在「把 CA 装到某处让 webview 信任」的办法。**
- 证书本身没问题，已逐项排除：CA 指纹与代理实际签发的一致、叶证书 367 天（未超 Chromium 的 398 天上限）、SAN 与 EKU 正确。
- 参考实现在 Win/Mac 能成，是因为 Chromium 在那两个平台上会去查操作系统的信任库；换成自带根证书列表的构建就不会。

**出路是 `--ignore-certificate-errors-spki-list=<base64(sha256(SPKI))>`**：这个 switch 在二进制里存在，只放行我们这一个公钥，比整体关掉证书校验窄得多。但 webview 的命令行是 `RadiumWMPF/host/libwmpf_host_export.so` 拼的，它不读任何环境变量或配置文件来追加参数（上面那些 switch 名字在这个 .so 里一个都搜不到），所以只能在 exec 的那一刻插进去 —— 这就是 `scripts/appex-flags-preload.c`（LD_PRELOAD 钩 `execv`/`execve`/`execvp`/`posix_spawn`，只对程序名为 `WeChatAppEx` 的 exec 追加参数，并且不重复追加）。

**已实测生效**（2026-09-11 15:01 重启后）：`--ignore-certificate-errors-spki-list=<我们的 SPKI>` 同时出现在 browser 进程和 `network.mojom.NetworkService` 进程的 cmdline 里，视频号页面正常打开，注入脚本落地，`decode_key` 拿到手。

顺带记下两件事：WeChat **不在磁盘上留视频缓存**（播完一段后在 `~/xwechat_files`、`~/.xwechat` 里找不到任何近期写入的大文件），所以没有「直接读缓存文件」这条捷径；`--remote-debugging-port` 在二进制里也存在，同一个 LD_PRELOAD 机制可以打开它，届时能用 CDP 直接注入、完全不需要 MITM，但那会开一个调试端口，非必要不开。

## Windows 客户端

**Windows 是 1.0.0 的目标平台，原生安装已验证。** 2026-12-27 的实测抓到了视频，下载和播放也都成功。TLS 信任一项按 [#57](https://github.com/amyteq/at_wxclip/issues/57) 修改后的判据也通过。在 WSL 里运行 `wx-dlh` 还没有验证。原生安装请参阅 [Windows 代理设置与验证步骤](cross-platform-verification.md#windows)。

- **报告：** [#11 的 Windows 实测](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8122830172)只覆盖一台 Windows 11（x64）电脑和一个微信版本（4.1.15.12）。所测版本 `f6aa298` 的代理、注入脚本、下载器和解密代码与合并后的 `cc7a722` 相同，`capture` 的排队逻辑之后有小改动。代理只在微信内设置，系统代理保持关闭。证书装在 `LocalMachine\Root`，默认的 `CurrentUser\Root` 没有测过。
- **客户端类型：** 视频号使用微信自带的本地包（liteapp），与 macOS 微信 4.2.1 相同。
- **通过的检查：** 路由、注入、抓取（3 条）、下载与解密，视频是 H.264，音频是 AAC。
- **TLS 信任：** 解密脚本 7 次都成功加载并改写。`res.wx.qq.com` 另有 2 次握手由微信中断，约 1 秒后恢复正常。
- **本地播放：** 机主确认下载的视频有画面、有声音。
- **已知问题：** 抓到的 3 条视频都没有标题，见 [#56](https://github.com/amyteq/at_wxclip/issues/56)。另有 4 条视频经过代理但没有抓到，每条都只有 2 次请求，取的都是视频开头，符合预加载的特征。[#55 复测](https://github.com/amyteq/at_wxclip/issues/55#issuecomment-8129667437)时打开或播放的 3 条视频都有抓取记录。上次没抓到的 4 条中，1 条在这次点开后就抓到了，另外 3 条没有逐条复测。2026-12-27（UTC）复测时有 1 条视频的链接和密钥对不上，下载后无法播放，见 [#68](https://github.com/amyteq/at_wxclip/issues/68)。

### Windows 参考实现的历史做法

以下是参考实现的源码记录。使用 wx-dlh 无需修改系统代理。

- **代理设置**：写注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyServer`（`REG_SZ`，`host:port`）与 `ProxyEnable`（`REG_DWORD` 1），即 WinINET 那一套。撤销只把 `ProxyEnable` 写 0，`ProxyServer` 留着；也不发 `INTERNET_OPTION_SETTINGS_CHANGED` 通知已经跑着的进程。
- **CA 安装**：`public/w_c.exe -c -add <cert> -s root`（`certmgr.exe` 的参数形状），装进**当前用户**的 Root 存储，不需要管理员；判定是 stdout 里有 `Succeeded`。

## macOS 客户端

**macOS 是 1.0.0 的目标平台，原生安装已验证。** [#46 的修复](https://github.com/amyteq/at_wxclip/issues/46#issuecomment-8122180566)随 [PR #50](https://github.com/amyteq/at_wxclip/pull/50) 合并后，机主在 `18eed27` 上复测，抓取、下载、解密和本地播放均成功。操作见 [macOS 代理设置与验证步骤](cross-platform-verification.md#macos)。

- **报告**　2026-12-27（UTC），机主在 macOS 26.4.1（Apple M5，arm64）、微信 4.2.1 上原生运行 `wx-dlh capture`，见 [#11 的 macOS 复测](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8131564470)。未比较 Intel 机型。
- **路由与客户端**　只在微信登录窗口的设置齿轮里手动设置 HTTP 代理，系统代理关闭，无 PAC。视频号使用微信自带的本地包（liteapp），没有来自 `channels.weixin.qq.com` 的 HTML 页面。
- **TLS 信任**　复测前，登录钥匙串和系统钥匙串都已信任同一张测试证书。未单独测试任一钥匙串，也未验证安装命令或核对微信实际查询的库。`res.wx.qq.com` 没有握手中断，`worker_release.js` 的 7 次响应均为 200 且带钩子。另一个视频 CDN 主机有 1 次握手中断，随后同一主机恢复响应。
- **注入与抓取**　解密 Worker 回传 6 条 `probe`，抓到 6 条 `decrypt-worker:CUT` 记录。`decode_key` 是 8 至 10 位十进制字符串，`err_msg` 为空，均无标题。
- **下载与播放**　6 条都下载并解密成功，视频为 H.264，音频为 AAC，FFmpeg 完整解码无错误。面板下载的 2 个文件与 `capture` 下载的对应文件逐字节相同。机主确认本地播放时长、画面和声音正常。
- **预加载**　机主播放了 3 条，抓到 6 条。另有 13 条视频各只有 1 或 2 次请求经过代理，没有抓取记录。仅凭这些数字无法判断是否漏抓了已播放的视频。
- **未测范围**　本次未在实机验证 [#68 的旧链接自动恢复](https://github.com/amyteq/at_wxclip/issues/68)，也未测试 [#53 的宿主机微信连接容器代理](https://github.com/amyteq/at_wxclip/issues/53)。

### macOS 早期实测与原型

[#11 的早期记录](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8121573693)区分了两次运行，均不计入合并后的复测。

- **`ccc2141` 抓取失败。** 2026-12-27，在 macOS 26.4.1（arm64）和微信 4.2.1 上，请求到达了代理，TLS 验证通过，登录钥匙串和系统钥匙串里都装了证书。视频号使用微信自带的本地包（liteapp），没有页面 HTML 经过代理，导致页面注入失败。该次未测试播放。
- **原型单独测试成功。** 机主确认回放时有声音。

### macOS 参考实现的历史做法

以下是参考实现的源码记录。使用 wx-dlh 无需修改系统代理。

- 参考实现用 `networksetup -setsecurewebproxy` 设置系统 HTTPS 代理。`getinfo` 缺少连字符，且筛选 IP 地址的正则表达式使用了非标准转义，可能导致它找不到网络服务。详见[源码分析](cross-platform-verification.md#macos-参考实现的历史做法)。
- 参考实现把 `sudo security add-trusted-cert` 命令复制到剪贴板，提示用户手动将 CA 装入系统钥匙串。

## 待确认的前提

以下几点会直接影响设计，动手前先确认（M0 spike 的内容，操作步骤见 `docs/M0-runbook.md`）：

1. ~~**Linux 版 WeChat 能不能被 MITM**~~ —— **分两半，已确认**（2026-09-11）。**主进程可以**：应用内代理设置生效，CA 装进 Flatpak 沙箱的 NSS 库后客户端接受本地证书，HTTPS 被解出明文。**webview 不行 —— 靠装 CA 永远不行**，它的根证书编译在二进制里（见上一节），只能用 `--ignore-certificate-errors-spki-list` 放行我们的公钥。
2. ~~**Linux 客户端的视频号是不是同一条 H5 路径**~~ —— **已确认是**，而且 URL 与参考实现一致：webview 打开过 `https://channels.weixin.qq.com/web/pages/feed?oid=…&nid=…&context_id=…&entrance_id=1002&exportkey=…`，标题「视频号」，并落了 `channels.weixin.qq.com` 的 cookie。证据是 WeChat 自己的 Chromium profile：`~/.var/app/com.tencent.WeChat/.xwechat/radium/web/profiles/multitab_<hash>/{History,Cookies}`。**这意味着注入路线在 Linux 上成立，项目性质不变（M）。**
3. ~~**怎么把 webview 也塞进代理**~~ —— **已确认：环境变量可行**。`flatpak override --env=http_proxy=…` 之后 webview 确实来连代理（代理日志里出现了 `channels.weixin.qq.com`、`mp.weixin.qq.com` 的 TLS 握手尝试）。注意桌面图标/托盘启动走 systemd app scope，`flatpak run --env=…` 那种一次性写法对它无效，必须用 override。路由通了以后卡住的是证书信任，那是上一节的事。
4. ~~**页面进得去之后，`window.WeixinJSBridge` 在不在、可不可 hook**~~ —— **已确认，在且可 hook**（2026-09-11）。回传的 `probe` 里 `has_bridge: true`、`hooked: true`，`hook` 里 `has_invoke: true`、`has_on: true`。注入进的是 `channels.weixin.qq.com/web/pages/home`。
5. ~~**`err_msg` 在 Linux 上的字符串**~~ —— **已记录，是个混血**（2026-09-11）：api 名跟 macOS 一样是 `finderH5ExtTransfer`，而 `err_msg` 跟 Windows 一样是 `H5ExtTransfer:ok`。对得上 UA 里同时出现 `WindowsWechat` 和 `UnifiedPCLinuxWechat`。脱敏样本见 `evals/jsapi-response-linux-20260911.md`。另外 `decode_key` 在 Linux 上是**带引号的字符串**、**8–10 位**十进制（不是参考实现样本里那种 20 位 64 位整数），62/62 条都是。防护不撤：换回裸数字就会静默丢精度。
6. **QUIC/HTTP3 会不会绕过 HTTP 代理** —— Chromium 内核有这个可能，代理侧只能靠 `captures/traffic-*.jsonl` 里 host 异常稀少来发现。
7. ~~**视频在 xrdp 下能不能播**~~ —— **能播**（2026-09-11 重启 WeChat 后实测）。第一轮播不出来大概率是代理把主进程的 mmtls 长连接（`*.wechat.com`）也拦了，现在这些 host 进了 `DEFAULT_IGNORE_HOSTS`，并且大 body 改为流式转发。纯软件渲染（`--use-gl=angle --use-angle=swiftshader-webgl`）不影响播放。
8. ~~**媒体是整段文件还是分片**~~ —— **整段文件，已实测跑通**（2026-09-11）。`media[]` 每条给一个 `download_url`（`url` + `url_token`）和 `file_size`，没有 m3u8/m4s 清单；下载字节数与 `file_size` 完全一致，XOR 掉前 128 KiB 后是标准 `ftyp`/`isom` 头，`ffprobe` 认出 h264 1080x2344 + aac 7.48s，`ffmpeg -f null -` 全解零报错。注意一个 `capture` 事件里 `media[]` 有多条（本次每次 8 条），`file_size` 跨度 3.8 MB–585 MB，所以下载要流式 + 进度，不能整块读进内存。
9. 截屏与文字提取的落地方式（ffmpeg + OCR 引擎）与是否需要本地模型。

## Android 13 平板路线 spike（2026-10-12，登录前受阻）

[#27](https://github.com/amyteq/at_wxclip/issues/27) 验证 Android 平板能否作为 [#26 gateway](https://github.com/amyteq/at_wxclip/issues/26) 的客户端。实测命令、镜像与 APK 校验值见 [#30 的 runbook](https://github.com/amyteq/at_wxclip/issues/30)，owner 亲自复查的步骤见 [Redroid 手动测试清单](redroid-manual-test.md)。owner 已在 [#26 的提议](https://github.com/amyteq/at_wxclip/issues/26#issuecomment-6117208871) 确认设备槽规则：手机、平板、电脑各一台，同类只能同时在线一台。2026-10-12 的 Android 13 测试未能通过登录确认设备类别。

- 步骤①：当前 `7.2.4-arch1-2` 的 Rust binder 能启动 redroid Android 13，ABI 包含 `arm64-v8a`。但官方 WeChat 8.0.79 在登录前崩溃，栈涉及 `libndk_translation.so` 与 `libowl.so`；关闭代理仍复现。默认、Lenovo（model 实际被截断）与 SM-X610 参数均未进入登录。官方 Android 13 Google APIs x86_64 AVD revision 17 能启动，但没有 ARM 翻译，APK 安装报 `INSTALL_FAILED_NO_MATCHING_ABIS`；官网 ARM32 兼容包 8.0.42 在独立 redroid data 上也因本地库 ABI 错误不能运行。owner 后续要求的 `budtmo/docker-android:emulator_13.0` / Pixel C 实测同样使用 r17 x86_64 guest，安装 8.0.79 明确报 ABI 不匹配；另观察到 6 GiB 上限下的 OOM 及镜像重启脚本错误，未进入登录。
- 步骤②：尚未进入，不能据此断言 Android 视频号是否存在 H5 页面或 `WeixinJSBridge`。
- 步骤③：尚未进入，没有获取 `decode_key`，也没有证明「只有 app hook 才能获取」，因此没有创建 hook 决策 issue。

Android 系统信任库的独立 HTTPS 验证通过；这不等于 WeChat 已接受该 CA。D1：2026-10-12 实测的 Android 13 组合不可用；更广泛的 pad 路线未决。该轮测试停在步骤①登录前，当时需要一个能稳定运行原版 WeChat 的 Android 13 / ARM64 环境，再由 owner 扫码验证设备身份与电脑共存。不能把基础 Android 启动或默认 CA 验证通过等同于 gateway 路线可用，也没有由此验证容器化 Linux gateway。

**[2026-12-27 复测](https://github.com/amyteq/at_wxclip/issues/27#issuecomment-8120471595)确认，原版微信在实体 Galaxy 平板上能稳定启动并播放视频号。** 这台平板运行 Android 14，安装的是 Google Play 版微信 8.0.80。机主此前已亲自登录，本轮打开微信时仍处于登录状态，未重新登录。机主授权智能体通过 USB 调试启动微信并控制播放。热启动后观察 32 秒，冷启动后观察 40 秒，均未退出、重启或卡在启动页。机主确认微信将设备识别为平板，平板、手机和原电脑同时在线，原电脑能正常打开会话。

从「发现」页进入视频号后，暂停和继续播放均正常，没有黑屏、卡住或报错。画面随时间持续变化，据此判断播放进度正常，未单独读取进度条。扬声器输出依据系统读数判断，未录音。媒体音量非零，播放时扬声器通道的信号持续变化，暂停后系统显示播放已停止。

此次播放结果仅适用于这台平板和上述版本，不能推及 Redroid、模拟器或其他版本，2026-10-12 的 Android 13 结论不变。本轮未验证能否抓取、视频号是否使用 H5 页面或 `WeixinJSBridge`，也未验证容器化 Linux gateway 是否可用。#26 的客户端不由这次结果决定：机主于 2026-12-27 在 [#26](https://github.com/amyteq/at_wxclip/issues/26) 选定容器化的 Linux 版微信。
