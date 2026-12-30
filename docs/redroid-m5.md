# 在 M5 Mac 上重建 Redroid 平板

第 1 至 8 节介绍 [#82 的平板重建和停机](https://github.com/amyteq/at_wxclip/issues/82)，重建时用新的 Lima 虚拟机和空数据盘。已有运行中的平板可直接看[第 9 节](#9-保存当前卡片)，在 Mac 上保存当前卡片。Redroid 需要特权容器，Docker 命令只在这台虚拟机里执行。保留原实例，不沿用旧清单的代理、证书或隧道。

**逐段执行，每次核对结果再继续。** 命令报错、来源不明、版本或摘要不符、端口占用、已有同名资源时立即停下。只撤销本轮已完成的步骤。工具、库、APK 和临时文件都留在仓库外。登录、扫码及确认由机主亲自操作。

## 1. 在 Mac 新建专用虚拟机

在 Mac 上准备 [Lima](https://github.com/lima-vm/lima) 2.1.1、Android SDK Platform-Tools（`adb`）和 [scrcpy](https://github.com/Genymobile/scrcpy)。在仓库根目录打开 Bash，第 1 至 7 步用同一个会话。`m5vm` 把命令送进虚拟机，`tablet_adb` 只选本机的这台平板。

```bash
vm=redroid-m5-rebuild
tablet=redroid-wechat-galaxy
serial=127.0.0.1:15557
m5vm() {
  if [ -t 0 ]; then
    limactl shell --workdir=/tmp "$vm" "$@" </dev/null
  else
    limactl shell --workdir=/tmp "$vm" "$@"
  fi
}
tablet_adb() { adb -s "$serial" "$@" </dev/null; }
```

整段粘贴时，`</dev/null` 防止命令读走后面的行，`m5vm` 仍能接收重定向传入的脚本和 APK。

```bash
cd scripts/redroid-m5
work=$(mktemp -d /tmp/redroid-m5.XXXXXX)
printf '%s\n' "$work"
limactl --version </dev/null
limactl list </dev/null
lsof -nP -iTCP:15557 -sTCP:LISTEN
```

确认列表没有 `redroid-m5-rebuild`，`lsof` 没有监听者（无匹配时返回 1）。旧配置将虚拟机 5555 转到 Mac 15555，另用 SSH 把 5557 转到 15557。新配置只设一条静态转发，从 Mac `127.0.0.1:15557` 到虚拟机 `127.0.0.1:5557`，忽略其他端口。不要叠加旧隧道或改用其他端口。

```bash
limactl create --tty=false --name="$vm" ./redroid-m5.yaml </dev/null &&
  limactl start --tty=false "$vm" </dev/null
m5vm uname -mr
m5vm getconf PAGESIZE
m5vm modinfo -n binder_linux
m5vm grep -w binder /proc/filesystems
m5vm sudo docker info
```

[配置](../scripts/redroid-m5/redroid-m5.yaml)使用 `vz`、`aarch64`、4 核、6 GiB 内存、40 GiB 磁盘，无宿主挂载，关闭 SSH 代理转发。Lima 校验 Ubuntu 24.04 ARM64 `release-20260926` 的 `sha256:1d6bffe64b848468ac97f821d369a4846d983de1800ccf6b5ec8853e85cefc55`。确认架构、4096 字节页、当前内核的模块路径、binderfs（`nodev binder`）和 Docker 服务都正常。

首次冷启动前，现有虚拟机（Ubuntu 24.04.5）运行 `6.8.0-147-generic`，下次启动指向 `6.8.0-155`，只有 `6.8.0-142` 和 `6.8.0-147` 有 `binder_linux`。第一次冷启动时，内核从 `6.8.0-147` 升至 `6.8.0-155`，启动脚本补装了 `binder_linux`，容器重启 9 次后稳定。第二次冷启动时，内核版本不变，模块已安装，容器重启 0 次。

`linux-image-virtual` 只跟进版本化镜像，启动新内核后可能要等联网补包。本指南用 `linux-modules-extra-$(uname -r)` 补齐当前内核的模块，另装 `linux-image-generic` 让后续镜像、额外模块和 `linux-firmware` 一起升级，不固定旧内核。这套内核升级方案和冷启动效果仍需在按本指南新建的虚拟机上验证。

## 2. 从虚拟机的基础镜像取原库

在 Mac 执行下面的命令。虚拟机按摘要拉取基础镜像，检查平台为 `linux/arm64`，只创建临时容器，不启动。`docker cp` 输出的归档在虚拟机解开，原库经 Lima 标准输出传回 Mac。退出时只移除本次临时容器及其匿名卷。

```bash
base=redroid/redroid@sha256:5a42a569ee1d7c71796c0385e906cbaa4c3e0a162a56d9f26b29bdb1befac13b
stock=0ae2ffa900c5d3d4381f1eaad1c61da1e9a2b0a9cead697db44f20a4e02a9f50
m5vm sudo docker pull --platform=linux/arm64 "$base"
m5vm bash -s -- "$base" > "$work/gralloc.redroid.stock.so" <<'VM'
set -euo pipefail
test "$(sudo docker image inspect --format '{{.Os}}/{{.Architecture}}' "$1")" = linux/arm64
cid=$(sudo docker create --pull=never --platform=linux/arm64 "$1")
trap 'sudo docker rm -v "$cid" >&2' EXIT
sudo docker cp "$cid:/vendor/lib64/hw/gralloc.redroid.so" - | tar -xOf -
VM
printf '%s  %s\n' "$stock" "$work/gralloc.redroid.stock.so" | shasum -a 256 -c -
```

Mac 应显示 `OK`。没有原库或校验失败就停，不能从已修复的旧实例取库。

## 3. 在 Mac 编译修复库

从 [Android NDK 官方下载页](https://developer.android.com/ndk/downloads)取得 r30 的 macOS ZIP，放入 `$work`，命名为 `android-ndk-r30-darwin.zip`。先核对 SHA-256，看到 `OK` 才解压。

```bash
zip="$work/android-ndk-r30-darwin.zip"
printf '%s  %s\n' d125634de97b26deb1e1bb1a562f9d839aa5803d1784a1e414485f5ccbe6739f "$zip" |
  shasum -a 256 -c - && unzip -q "$zip" -d "$work" </dev/null
ndk="$work/android-ndk-r30"
cat "$ndk/source.properties"
sh build-native.sh "$ndk" "$work"
wrapper=2b5a443e864904c4f93ab8e1b0fc64905d3ed5133d1d172576e37693f51bbbf4
printf '%s  %s\n' "$wrapper" "$work/gralloc.redroid.so" | shasum -a 256 -c -
```

确认 `Pkg.Revision` 为 `30.0.16248370`，修复库校验为 `OK`。脚本用 `aarch64-linux-android33-clang`（API 33）编译同目录的 `gralloc_wrapper.c`，再用 `llvm-strip` 去掉调试信息和编译器标识，所以换个目录编译，摘要也不变。它处理 YUV 布局，运行时加载同一目录下的 `gralloc.redroid.stock.so`。仓库采用 MIT 许可，其中 [gralloc_abi.h](../scripts/redroid-m5/gralloc_abi.h) 保留 AOSP 版权和来源，许可文本见同目录的 [LICENSE-APACHE-2.0](../scripts/redroid-m5/LICENSE-APACHE-2.0)。

## 4. 在 Mac 发起构建

```bash
built=$(bash build-image.sh "$work") && printf '%s\n' "$built"
```

构建脚本在 Mac 校验两库，只传 Dockerfile 和两库，在虚拟机再次校验后才用 `--pull=false --network=none` 构建。任一库不符就不构建。成功时只向标准输出写本次构建的本地镜像 ID。

镜像 ID 受构建时间影响，重建后通常会变，所以脚本没有固定它。它只用来指明本次构建的镜像，不要和第 2 步的基础镜像摘要混淆。镜像内容由第 5 步的创建脚本核对。

**库摘要不符就停。** 先确认基础镜像摘要、源码、NDK 版本和编译选项都没有改动，再换一个新的工作目录，从第 2 步重来。仍然不符时，查明原因后才可更新固定值（构建和创建两个脚本、本指南、测试各一处）。禁止自动采纳新值或跳过校验。

## 5. 只在专用虚拟机内创建平板

第 4 步通过后，在 Mac 将创建脚本交给虚拟机。它只接受虚拟机里已有镜像的完整 ID，并用一个不启动的临时容器核对镜像里两个库的摘要、属主（`root:root`）和权限（`0644`），用完即删。它还会拒绝同名容器（包括已停止的）、占用的 5557 端口和已有的 `/var/lib/redroid-wechat/data-galaxy`。只对全新目录设 `0700` 并挂载到 `/data`。中途失败也保留目录和权限，不反复执行创建脚本。

```bash
m5vm bash -s -- "$built" < create-galaxy-tablet.sh &&
  m5vm sudo docker inspect --format '{{.Image}} {{.State.Status}} {{.HostConfig.RestartPolicy.Name}}' "$tablet"
m5vm sudo docker port "$tablet"
lsof -nP -iTCP:15557 -sTCP:LISTEN
```

核对镜像 ID、`running` 和 `unless-stopped`。容器以 `--privileged` 运行 Android 13 ARM64，使用 memfd 和 guest GPU。只允许 `5555/tcp -> 127.0.0.1:5557`，Mac 上 15557 也应只有 Lima 的本机回环监听。若转发归属不清或暴露到其他地址，立即停机。

```bash
adb connect "$serial" </dev/null
tablet_adb shell getprop sys.boot_completed
tablet_adb shell getprop ro.build.version.release
tablet_adb shell getprop ro.product.cpu.abi
tablet_adb shell getprop ro.build.characteristics
tablet_adb shell getprop ro.product.model
tablet_adb shell wm size
tablet_adb shell wm density
```

首次启动可稍等后重查 `sys.boot_completed`。若一直不是 `1` 或容器反复重启就停。确认版本 `13`、`arm64-v8a`、`tablet`、`SM-X800`、物理尺寸 `1752x2800`、密度 `340`，没有显示覆盖值。容器配置为 30 fps。

## 6. 机主在 Mac 核对摘要，在虚拟机验签，再安装微信并登录

机主从[微信官网](https://weixin.qq.com/)取得原版 ARM64 微信 8.0.79（3200），将 APK 放到 `$work/weixin.apk`。缺少相符的官方包就停。

在 Mac 执行以下命令。只有 SHA-256 匹配才把 APK 传入虚拟机。虚拟机复核摘要，再用已安装的 `apksigner` 和 `aapt` 检查签名和包信息，退出时只删除本次临时副本。

```bash
apk="$work/weixin.apk"
apk_sha=f2a725bc04302ad218a563533ae79356e66b64aa711b275bc919a8d432f7e15d
checked_apk=
if printf '%s  %s\n' "$apk_sha" "$apk" | shasum -a 256 -c - &&
  m5vm bash -c '
    set -euo pipefail
    copy=$(mktemp --suffix=.apk)
    cleanup() { rm -- "$copy"; }
    trap cleanup EXIT
    cat > "$copy"
    printf "%s  %s\n" "$1" "$copy" | sha256sum -c -
    apksigner verify --verbose --print-certs "$copy"
    aapt dump badging "$copy" | grep -E "^(package|native-code):"
  ' verify "$apk_sha" < "$apk"
then
  checked_apk="$apk"
else
  echo 'APK verification failed. Stop here.' >&2
  false
fi
```

两次摘要检查都应显示 `OK`。机主核对来源、签名、包名 `com.tencent.mm`、版本 `8.0.79`（`3200`）和 `arm64-v8a`。传输或检查报错、信息缺失或不符就停。全部确认后，从 Mac 安装刚核对过的文件，应返回 `Success`。

```bash
tablet_adb install "${checked_apk:?Verify the APK first}" && scrcpy -s "$serial"
```

机主看清投屏画面后，在平板上打开微信、扫码并确认登录。Redroid 与实体平板占同一设备位，预计实体平板会下线。若无法确认设备或画面异常，停在登录前。关闭投屏窗口后可继续用终端。不代登录，不修改或注入微信，不读取聊天数据库或账号文件。

## 7. 在新 Android 中设置显示并检查

在 Mac 通过虚拟机调用新容器的 Android shell。已有 `/data/local.prop`、同名链接或已有该属性时停下，不能覆盖。以下命令只新建一行配置，成功才重启。

```bash
m5vm sudo docker exec -u 0 "$tablet" /system/bin/sh -c '
  set -eC
  p=/data/local.prop
  test ! -e "$p"
  test ! -L "$p"
  previous=$(getprop debug.egl.finish)
  test -z "$previous"
  umask 022
  echo debug.egl.finish=1 > "$p"
' && m5vm sudo docker restart "$tablet"
```

重启后重做第 5 步的 ADB 连接和启动检查，确认 `sys.boot_completed=1`。再核对显示属性为 `1`，两库的属主和权限为 `0:0 644`，摘要与第 2、3 步相同。

```bash
tablet_adb shell getprop debug.egl.finish
tablet_adb shell 'cd /vendor/lib64/hw && stat -c "%u:%g %a %n" gralloc.redroid*.so && sha256sum gralloc.redroid*.so'
```

现在调整逻辑分辨率。微信可能退出一次，重新打开后由机主观察实际画面。

```bash
tablet_adb shell wm size 1168x1866
tablet_adb shell wm density 227
tablet_adb shell wm size
tablet_adb shell wm density
scrcpy -s "$serial"
```

读回的覆盖值应为 `1168x1866` 和 `227`，物理值仍为 `1752x2800` 和 `340`。确认微信画面可见，播放时画面持续变化。黑屏、卡住或读回不符就停，仅记录脱敏现象。

## 8. 按已完成的步骤撤销

如果换了终端，先在 Mac 上打开 Bash。只需重跑第 1 步的第一个代码块，恢复 `vm`、`tablet`、`serial` 三个变量和 `m5vm`、`tablet_adb` 两个函数，无需新建工作目录。

1. **停用构建产物。** 尚未创建平板时直接停在构建步骤，保留外部工作目录和本地镜像，不再传递 `built`。若已创建，按下面的顺序停机，不替换旧实例的库或数据盘。
2. **还原显示。** 仅在本轮调整过的平板上执行以下命令，确认读回只剩物理值。

```bash
tablet_adb shell wm size reset
tablet_adb shell wm density reset
tablet_adb shell wm size
tablet_adb shell wm density
```

3. **停用本轮配置。** 仅在确认第 7 步新建成功且文件仍完全相同时移到旁边保留。文件有变、已存在备份或无法确认来源就停，不覆盖。重启后按第 5 步重新连接，检查 `tablet_adb shell getprop debug.egl.finish` 恢复原值。

```bash
m5vm sudo docker exec -u 0 "$tablet" /system/bin/sh -c '
  set -e
  p=/data/local.prop
  test -f "$p"
  test ! -L "$p"
  test ! -e "$p.m5-off"
  test ! -L "$p.m5-off"
  echo debug.egl.finish=1 | cmp - "$p"
  mv "$p" "$p.m5-off"
' && m5vm sudo docker restart "$tablet"
```

4. **退出和停机。** 已登录时由机主在 `scrcpy -s "$serial"` 窗口内退出微信并关闭投屏。Mac 只断开本次 ADB，随后只停止本次新建的容器和虚拟机。跳过未创建的资源，尤其不要停止造成重名冲突的旧实例。保留数据盘。

执行前先核对三个变量。Bash 逐行检查目标。`serial` 未定义或为空时不会调用 `adb disconnect`，以免断开所有 ADB 网络连接。`tablet` 未定义或为空时不会调用 `m5vm sudo docker stop`。`vm` 未定义或为空时，最后一行不会调用 `limactl stop`，但上一行的 `m5vm` 就会读取 `$vm`。

在交互式 Bash 中逐行粘贴时，变量展开报错只会跳过该行，下一行仍可执行。看到报错就停下，恢复并核对变量后再继续。非交互式 Bash 脚本会在首次展开报错时以非零状态退出。两种情况下，已执行的命令都不会撤销。

```bash
adb disconnect "${serial:?}" </dev/null
m5vm sudo docker stop "${tablet:?}"
limactl stop "${vm:?}"
```

### 重新启动保留的平板

第 5 步创建的容器使用 `--restart unless-stopped`。按第 8 步用 `docker stop` 主动停止容器后，即使 Docker 服务随虚拟机重启，容器也会保持停止。下面的恢复步骤尚未实测。

如果换了终端，先在 Mac 上打开 Bash，只重跑第 1 步的第一个代码块，恢复 `vm`、`tablet`、`serial` 三个变量和 `m5vm`、`tablet_adb` 两个函数。核对目标确实是本轮保留的虚拟机和平板，再启动原虚拟机和容器，无需重新创建。

```bash
limactl start --tty=false "$vm" </dev/null &&
  m5vm sudo docker start "$tablet"
```

重启后重做第 5 步的 ADB 连接和启动检查，确认 `sys.boot_completed=1`。若按第 8 步第 2 项还原了显示或按第 3 项停用了 `debug.egl.finish`，只重做第 7 步中已撤销的部分。

## 9. 保存当前卡片

在 Mac 上运行 [#83](https://github.com/amyteq/at_wxclip/issues/83) 的 `redroid-save`。每次只核对机主正在观看的一条。无需启动代理。命令不会登录、点卡、翻页、拖动进度条或切换微信界面。

### 准备画面和卡片信息

1. 确认虚拟机、平板和 ADB 已连接，显示设置符合第 7 节的 `1168×1866`、密度 `227`。机主自行登录，打开能正常观看的卡片，保持播放页可见，不要遮挡画面。**图文要让它自动翻页**。停在一页时，若始终看不到分段条，可能只存下这一页。保存后请对照卡片核对页数和顺序。等命令退出后再切换卡片或重试，逐条串行执行。
2. Mac 需要已装好的 wx-dlh、`limactl`、`adb`、`ffmpeg` 和 `ffprobe`。用 `ffmpeg -filters` 确认有 `convolution`、`corr`、`untile`、`drawbox` 和 `loop` 滤镜。虚拟机内需要 Docker、Python 3 和已有的非交互式 `sudo` 权限。图文还需要 Mac 上的 Tesseract，先执行 `wx-dlh extract --check`，核对 `chi_sim`、`eng` 两种语言均可用。缺工具、权限或语言数据时先停下。
3. 在 Mac 的 Bash 中核对第 1 节的 `vm`、`tablet`、`serial`。三个选项都可省略，默认值与第 1 节首个代码块相同。若实际实例不同，显式指定对应值。把卡片标注的日期填入 `card_date`，格式为 `YYYY-MM-DD`，例如 `2024-02-29`。可选变量 `title` 和 `author` 取自卡片，须能用 UTF-8 编码，缺省为空。不用今天的日期、缓存时间或播放器昵称补填。三项信息只留在 Mac。

若能在打开卡片前一刻读取**虚拟机**系统时钟，可在下方命令末尾加 `--opened-at-ns T`。把 `T` 换成当时在虚拟机内用 Python 的 `time.time_ns()` 取得的非负十进制 Unix 纳秒整数，例如 `--opened-at-ns 1700000000000000001`（合成示例）。没有记下就省略，别用 Mac 时间、截图计时或卡片日期代替。

若已手动取得分享链接，可加 `--share-link "$share_link"`，只随新成品登记。单卡命令不读剪贴板。只接受整串 `https://weixin.qq.com/sph/<短码>`，短码为 1 至 64 个英文字母或数字。格式不符时仍照常保存，链接留空，记 `format`。成品已存时保留原登记。这两种情况都会在标准错误中提示，不回显链接。省略选项就不加链接字段。参数可能出现在本机进程列表中，勿把链接直接写入命令历史。

在同一个工作目录执行，结束后先看 JSON 和退出码。以下进度是合成示例。

```bash
wx-dlh redroid-save --vm "${vm:?}" --tablet "${tablet:?}" --serial "${serial:?}" --card-date "${card_date:?}" --title="${title-}" --author="${author-}"
printf '退出码 %s\n' "$?"
```

```json
{"status":"incomplete","kind":"video","have":32768,"need":65536,"duration_s":12.5,"path":null,"sha256":null,"reason":"hole"}
```

| 退出码 | 状态 | 如何处理 |
|---|---|---|
| 0 | `saved`、`already_saved` | 已保存或已校验原件。用 `path` 打开本地文件或目录，`sha256` 为完整摘要。对照卡片核对画面、字幕、声音或时长。 |
| 3 | `incomplete` | 视频的 `have/need` 是从头连续可读的字节数和声明末端，`size` 表示长度不足，`hole` 表示中途有洞。图文的 `missing_pages` 给出已确认页数和总页数。留在当前卡片，等视频继续缓存或图文自动翻页后再查。 |
| 4 | `ambiguous` | `no_match`、`close_scores`、`order_unconfirmed` 或 `multiple_candidates`。画面、页序或来源无法唯一确认，不保存。核对分辨率，等转场结束、遮挡消失后再试。 |
| 5 | `nothing_playing` | `no_active_media` 表示未读到图文分段条，且微信主进程在 `finder/video` 和 `finder/image` 下都没有打开的文件。确认机主已打开播放页并在播放，暂停时也可能是这个结果。长时间暂停后，微信可能从内存继续播放，若命令返回 `nothing_playing`，请退出这张卡片再重新打开。 |
| 1 | `error` | 工具或权限失败、路径不安全、格式不支持、来源变化、传输校验失败或成品冲突。按 `reason` 检查，勿覆盖旧成品。 |
| 2 | 参数错误 | 看标准错误里的用法，修正后再运行。帮助用 `wx-dlh redroid-save --help`。 |

参数合法时标准输出只有一行 JSON。`kind` 为 `video` 或 `pictures`，`duration_s` 是探测到的视频秒数，残片只在能读到完整时长信息时给出。未知或不适用的字段为 `null`，只有成功才有路径和摘要，只有不完整才有进度。

微信可能在启动或播放中清理缓存。出现 `source_changed` 时等前一次退出，在当前卡片重试。若缓存已被清理，由机主重新打开同一条并等它重新缓存后再试。`hash_mismatch` 时检查传输，`tool_error` 时核对工具和权限，`unsafe_path` 或 `unsupported` 时停止并核对环境。`conflict` 时先私下检查登记、目录和成品是否一致，保留原件。命令不清理微信缓存。

单卡命令允许登记目录为符号链接，会锁定实际目录。若报 `busy`，等另一项保存结束。系统没有 `fcntl` 或登记目录所在的磁盘不支持加锁时，单卡命令不加锁，请自行确保没有其他写入任务。

### 如何核对画面

ADB 只取截图。虚拟机根据指定容器的挂载信息和微信主进程在视频号缓存（`finder/`）任一子目录中打开的文件路径定位缓存，只读取 `finder/video` 和 `finder/image` 两个目录中的普通文件。视频按 MP4 盒声明的末端和首次空洞检查完整性，拖动后表观长度可能虚高。只给完整视频打分。传到 Mac 私有临时目录的视频和原图都要逐份核对字节数和两端 SHA-256。预加载、修改时间和读取位置都不能单独证明卡片身份。

微信显示原图时可能刷新缓存文件的修改时间。省略 `--opened-at-ns` 时，一轮比对全部原图。传入 `T` 时，先核对观察前后的清单，允许新增原图或刷新时间，已列原图被替换则报 `source_changed`。首轮只传输和比对末次清单中修改时间大于或等于 `T` 的原图。即使没有近期原图，无分段条时也会先核对完整视频。首轮确认成功就结束，旧图不参与竞争。

首轮未命中或缺少匹配原图，且还有旧图时，才补传旧图，把新旧原图放在一起重比一次。两轮使用相同的截图、采集时刻、完整视频和判定条件。分数过近、候选冲突、页序矛盾或校验失败时不回退。时间只筛选首轮原图，不参与评分、平局裁决或页序判断，也不写入结果、文件名或登记。

每次最多同时比对 5 张截图，按采集顺序检查结果。请勿同时运行其他保存或转码任务，整台机器同时运行的 `ffmpeg` 进程最多 5 个。

截图与候选都裁出播放器中间的同一可见区域，宽高各缩至八分之一，转成灰度后做横纵混合差分，再算相关性。纯色区域、水平边和竖直边本身不加分。视频逐帧比对。每张截图对每个候选取最高整帧得分，至少 0.50，且比其他不同内容至少高 0.10 才复核。没有细节的帧不算匹配。

视频、单图和图文每页都要在同一可见区域做两次复核。3×3 的九格都要达到 0.50，9×9 的 81 格最多允许 10 格低于 0.50。两边都空白的格子算达标，只有一边有细节（差分后灰度标准差至少为 1）的格子算不达标。视频两次都从整帧首次取得最高分的时刻往前推 5 秒（最早到片头），按原帧率最多读 10 秒。

图文至少要有一张截图能看清分段条的各段和间隔。程序还会检查实际页数会不会是所见段数的两倍、三倍等。每种分法都会多出一些间隔。要看出条带在这些位置连续，条带至少要比背景亮 0.9 级灰度。亮度还要与间隔两侧一致，在已播和未播的交界处只需与一侧一致。只有在过半的新增间隔处看出条带连续，才能排除这种分法。只剩一种分法时，才能确定总页数。例如，四页的分段条若被文字挡住两侧的间隔，单凭中间的间隔不能认定只有两页。画面接近白色时，也可能无法确认总页数。

正在播放的那一段里，若文字在已播和未播的交界处连续挡住至少 8 列像素，就要确认前一段已播完、后一段还没播。首页和末页只核对相邻的一段。相邻段看不清时，这张截图记为疑似，不算转场。可见的列几乎全是已播或全是未播时，按转场跳过。要读出页码，交界两边还要各看清至少两列相连的像素。沿用之前确认的总页数时，程序还会检查当前段看得清的列数。没有前一段或看不清它时，至少要看清 10 列已播像素。没有后一段或看不清它时，至少要看清 10 列未播像素。其余可见段的进度也要符合页序。若某页对应的那一段始终看不清，就无法确认这一页。

能确认总页数且各段都未播放时记为首页。其余情况下，每段开头和末尾约 5% 的进度（至少 2 列）都按转场跳过。每页画面必须能唯一匹配一张原图。可以从中间页开始。同页、下一页和末页绕回首页都算连续。若两次读到的页码不连续，按循环顺序每跳过一页，中间就至少要有一张疑似分段条读不清的截图。转场不计入。截图不够或两次读出的总页数不同就拒绝保存。否则继续观察，等下一轮补齐。读齐所有页就停，最多观察约 `7 × 页数 + 4` 秒，传输、比对和 OCR 另计。

只有能辨认出相邻两段和中间的间隔，才算疑似分段条。观察结束时仍有页码没见到，若有截图中的疑似分段条读不清，返回 `order_unconfirmed`（4），否则返回 `missing_pages`（3）。页码都见过时，忽略中途读不清的分段条。读出页码但找不到匹配原图的页仍算缺页。页序矛盾或不同页码匹配到同一张原图时不保存。另开着的视频若整帧达标但分格未通过，不影响保存这组图文。

没有认出分段条时，首尾截图至少相隔 8 秒，把完整视频和能解码的原图放在一起比。至少一张截图要能确认视频，其余截图都要确认同一视频或近乎纯色。每张匹配的截图只取视频中同时通过两次分格复核的帧。相邻两张匹配截图对应的播放间隔与截图间隔相差不能超过 0.6 秒，播完重来时按视频时长取余。这两张截图的画面变化与对应两帧的画面变化，相关性还要达到 0.50，两边都几乎没变也算通过。截图认出不同候选时一律不保存。判断是否近乎纯色时，取截图中 `240 ≤ y < 1380` 的全宽区域，按同样方法缩小并做差分，灰度标准差小于 1 才算。

视频观察约需 8 到 10 秒，这段时间请保持正常播放。画面原本在动时，暂停或用 2 倍速播放通常会被拒绝，1.5 倍速有时仍能通过。画面本来就几乎不动时，暂停或变速也可能通过。

若有截图认出了视频，另一张有细节的截图却没有匹配，或播放间隔、画面变化对不上，请恢复正常速度，等画面变化后再试。画面几乎静止超过 5 秒时，即使视频已缓存完整，也可能认不出。没有残片时返回 `kind=video` 和 `no_match`，即使旧原图解不开或分段条读不清。只有一份残片时报告它的进度，可能是预加载视频的进度。多份残片时返回 `multiple_candidates`。

同一个人在同一场景拍的两条视频，命令靠动作的先后顺序和间隔来区分。另一条视频越短、画面中会动的部分越小、动作幅度越小、截图间隔越长，就越容易存错。画面静止或几乎不动时，靠动作无法区分。同一场景的两张照片没有动作过程可比，也可能分不清。

两条视频在截图期间画面完全相同时，命令可能存错。共用模板或背景时，若不同的部分不到可见画面的约三分之一且四周都是相同的文字或花纹，或不同的部分几乎没有细节，也可能分不清。保存后请对照卡片核对字幕、声音或时长，不能只看画面。

只有每张截图都确认同一原图、没有视频竞争或打开的残片且没有疑似分段条时，才保存单图。若原图胜出，但截图中出现了疑似分段条，返回 `order_unconfirmed`。单图底部接近白色时，细小噪点也可能被误认成疑似分段条，导致拒绝保存，画面不变时重试也无效。不支持图文视频混排或其他分辨率。

### 文件、面板和后处理

默认视频在 `downloads/<卡片日期>-<短名>-<摘要前10位>.mp4`，图文在 `processed/<卡片日期>-<短名>-<组摘要前10位>/`。短名清理标题后最多 60 个字符，空时依次取作者、`video`。视频摘要按整个文件计算。图文按页拼接原图的二进制 SHA-256 摘要，再算一次 SHA-256。更改日期或标题后重试，同一完整摘要仍复用首次登记的原件。独立记录在 `captures/redroid-*.jsonl`，不写代理捕获表。三个目录可分别用 `WX_DLH_DOWNLOAD_DIR`、`WX_DLH_PROCESS_DIR`、`WX_DLH_CAPTURE_DIR` 指定。自定义目录请放到仓库外或已忽略的位置。

在相同目录和环境运行 `wx-dlh serve`，仅在本机默认回环地址查看“本地视频和图文”。核对标题、作者、卡片日期、时长和来源。视频可播放、另存。图文时长显示“不适用”，点“查看图文”读去重正文和有序页面。图文根目录可以是指向外接盘的符号链接，根目录下的图文目录、页面和正文不能是符号链接。

只在成功后把 JSON 的 `path` 赋给相应变量。视频可先核对摘要、完整解码，再依次截屏、提取文字和预演总结。

```bash
shasum -a 256 "${video_path:?}"
ffmpeg -nostdin -v error -xerror -i "${video_path:?}" -f null -
wx-dlh shots "${video_path:?}"
wx-dlh extract "${video_path:?}"
wx-dlh summarize "${video_path:?}" --max-images 0 --dry-run >/dev/null
```

图文目录从 `page-001.png` 起保存原尺寸页面，`shots.json` 指向正式目录的首图，`time` 只表示从零开始的页序偏移。`text.json` 记录逐页本地 OCR 结果，`text.txt` 是去重正文。先核对文件齐全，缺失就停。直接传目录复用清单与文本，不加 `--redo`，不要对首图重新抽帧。

```bash
wx-dlh extract "${post_path:?}"
wx-dlh summarize "${post_path:?}" --max-images 0 --dry-run >/dev/null
```

上述总结只预演，文字和图片均不发送。仅限机主本人可正常观看且允许保存的内容，不处理付费或受限内容，不取密钥、账号资料或聊天记录，不批量抓取或再分发。成品、私有日志、截图和 OCR 文字留在本机。对外只报告脱敏状态，勿粘贴命令回显、标题、姓名、地址、路径、摘要或画面。

## 已有证据和待验证项

- [2026-10-13 的记录](https://github.com/amyteq/at_wxclip/issues/30#issuecomment-6122601206)覆盖编译、旧容器就地修复及重启、另建派生镜像和检查内容。仍在用的是从原镜像创建后就地修复的容器。图形库修复针对 YUV 布局。
- 仍在用的修复库摘要是 `aa49a1cfad325be990b5b619b1dafbab1857a57c5f3d6ba867289f6f539b8d37`，其中带有当时的编译目录和调试信息。2026-12-28 用同一条 `llvm-strip` 命令处理它，得到第 3 步的固定值。用 Linux 版 NDK r30 在另外的目录重新编译，结果相同，Android 会加载的 22 个节逐字节一致。macOS 版 NDK 尚未按新脚本编译过，处理后的库也没有在 Android 里运行过。
- [2026-12-29 的显示记录](https://github.com/amyteq/at_wxclip/issues/82)中，后来加的 `debug.egl.finish=1` 消除了黑屏。开、关、再开、重启后的亮度依次为 185、16、185、200。原分辨率约 2 帧/秒，调整后约 13 帧/秒。这些读数只供参照。
- **验证 #82 的 AC6 时，从平板正在运行的状态开始。** 只用 `limactl stop` 和 `limactl start` 停启虚拟机，不执行第 8 步的 `docker stop`，也不用 `docker start` 帮容器恢复。连续冷启动两次，每次记录内核版本、`binder_linux` 模块是否已安装、容器是否自行恢复以及需要哪些人工干预。
- [2026-12-29 的两次冷启动记录](https://github.com/amyteq/at_wxclip/issues/82#issuecomment-8165931582)只覆盖现有虚拟机，内核和模块的变化见第 1 步。两次容器都自行恢复，但每次都要手工恢复原来的宿主端口转发。后来在同一台虚拟机上改用第 1 步的固定转发，再次停启虚拟机后就能直接连接。
- 尚未从派生镜像启动 Android，也未在干净虚拟机按本指南跑通。仓库根目录的 `python -m pytest -q -rs tests/test_redroid_m5.py` 只做离线检查。其余验收进度见 [#82](https://github.com/amyteq/at_wxclip/issues/82)，只公开脱敏结果。

## 10. 在指定单聊中逐卡保存

第 9 节的 `redroid-save` 只读当前卡片。这里的 `redroid-run` 会控制平板，从机主已打开的一个单人对话进入视频号历史列表，从新到旧处理。仅限机主可正常观看且允许保存的内容。请先核对授权，避开群聊、付费或受限内容。命令不登录，不读取聊天正文或数据库，不给别人发消息，也不会清理缓存。

**每次复制都会覆盖平板剪贴板。** 命令只通过普通 ADB shell 读取平板剪贴板，不读 Mac 剪贴板。scrcpy 默认会把剪贴板同步到 Mac。请先关闭原投屏窗口，如需投屏，用 `scrcpy -s "$serial" --no-clipboard-autosync` 重新打开。

### 首次试用和过夜前的准备

1. 复用第 9 节的工具和输出目录，确认 Tesseract 的 `chi_sim` 和 `eng` 都可用。另需 Mac 的 `pmset` 和 `caffeinate`。核对第 1 至 7 节的本机回环 ADB、容器和虚拟机确实对应同一台平板，微信为英文界面 8.0.79（3200），逻辑尺寸 `1168×1866`、密度 `227`。不要让 ADB 指向远程服务器。命令不会自行升级或调整显示。
2. **Mac 接电并开盖**。命令只启动一个 `caffeinate -i -w <PID>` 防空闲睡眠，PID 是 `redroid-run` 自身的进程号。即使强制结束 `redroid-run`，`caffeinate` 也会随之退出。无外接电源和外接显示器时，合盖仍会睡眠。暂停其他转码、比对、测试或保存，整台机器同时最多 5 个 `ffmpeg`。读屏与单卡保存串行，保存时比对池可能占满 5 个进程。
3. 机主亲自登录，打开指定单聊并收起键盘。核对标题完整清晰、没有同名混淆、没有弹层。命令不会从首页找人，也不接受直接在无会话名的列表启动。运行中请暂停投屏操作。最后一次核对与输入之间仍可能发生切换，无法区分外观完全相同的两个对话。
4. 在 Mac 同一个 Bash 窗口设置 `conversation` 为精确标题、`until` 为带日期和时区偏移的截止时间（格式如 `2030-01-02T06:00:00+11:00`，请换成当晚实际时间）。命令行参数可能出现在本机进程列表或终端记录里，勿公开。建议交互读入变量，避免把会话名直接写进命令历史。

```bash
read -r -s -p '单聊标题 ' conversation
printf '\n'
read -r -p '截止时间 ' until
wx-dlh redroid-run --conversation "$conversation" --until "$until" --count 10
```

先由机主核对 10 张，再另行确认 50 张，最后才允许过夜。每级私下检查误触、错配和图文页序，分别记录版本、用时、各类数量、停止原因、复核结果及机主结论。上一级未经机主确认就停在该级。命令不会自动推进阶段，原型和评审试跑不抵扣。通过后按批准的阶段把 `--count 10` 改为 `--count 50` 或使用过夜命令。

```bash
wx-dlh redroid-run --conversation "$conversation" --until "$until"
```

| 参数 | 用法 |
|---|---|
| `--conversation`、`--until` | 两者必填，不接受重复或缩写。到期后不再操作平板。保存时若在入库前发现到期，会放弃本次入库，记为失败，下次再试。 |
| `--count` | 默认 160，正整数。按 Mac 当地中午至次日中午统计所有会话的开卡次数，跨午夜或重启不归零。重开、崩溃前已预记的次数也算，免点不算。同晚调大上限时只剩两者的差额可追加。 |
| `--min-pause`、`--max-pause` | 默认 5 和 20 秒，每两次开卡之间随机等待。可用非负有限秒数，下限不超过上限。 |
| `--max-seconds` | 默认 1800，正整数。可改为 600。只看时长，不识别题材。画面匹配后按实际时长拦截超限视频，等于上限可存。 |
| `--vm`、`--tablet`、`--serial` | 沿用第 9 节的默认值。只用已核对的 `127.0.0.1:端口`。 |

原型中，短片每张约 30 至 60 秒，较长的约 2 至 8 分钟。重扫 130 张已知卡约 5 分钟，约两千张时可能超过一小时。机器负载、OCR、重读和核对成品都会影响用时。原型一夜未见警告，不能保证账号不受限。机主更改前默认使用每晚 160 次、间隔 5 至 20 秒。

### 分享链接

开卡约 10 秒后，命令读一次平板剪贴板，再截屏核对分享箭头和相邻图标。图标不清或点击前截图已过期时，约第 20 秒再看一次。每张卡每轮最多点一次分享。只有菜单灰条、`Cancel` 和唯一的 `Copy Link` 都确认后，才点一次复制。只收符合第 9 节格式且与点击前不同的链接。确认回到播放器且距复制至少 10 秒才尝试保存，以避开剪贴板浮窗。这套流程已在一台平板上用少量深色画面的卡片试跑，浅色画面上能否认出图标还没有实测。

命令等分享菜单打开，复制后等它自动收起，两次各等约 10 秒。即使快到时限，最后一次核对页面仍可用约 10 秒。等菜单收起时同时轮询剪贴板，最多轮询 5 秒。菜单没打开就放弃取链。找不到唯一的复制项或等满仍未收起时，只在确认菜单还开着的情况下按一次系统返回键。识别复制项时、点复制前或按返回键收起菜单前若截图过期，命令会重新截屏核对一次，再次过期就以 `stale_screen` 停机。遇到未知弹层时，命令只重新截屏，最多等约 10 秒，不点击、不滑动，也不按返回键。到时若返回箭头仍被压暗，又认不出分享菜单，就以 `unexpected_page` 停机。

报告的 `links` 只统计有链接的卡（`copied`）和下列未取到链接的原因。能确认仍在播放器时，缺链接不影响保存。同轮重开不再尝试，下轮需要开卡且仍无链接时才重试。

| 原因 | 机主可做的检查 |
|---|---|
| `icon` | 提示页或图标不清，检查能否播放、画面是否过亮或有遮挡。已变色的点赞或爱心图标也可能无法识别。 |
| `denied` | ADB 调用失败或超时只影响本卡。返回数据无效或提示拒读时，本轮停止读取。检查本机 ADB 连接，勿提权。 |
| `menu` | 检查英文分享菜单能否打开，是否有唯一的复制链接项。 |
| `stale` | 剪贴板未更新、链接与点击前相同或菜单未自动收起，等命令退出后手动核对复制结果。 |
| `empty` | 剪贴板为空，检查手动复制后是否有内容。 |
| `format` | 核对是否为一条完整短链接，不带附加文字或参数。 |

链接只供机主找回视频，命令不打开链接。同一视频每次复制得到的短码可能不同，不要用链接判断是否重复。仅在登记目录的私有文件 `.redroid-run.jsonl` 和新成品的 `redroid-*.jsonl` 中记录 `share_link` 或 `share_reason`。已有成品只更新对应卡行，仍按完整 SHA-256 去重。报告、面板和工作流通知都不含链接。

### 停止、读报告和续跑

按一次 Ctrl-C 停止，等进程退出再操作。若手动切到可识别的首页或原会话，命令会废弃位置并静候 120 秒，只有机主回到同名会话并重新验名才会从头再进，最多恢复 10 次。

切换页面或核对播放器时，若前台或画面暂时不符，命令会每隔约 1 秒重新截屏，最多等约 10 秒。开卡后短暂黑屏、返回箭头还没显示或被压暗时也这样等。保存后返回列表前，只核对前台仍是播放器且返回箭头未被压暗。画面太亮，看不清箭头轮廓或底部图标时，仍可按返回键。列表要连续两次读到一致的内容，最多等约 45 秒。截图后，灰度检查限时 2 秒，加上文字识别每屏共 5 秒。等待页面打开或列表稳定时，若 Tesseract 超时，命令会丢弃旧屏，等约 1 秒再截屏。识别用时计入等待上限，最后一次读取可能稍晚才结束。持续超时报 `stale_screen`。缺少工具、无执行权限或识别程序退出码非零时报 `tool_error`。等待期间不点击、不滑动，也不按返回键。点卡前读标题或作者时，Tesseract 超时一次就会停止整轮，报 `stale_screen`，不会点开这张卡。若你刚切回微信首页或会话，点击、滑动或返回前核对顶部标题时超时一次也会这样停，回到原会话再运行同一命令即可继续。

封面若是纯色，最多等 15 秒，半张卡露出的封面也要等。实测的占位灰度 247 与页面灰度 237 不同，现有布局识别能看见底部只露出一部分的卡片。等满后画面稳定就照常处理，同一张卡不再重复等。没有上滑时，只要卡片位置和文字不变，也看不出换位，整屏封面都是纯色、稍后才载入或返回后又变成纯色，都能继续。返回后封面变成纯色时，仍用这张卡完整显示时最后一次载入的封面认卡。上滑后必须有能对上的非纯色画面。两屏对上后，即使多次重读仍是纯色，也沿用之前的封面。

每次开卡后，命令在约第 10、20、30 秒观察播放和缓存情况。取链尚未结束时，下一次观察会顺延。第三次观察不用等剪贴板浮窗消失。浮窗可能挡住图文分段条，命令会在保存前再核对分段条，然后判断是否因视频可能超长而暂缓。需要重试时最多再等 15 秒。若只有一个视频，连续两次比对都报同一处 `hole` 且没有增长，也没有图文证据，命令会返回列表，等足随机间隔，核对同一张卡后重开一次。每次点击前都会预记开卡次数，达到 `--count` 或 `--until` 就不再开卡。

单卡总时限初始为 300 秒。重试时若确认唯一的视频持续增长，就按视频时长的两倍加 60 秒计算，最少 180 秒。另有 90 秒无进展时限，只有有效字节数或已确认页数超过之前的最高值才重新计时。重开沿用这两个时限。不同卡之间的随机等待只计入整轮时间。同卡重开前的随机等待和单次保存本身的用时都计入整轮和单卡总时限，不占用这 90 秒。单卡处理期间的返回、等待列表稳定、读屏、检查、观察和重试间隔都计入三项时限。

每次开卡后，`redroid-run` 先只传输和比对开卡时或之后更新的原图。首次返回 `nothing_playing` 时，第 2 次尝试就可按第 9 节的规则补比旧图。其他未标为视频的结果也从下次起可补比，但 `multiple_candidates` 除外。若一直报视频未匹配、未下完或 `multiple_candidates`，从第 4 次尝试起可补比旧图。

无论是检查播放页，还是在保存时采样，命令都不会单凭读不清的疑似分段条认定图文，也不会因此撤销已有的图文证据。保存时若只看到这种条带，微信已打开媒体，清单里没有视频，原图都能解码但没有匹配，命令会报 `no_match`，继续观察。

没有图文证据时，若旁边的预载视频有洞，图文卡可能多开一次，计入 `--count`。若超长预载视频在前三次观察中持续增长，命令可能在比对原图前就按 `possible_long` 暂缓这张图文卡，下次运行再试。

若原图对上了画面，但分段条被遮挡、无法排定页序，命令会报 `order_unconfirmed`。没读到分段条时，若至少一张原图对上了画面，另一张解不开，旁边的预载视频又没有匹配，也会报 `order_unconfirmed`。一直无法确认时这张卡记为失败，不单存一页，也不因预载视频有洞或持续增长而重开或暂缓。若清单中有视频、没有原图匹配，坏图不会影响视频判定。原图解码超时且没有匹配视频时，整轮停在 `tool_error`。

看终端最后一行 JSON。`seen = saved + already_saved + skipped + failed`，分别为本轮卡位数、新存、已存、跳过和失败。重复分享分开计数，成品按完整 SHA-256 复用。已开未完算中断失败，重试只看最终结果。只有 `bottom=true` 才表示已到底。连续三次有效上滑后画面稳定不动且没有待补边卡才判到底。退出码 0 包括到底、到时和次数用尽，1 表示提前中止，2 表示参数错误。

`reasons` 按原因计数，`items` 只在本机按卡号和月份逐项核对。若停在还没有结果的卡上，`items` 也会列出这张卡和停止原因，不计入四类结果。首次开卡即报已存（`first_already_saved`）可能错配，请比对实物。确认隐私、失效、下架或已删除提示且没有播放时永久跳过。超长（`too_long`）可提高上限后补取，仅根据增长暂缓（`possible_long`）下次仍会尝试。若另有已下完的视频，须连续两次比对都没匹配上，且唯一的残片仍在增长，才会暂缓。两次比对至少相隔 15 秒。`timeout` 表示这张卡在限时内没能存下。下次运行会重试这张卡和其他失败项。输出和私有记录留在本机，对外只给汇总数字和原因。

`group_grew` 表示这个单聊里，同月、文字相同且封面相近的一组卡比原有记录多了。接管后重进列表时，接管前刚写的记录也算。若接管前只看过半组，即使没有新卡也可能提示。已完成的卡不重开，其中一张可能没有保存。请逐张对照成品。本轮首次开卡即报已存时，报告会同时列出两个原因。以后再遇到这些卡，仍会提示整组核对。

在第 9 节同一个 `WX_DLH_CAPTURE_DIR`（默认 `captures/`）内，`.redroid-run.jsonl` 每个卡位一行，目录要求本人所有且权限为 `0700`，文件为 `0600`。已有权限不合或发现链接会停止，不会更改权限。记录含会话与文字掩模摘要、封面灰度小图、同月出现序号及保存结果。卡片标题、作者只用于本地单卡登记，OCR 可能有误。

卡片日期仅精确到月，用当月一日。`This week`、`This month` 整轮都用启动时 Mac 所在的月份。新月首次运行时，本周内上月的卡可能重开，另记一行并提示 `first_already_saved`。

顶部只读首张卡上方最靠下的完整月份标题。碰到上下边缘的标题略过。识别时忽略首尾的标点和空白。除了 `This week` 和 `This month`，只认 `YYYY-MM` 格式的有效年月。空白或含数字的其他写法都算读不清。遇到 `Last week` 这样的其他无数字写法会停止。

读出的月份晚于启动月份或同屏上方的月份，或与同一标题下两屏共有的卡已确认的月份不符，也算读不清。连续三次读不清时，优先用共有卡已确认的月份，否则沿用本轮上次确认的月份。还没有确认过月份就停止。后来读清时，已处理的卡保留原月份和标记，尚未处理的卡用读到的月份。

请在本机的 `.redroid-run.jsonl` 中搜索 `month_assumed`，复核 `date_precision` 为这个值的记录，报告里看不到这个标记。下次运行或本轮接管后重进列表时，若读清的月份与沿用的月份不同，程序会再打开这张卡，另记一行，确认已存时提示 `first_already_saved`。

| `stop` 停止原因 | 含义和处理 |
|---|---|
| `bottom`、`until`、`count` | 已到底、到截止时间或当晚次数用尽。未到底时可次晚续跑。 |
| `interrupted`、`takeovers` | 手动中断或人工切回超过 10 次。准备好原会话后重跑。 |
| `failures` | 连续 5 张失败。先查 `items`。新存或已存会清零连续失败数，跳过不变。 |
| `mac_space`、`vm_space`、`space_unknown` | Mac 输出卷或平板数据卷不足 5 GB（十进制），或余量不明。检查两端并腾出空间。 |
| `low_battery`、`power_unknown`、`awake` | 未接电且电量低于 20%、供电不明或保活退出。接电并检查电量和保活工具。 |
| `environment`、`adb_server`、`vm_clock`、`input_failed` | 版本、显示、ADB 地址、虚拟机时钟或输入异常。重查启动环境和连接。 |
| `foreground`、`title`、`unexpected_page`、`unknown_notice` | 前台、标题、页面或提示无法确认。机主亲自检查登录、安全提示和会话。 |
| `month`、`card_layout`、`column_gap`、`empty_gallery` | 月份、卡片或双列间距异常，或列表为空。核对英文界面、月份和显示设置。 |
| `loading`、`stale_screen` | 列表不稳定或读屏过慢。等加载完成，降低机器负载后重试。 |
| `lost_overlap`、`cut_top`、`cut_bottom`、`duplicate` | 两屏无法衔接、边卡不全或重复位置不明。上滑后只有纯色封面可对照时也会报 `lost_overlap`。请等封面载入，私下核对列表和记录，从原会话重跑。 |
| `busy`、`unsafe_path` | 有其他写者时等它退出。路径不安全时检查链接、所有者和权限。 |
| `conflict` | 进度、登记或成品不一致。保留原件和记录，勿覆盖或删除。若误移或改名，把原文件或目录按原名放回原位再重跑。代理下载的视频若名为 `YYYY-MM-DD-短名-10位摘要.mp4`，也可能触发此提示。请检查 `downloads/` 里的视频和 `processed/` 里的同名目录（去掉 `.mp4`）。截屏或提取文字后，即使只剩目录也会报冲突。请对照下载记录和 `redroid-*.jsonl` 中的 `name`。确认来自其他下载且没有对应登记后，把文件和目录一起移走，再重跑。只剩一项就移走那一项。 |
| `unsupported` | 单卡失败表示原图解不开或尺寸不合，重试一次仍失败。没读出分段条但清单有视频时，通常按视频状态处理（`size`、`hole`、`no_match` 等见第 9 节）。此时若一张原图对上画面、另一张解不开且视频未匹配，记 `order_unconfirmed`。报告看不出是哪张原图，请按 `items` 逐张核对。微信自行管理缓存，重开本卡不会重新载入别的卡的原图。急需视频时，等命令退出后手动开卡，运行 `redroid-save`。原图解不开时仍可保存匹配的视频，尺寸不合时单卡命令也可能失败。若整轮停止，请检查媒体格式和屏幕尺寸。 |
| `hash_mismatch`、`unknown_result` | 校验失败或结果未知。检查传输，查明原因再试。 |
| `tool_error` | 检查工具和权限。若没有匹配的视频，原图解码超时也会报这个错误。登记目录所在的磁盘不支持加锁时，`redroid-run` 会停止。 |

**不要移动或重命名已存文件。** 重启后由机主恢复相同环境、目录和会话，更新截止时间，再运行同一命令。从列表头重扫，已完成项核对本机登记和实物后免点。缓存清空不影响已保存判断。进度和成品分开写入，若入库后中断，重试可复用原件。
