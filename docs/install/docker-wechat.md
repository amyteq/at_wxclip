# 安装指南：代理和 Linux 微信都在 Docker

**简体中文** · [English](docker-wechat.en.md) · [其他方案](../../README.md#选择方案)

原版 Linux 微信、显示、代理和面板分别在四个容器里运行，证书只装在容器里，不改电脑的证书库。**这是试验方案，** 适合想把微信和电脑隔开、熟悉 Docker 的人。

可选入口。已有 wx-dlh 时，运行 `wx-dlh setup --check` 查看条件，运行 `wx-dlh setup` 选择本方案。向导不会启动容器。按下文手动操作无需在宿主机安装 Python。

| 项目 | 说明 |
|---|---|
| 系统和架构 | Linux，仅 amd64，需要本机 X 桌面。纯 Wayland 会话未测 |
| 验证过的版本 | 一台 Linux 电脑，微信 4.1.13.29，2026-12-28。登录、播放和抓取通过。下载只在较早的临时配置下测过 |
| 需要准备 | Docker Engine 和较新的 Compose v2、Bash 5.1+、xauth、mcookie，本机 X 桌面，微信官方 Linux 版 deb 包的下载地址和 SHA-256 |
| 会改动什么 | 只新建 Docker 镜像、容器、网络和数据卷，不改电脑的证书库和系统代理 |

容器里的微信算电脑端。扫码登录后，你在其他电脑上的微信预计会下线。含微信的镜像只能留在本机，不要推送到任何镜像仓库。

## 首次安装

1. 取得仓库，并确认端口 `8899`、`8080` 空闲。

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   ```

2. 从[微信 Linux 版官网](https://linux.weixin.qq.com/)找到 x86 版 deb 包的下载地址，自己下载一份并用 `sha256sum` 算出校验值。
3. 在同一个终端里填写地址和校验值，再启动。第一次会在本机构建三个镜像。

   ```bash
   export COMPOSE_PROJECT_NAME="wx-dlh-trial-$(date +%s)"
   read -r -p '官方包直链 ' WECHAT_DEB_URL
   read -r -p '已核验的 SHA-256 ' WECHAT_DEB_SHA256
   export WECHAT_DEB_URL WECHAT_DEB_SHA256
   export WX_DLH_GATEWAY=proxy
   bash scripts/gateway.sh
   ```

   请记下 `COMPOSE_PROJECT_NAME` 的值。以后用同一个名字启动，才能沿用登录状态和下载的视频。

4. 微信窗口出现后**先别扫码**。点击登录窗口的齿轮，选择 HTTP 代理，填写地址 `proxy` 和端口 `8899`，点击「保存」。
5. 按[扫码前检查](../docker.md#机主扫码前检查26)确认微信只连接代理，再用手机扫码登录。
6. 在视频号播放一条视频，打开 http://127.0.0.1:8080 点下载。

## 每次使用

用同一个 `COMPOSE_PROJECT_NAME` 和安装包参数运行 `bash scripts/gateway.sh`，保持终端打开。按 `Ctrl-C` 停止，容器和临时文件会自动清理，数据卷会保留。

默认没有声音。需要声音时见[可选的单向声音](../docker.md#可选的单向声音)。

## 常见问题

| 现象 | 处理 |
|---|---|
| 启动脚本中途停止 | 先看终端里的原因，再对照[准备本机和原版包](../docker.md#准备本机和原版包) |
| 点击齿轮没有反应 | 停止后重新启动，不要单独重建显示容器 |
| 停止后仍有残留 | 按[停止并保留状态](../docker.md#停止并保留状态)清理 |

隔离方式、逐项检查和验证范围见 [Docker 详细说明](../docker.md#单机网关试验)。
