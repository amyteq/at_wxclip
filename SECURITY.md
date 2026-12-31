# 安全政策

**简体中文** · [English](#security-policy)

wx-dlh 会在你的电脑上安装一张证书并截取微信的部分流量，所以安全问题请私下报告，不要公开细节。

## 怎么报告

打开仓库的 [Security 页](https://github.com/amyteq/at_wxclip/security)，点「Report a vulnerability」。看不到这个按钮时，请开一条普通 issue，只写「有安全问题要私下报告」，等维护者联系你。

请写明版本或提交、操作系统、复现步骤和可能的影响。**不要附上** `decode_key`、视频链接、`captures/` 里的文件、CA 私钥、登录二维码或聊天截图，用虚构的数据代替。

## 哪些算安全问题

- 证书私钥被读出、上传，或以过宽的权限保存。
- 其他程序、网页或局域网里的设备能驱使代理或面板下载、读取或改动文件。
- 代理截取了超出视频请求的账号数据，或把数据发到本机以外。
- 安装或卸载证书时改动了别的证书。

微信更新后抓不到视频、下载失败这类问题，请直接开普通 issue。

## 支持的版本

只修复 `main` 分支和最新发布的版本。这是个人维护的项目，不承诺回复时间，也没有奖金。

## 使用时的安全提醒

- 证书只信任自己电脑上生成的那一张，不要安装别人发来的证书，也不要把 `~/.config/wx-dlh/ca` 里的私钥给别人。
- 代理和面板都没有登录验证，请保持默认的 `127.0.0.1`，不要开放给局域网。
- 不再使用时，关闭微信里的代理，并运行 `wx-dlh ca --remove` 撤销证书。

---

# Security policy

wx-dlh installs a certificate on your computer and intercepts part of WeChat's traffic, so please report security problems privately.

**How to report.** Open the repository's [Security page](https://github.com/amyteq/at_wxclip/security) and choose Report a vulnerability. If you do not see that button, open an ordinary issue that says only that you have a security problem to report, and wait for a maintainer to contact you. Include the version or commit, your operating system, the steps to reproduce and the likely impact. **Do not attach** a `decode_key`, video links, files from `captures/`, the CA's private key, login QR codes or chat screenshots. Use made-up data instead.

**What counts.** The certificate's private key can be read or leaks. Another program, web page or device on the network can make the proxy or the dashboard download, read or change files. The proxy collects account data beyond video requests, or sends data off your computer. Installing or removing the certificate changes other certificates. If capturing stops working after a WeChat update, open an ordinary issue instead.

**Supported versions.** Fixes go to the `main` branch and the latest release only. One person maintains this project: there is no promised response time and no bounty.

**Staying safe.** Trust only the certificate generated on your own computer, and never share the private key in `~/.config/wx-dlh/ca`. Keep the proxy and the dashboard on the default `127.0.0.1`, because neither has a login. When you stop using wx-dlh, turn the proxy off in WeChat and run `wx-dlh ca --remove`.
