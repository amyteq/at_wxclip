# 安装指南：代理装在 Docker，微信在本机

**简体中文** · [English](docker.en.md) · [其他方案](../../README.md#选择方案)

wx-dlh 的代理和面板在 Docker 里运行，微信照常装在电脑上。适合不想装 Python、已经在用 Docker 的人。**信任证书和设置微信代理仍要在电脑上做。**

可选入口。已有 wx-dlh 时，运行 `wx-dlh setup --check` 查看条件，运行 `wx-dlh setup` 选择本方案。向导不会启动容器。按下文手动操作无需在宿主机安装 Python。

| 项目 | 说明 |
|---|---|
| 系统和架构 | macOS（arm64）和 Windows 11（x64）各通过一轮测试。Linux 只用模拟请求测过，没有用真实微信播放。镜像在 amd64 和 Mac 的 arm64 上构建过 |
| 验证过的版本 | Docker Desktop 4.103.0，微信 4.2.1，2026-12-28 |
| 需要准备 | 能正常播放视频号的微信、git、[Docker Desktop](https://docs.docker.com/desktop/)。Linux 用 Docker Engine 加 Compose v2 |
| 会改动什么 | 电脑的证书库多一张本机生成的证书，微信里多一个 HTTP 代理设置。两项都可以撤销 |

1.0.0 没有承诺支持这种用法。

## 首次安装

1. 取得仓库并启动。第一次要构建镜像，会花一些时间。

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   mkdir -p ~/.config/wx-dlh/ca captures downloads processed   # 只有 Linux 需要
   docker compose up -d --build
   docker compose logs proxy      # 看到 listening on 即可
   ```

2. 让电脑信任容器生成的证书。

   - **macOS**　运行 `scripts/trust-ca.sh`，在弹出的密码框里输入密码。
   - **Windows**　在管理员 PowerShell 里运行：

     ```powershell
     certutil -addstore Root "$env:USERPROFILE\.config\wx-dlh\ca\mitmproxy-ca-cert.pem"
     ```

   - **Linux**　依次运行 `scripts/trust-ca.sh` 和 `scripts/run-wechat-proxied.sh --persist`，原因见 [Linux 原生指南](linux.md)。

3. 设置微信代理，地址 `127.0.0.1`，端口 `8899`。入口按系统不同，见 [macOS](macos.md#每次使用)、[Windows](windows.md#每次使用) 或 [Linux](linux.md#首次安装) 指南。

## 每次使用

1. 在仓库文件夹里运行 `docker compose up -d`。
2. 确认微信已设好代理，在视频号播放视频。
3. 打开 http://127.0.0.1:8080 ，在列表里点下载。文件在仓库的 `downloads/` 里。
4. 用完后运行 `docker compose down`，并关闭微信里的代理。

## 常见问题

| 现象 | 处理 |
|---|---|
| 视频号打不开，或提示连接不安全 | 证书没有装好，或装完后没有完全退出微信。重做第 2 步并重启微信 |
| 面板没有新记录 | 用 `docker compose logs -f proxy` 看微信有没有连上代理 |
| 端口被占用 | 先停掉本机的 `wx-dlh`。改端口见 [Docker 详细说明](../docker.md#配置) |

配置项、一次性抓取、安全说明和验证范围都在 [Docker 详细说明](../docker.md)里。

## 卸载

先在微信里关闭代理，再运行 `docker compose down --rmi all`。撤销证书：macOS 和 Linux 运行 `scripts/trust-ca.sh --remove`。Windows 在「管理计算机证书」的「受信任的根证书颁发机构」里删除名为 `mitmproxy` 的证书，装过别的 mitmproxy 证书时先核对指纹。
