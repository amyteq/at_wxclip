# 在 M5 Mac 上重建 Redroid 平板

这份指南只覆盖 [#82 的 AC7](https://github.com/amyteq/at_wxclip/issues/82)。全程用新的 Lima 虚拟机和空数据盘。Redroid 需要特权容器，Docker 命令只在这台虚拟机里执行。保留原实例，不沿用旧清单的代理、证书或隧道。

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

## 已有证据和待验证项

- [2026-10-13 的记录](https://github.com/amyteq/at_wxclip/issues/30#issuecomment-6122601206)覆盖编译、旧容器就地修复及重启、另建派生镜像和检查内容。仍在用的是从原镜像创建后就地修复的容器。图形库修复针对 YUV 布局。
- 仍在用的修复库摘要是 `aa49a1cfad325be990b5b619b1dafbab1857a57c5f3d6ba867289f6f539b8d37`，其中带有当时的编译目录和调试信息。2026-12-28 用同一条 `llvm-strip` 命令处理它，得到第 3 步的固定值。用 Linux 版 NDK r30 在另外的目录重新编译，结果相同，Android 会加载的 22 个节逐字节一致。macOS 版 NDK 尚未按新脚本编译过，处理后的库也没有在 Android 里运行过。
- [2026-12-29 的显示记录](https://github.com/amyteq/at_wxclip/issues/82)中，后来加的 `debug.egl.finish=1` 消除了黑屏。开、关、再开、重启后的亮度依次为 185、16、185、200。原分辨率约 2 帧/秒，调整后约 13 帧/秒。这些读数只供参照。
- **验证 #82 的 AC6 时，从平板正在运行的状态开始。** 只用 `limactl stop` 和 `limactl start` 停启虚拟机，不执行第 8 步的 `docker stop`，也不用 `docker start` 帮容器恢复。连续冷启动两次，每次记录内核版本、`binder_linux` 模块是否已安装、容器是否自行恢复以及需要哪些人工干预。
- [2026-12-29 的两次冷启动记录](https://github.com/amyteq/at_wxclip/issues/82#issuecomment-8165931582)只覆盖现有虚拟机，内核和模块的变化见第 1 步。两次容器都自行恢复，但每次都要手工恢复原来的宿主端口转发。后来在同一台虚拟机上改用第 1 步的固定转发，再次停启虚拟机后就能直接连接。
- 尚未从派生镜像启动 Android，也未在干净虚拟机按本指南跑通。仓库根目录的 `python -m pytest -q -rs tests/test_redroid_m5.py` 只做离线检查。其余验收进度见 [#82](https://github.com/amyteq/at_wxclip/issues/82)，只公开脱敏结果。
