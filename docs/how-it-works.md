# 工作原理和技术栈

机制以参考实现 [`WeChatVideoDownloader`](https://github.com/harrysun2006/WeChatVideoDownloader) 的代码为准（已逐行核对，见 `docs/project-background.md`）：

```text
① WeChat 打开视频号页面
        │
        ▼
② wx-dlh MITM 代理（必须安装并信任本地 CA，否则看不到 HTTPS 内容）
        ├── 改写 channels.weixin.qq.com 的 HTML 响应，在 </body> 前注入一个 <script>
        ├── 脚本走页面同源 /__wx-dlh/inject.js，由代理自己应答
        │   （参考实现是顶替 res.wx.qq.com 上某个脚本的响应体）
        └── 视频号页面是微信自带的本地包时（macOS 微信 4.2.1）没有 HTML 可改，
            改在它从 res.wx.qq.com 加载的解密脚本前面加钩子
        │
        ▼
③ 网页脚本 hook window.WeixinJSBridge.invoke，从 JSAPI 响应里取出每条
   media[] 的 url + url_token、decode_key、file_size、描述、作者
   （实测一次 capture 带 8 条，不是一条；参考实现只取 media[0]）
   解密 Worker 的钩子从 CUT 消息里取单个视频的链接、decode_key 和文件大小
        │
        ▼
④ 网页同源 POST 到 /__wx-dlh/capture，解密 Worker 跨源 POST 到 https://res.wx.qq.com/__wx-dlh/capture，两种请求都由代理拦截，不转发给上游。
   （参考实现用哨兵域名 aaaa.com 做这件事）
        │
        ▼
⑤ 默认直连 CDN 下载，可另指定出站代理
        │
        ▼
⑥ 以 decode_key 为种子生成 ISAAC64 keystream（131072 字节 = 128 KiB），
   XOR 掉文件的前 128 KiB，其余字节原样保留 → 可播放的 mp4
        │
        ▼
⑦ 截屏 / 文字提取 / 内容总结
```

### 三个容易搞错的地方

1. **decoder 不是「解析真实下载地址」，而是解密已下载文件的头部。** 下载地址本身不需要解析，它就是 JSAPI 响应里的 `url + url_token`；`decrypt.js` 只负责用 `decode_key` 生成 keystream。项目介绍讨论里「再经过 decoder 来解析出真实的下载地址」这句话与参考实现的代码不一致，以代码为准。
2. **只被动抓 URL 是不够的。** 网页脚本从 `WeixinJSBridge` 的 JSAPI 响应里读 `decode_key`，解密 Worker 的钩子从 `CUT` 消息里读它。拿到 URL 却没有 `decode_key`，下载到的文件前 128 KiB 是密文，播不了。
3. **`decode_key` 全程当字符串传。** 它是 64 位整数，wasm 侧签名是 `std::string`；一旦被当成 JS number 解析就会丢精度，keystream 完全不同而且不会报错。实测 `13835058055282163712` 与其 number 化后的 `13835058055282164000` 生成的 keystream 毫无关系。

## 技术栈

- **Python**：MITM 代理（注入 + 抓取 `decode_key`）、keystream、直连下载、XOR 解密、以及提供管理与下载面板的 web server。运行时**只有一个第三方依赖** `mitmproxy`（代理与 CA），其余都是标准库：下载走 `urllib`，面板走 `http.server`
- **JavaScript**：注入到视频号页面里的 hook 脚本 `web/inject.js`，和加在微信解密脚本前面的 `web/worker-hook.js`
- [1.0.0 的目标平台](https://github.com/amyteq/at_wxclip/issues/11#issuecomment-8113179232)包括 Linux、Windows 和 macOS。**三个平台的原生安装均已验证**，WSL 未验证。

每个平台都要确认微信是否使用代理、是否信任本地 CA。在 WSL 里运行 `wx-dlh` 时，微信在 Windows 宿主机上，`wx-dlh ca` 默认使用 Windows 的证书库。这种用法还没有验证，`wx-dlh proxy` 和 `wx-dlh capture` 会提示。各平台的验证进度见 [#11](https://github.com/amyteq/at_wxclip/issues/11)。

**keystream 不再需要 Node。** 参考实现把它交给 `decrypt.js`（5.2 MB 的 Emscripten 产物，wasm 以 base64 内嵌，导出 `getDecryptionArray(seedString)`）；M1 把它认出来是标准 ISAAC64，用 `decode_key` 作种子填进结果数组第 0 槽，每个 64 位字按**大端**吐出 131072 字节。`wx_dlh/keystream.py` 就是这个算法的 Python 实现，和 `decrypt.js` 的输出**逐字节一致**——`evals/README.md` 的黄金样本表由 `decrypt.js` 生成，`tests/test_keystream.py` 每次都比对，`tools/keystream-golden.mjs` 可以重新生成这张表并顺手校验移植版。
