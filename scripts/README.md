# scripts

给人手动执行的入口脚本，一个脚本干一件事，保持可读。

- [install.sh](install.sh) 供 macOS 和 Linux 用户运行（`bash ./install.sh`），[install.ps1](install.ps1) 供 Windows 用户在普通 PowerShell 运行（`.\install.ps1`）。请先下载到文件并打开阅读。脚本优先复用已有命令，逐项询问是否安装缺少的 uv、Python 3.12 和 GitHub 主分支归档里的 wx-dlh，最后运行 `wx-dlh setup`。拒绝或出错即停。脚本不持久修改 PATH 或启动文件。如果新终端找不到 wx-dlh，请按脚本提示手动运行带完整路径的 `uv tool update-shell`，再重开终端。这会修改 shell 启动文件或 Windows 用户 PATH。没有 uv 时，请手动将提示的目录加入 PATH，再重开终端。已有命令只想查看条件时运行 `wx-dlh setup --check`。
- `setup.sh` 供开发者创建 `.venv` 并安装依赖（`make setup` 调用它）
- `trust-ca.sh` —— `wx-dlh ca --install / --list / --remove` 的 shell 版，参数一样，给没装 wx-dlh 的机器用（例如 wx-dlh 跑在 Docker 里，只有宿主机要信任 CA）；装了 wx-dlh 就用子命令，Windows 上也不必有 Git Bash。两边是同一套逻辑，改一边就要改另一边，`tests/test_trust.py` 会核对两边的参数和名字。把代理 CA 装进 WeChat 真正会读的信任库，按操作系统挑：Linux 是 Flatpak 沙箱 NSS / 用户 NSS / 发行版系统信任库，macOS 是钥匙串，Windows（含从 WSL 里跑）是 certutil 证书库；装完回查真库，`--list` 查看、`--remove` 撤销。**这个脚本要有 openssl**：证书先用它解析过才会进信任库，查库也按它算的指纹，没有 openssl 就直接报错退出（子命令不需要 openssl，指纹是 Python 自己算的）。`--remove` 只删指纹对得上的那张，同名但属于别的 CA 的只报告、不删；库本身查不动、或者改库的命令失败了，都算失败退出，不会说成「没装」「装好了」。macOS 和 WSL 还没验证，原生 Windows 实测时证书装在 `LocalMachine\Root`（#11）。不要 `sudo` 跑整个脚本。兼容 macOS 自带的 bash 3.2
- `run-wechat-proxied.sh` —— 带 `http_proxy` 环境变量启动 WeChat Flatpak，让**webview** 也走代理（应用内那个设置只管主进程，见 `docs/M0-runbook.md`）；同时装上下面那个 shim，并把我们 CA 的 SPKI 传给它。`--persist` 写成 flatpak override，托盘/桌面图标启动也生效
- `build-appex-preload.sh` + `appex-flags-preload.c` —— LD_PRELOAD shim，在 exec 的那一刻给 webview（`WeChatAppEx`）追加 `--ignore-certificate-errors-spki-list=<我们的 CA>`。**webview 的根证书编译在它自己的二进制里，装 CA 对它无效**，这是唯一的入口；只放行我们这一个公钥，不是整体关掉证书校验（见 `docs/project-background.md`）

## M5 Mac 上的 Redroid 平板

`redroid-m5/` 只供新建独立环境，按 [M5 重建指南](../docs/redroid-m5.md)取原库、编译、构建和检查。仓库采用 MIT 许可，其中 [gralloc_abi.h](redroid-m5/gralloc_abi.h) 保留 AOSP 声明，采用 [Apache-2.0](redroid-m5/LICENSE-APACHE-2.0) 许可。

`redroid-m5/night.sh` 用来过夜保存。它在后台运行 `wx-dlh redroid-run`，关掉终端也不会中断。正常结束后会停止指定的虚拟机。如果 Mac 已经 10 分钟没人用，再让它睡眠。Mac 设了禁止睡眠（`pmset -g` 显示 `SleepDisabled 1`）时睡不了，日志会写明解除命令，由机主执行。提前中止时保留平板现场，不停机也不强制睡眠。先按[第 10 节](../docs/redroid-m5.md#10-在指定单聊中逐卡保存)做完准备，并由机主打开要保存的单聊。然后在仓库根目录运行：

```bash
scripts/redroid-m5/night.sh redroid-m5 2030-01-02T06:00:00+11:00 --count 50
```

第一个参数是要使用并在结束后停止的 Lima 虚拟机，第二个是截止时间，后面的参数原样传给 `redroid-run`。单聊标题在启动后输入。日志写在 `captures/redroid-night.log`，设置了 `WX_DLH_CAPTURE_DIR` 环境变量时写到那个目录。日志请留在本机。

## 单机网关试验

只供 [`compose.gateway.yaml`](../compose.gateway.yaml) 使用。准备、机主操作、验证顺序和停止方法见[单机网关试验](../docs/docker.md#单机网关试验)。`gateway.sh` 在宿主机上运行，以下容器入口不要在宿主机直接运行。

- `gateway.sh` 是启动入口，在前台运行。它为本轮准备两份显示授权，在本地构建镜像，按顺序启动四个服务。退出时停掉容器，删除本轮临时目录，保留数据卷。
- `gateway-sound.sh` 由 `gateway.sh --sound 输出名` 载入，不单独运行。它启动一个只有虚拟输出的私有声音服务，把声音单向送到选定的输出。
- `Dockerfile.display` 构建显示容器的镜像，只装 Xephyr 和检查显示用的工具，与 `Dockerfile.wechat` 共用 `.dockerignore`。
- `Dockerfile.wechat` 和 `.dockerignore` 只从本目录取构建文件、原有的 `appex-flags-preload.c` 和客户端入口。本地构建时先校验官方 amd64 包的 SHA-256，安装后用 `ldd` 检查微信主程序和 `WeChatAppEx` 的依赖。含微信的镜像不得推送。
- `wechat-seccomp.json` 只供 Compose 在创建客户端时从宿主机读取，不进镜像。它在 Docker Engine 29.10.0 默认规则上只放宽了网页进程建立沙箱所需的四个系统调用。
- `gateway-ca.py` 在代理容器里做健康检查。它从私有卷读取并校验单张 CA 公共证书，发布到另一个卷。该脚本只在运行时挂载，三个镜像都不收它。
- `wechat-entrypoint.sh` 在客户端容器里检查专用显示窗口和代理，校验只读证书，导入容器用户的 NSS 库并回查，再带代理和原有 shim 启动微信。检查失败直接退出。

需要被 Python 代码复用的逻辑放进 `wx_dlh/`，不要留在脚本里。
