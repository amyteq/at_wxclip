"""Offline checks for the M5 recipe. No VM, container engine or Android required."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from ruamel.yaml import YAML

RECIPE = Path(__file__).resolve().parents[1] / "scripts/redroid-m5"
BASE = "redroid/redroid@sha256:5a42a569ee1d7c71796c0385e906cbaa4c3e0a162a56d9f26b29bdb1befac13b"
STOCK = "0ae2ffa900c5d3d4381f1eaad1c61da1e9a2b0a9cead697db44f20a4e02a9f50"
WRAPPER = "2b5a443e864904c4f93ab8e1b0fc64905d3ed5133d1d172576e37693f51bbbf4"
IMAGE = "sha256:" + "a" * 64
DATA = "redroid-wechat/data-galaxy"
NAME = "redroid-wechat-galaxy"
LIBRARIES = [f"{WRAPPER} gralloc.redroid.so", f"{STOCK} gralloc.redroid.stock.so"]


@pytest.mark.parametrize(
    "shell,script",
    [
        ("sh", "build-native.sh"),
        ("bash", "build-image.sh"),
        ("bash", "create-galaxy-tablet.sh"),
        ("bash", "night.sh"),
    ],
)
def test_shell_syntax(shell, script):
    subprocess.run([shell, "-n", RECIPE / script], check=True)


@pytest.fixture
def vm():
    return YAML(typ="safe").load(RECIPE / "redroid-m5.yaml")


def test_vm_loopback(vm):
    assert vm["vmType"] == "vz" and vm["arch"] == "aarch64"
    assert (vm["cpus"], vm["memory"], vm["disk"]) == (4, "6GiB", "40GiB")
    assert vm["images"] == [
        {
            "location": "https://cloud-images.ubuntu.com/releases/noble/release-20260926/"
            "ubuntu-24.04-server-cloudimg-arm64.img",
            "arch": "aarch64",
            "digest": "sha256:1d6bffe64b848468ac97f821d369a4846d983de1800ccf6b5ec8853e85cefc55",
        }
    ]
    assert vm["mounts"] == [] and vm["ssh"]["forwardAgent"] is False
    assert vm["portForwards"] == [
        {
            "guestIP": "127.0.0.1",
            "guestPort": 5557,
            "hostIP": "127.0.0.1",
            "hostPort": 15557,
            "static": True,
        },
        {"guestIP": "0.0.0.0", "guestPortRange": [1, 65535], "proto": "any", "ignore": True},
    ]


def test_kernel_modules(vm):
    provision = vm["provision"][0]["script"]
    probe = vm["probes"][0]["script"]
    for script in (provision, probe):
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        assert 'test "$(getconf PAGESIZE)" = 4096' in script
    install = next(line for line in provision.splitlines() if line.startswith("apt-get install"))
    assert {"docker.io", "linux-image-generic"} <= set(install.split())
    assert "linux-modules-extra-$(uname -r)" in install
    assert "modprobe binder_linux devices=binder,hwbinder,vndbinder" in provision
    assert "binder_linux > /etc/modules-load.d/" in provision
    assert "systemctl enable --now docker" in provision
    assert "grep -q -w binder /proc/filesystems" in probe
    assert "sudo docker info" in probe


def stub(path, body):
    path.write_text(f"#!/bin/bash\nset -eu\n{body}\n")
    path.chmod(0o755)


@pytest.mark.parametrize(
    "target,value,call_count",
    [
        ("serial", None, 0),
        ("serial", "", 0),
        ("tablet", None, 1),
        ("tablet", "", 1),
        ("vm", None, 2),
        ("vm", "", 2),
        (None, None, 3),
    ],
)
def test_shutdown_targets(tmp_path, target, value, call_count):
    root = RECIPE.parents[1]
    guide = root / "docs/redroid-m5.md"
    if not guide.exists() and (root / "PKG-INFO").is_file() and not (root / ".git").exists():
        pytest.skip("The source distribution omits docs/redroid-m5.md")
    step = guide.read_text(encoding="utf-8").split("\n## 8.", 1)[1].split("\n## ", 1)[0]
    item = step.split("\n4. **退出和停机", 1)[1].split("\n### ", 1)[0]
    (block,) = re.findall(r"```bash\n(adb disconnect .*?)\n```", item, re.DOTALL)
    assert block.splitlines()[0].endswith("</dev/null")

    bash = shutil.which("bash")
    for command in ("adb", "m5vm", "limactl"):
        stub(tmp_path / command, r"""printf '%s' "${0##*/}"; printf '\t%s' "$@"; echo""")
    env = {"PATH": str(tmp_path), "serial": "device", "tablet": NAME, "vm": "machine"}
    if target:
        env[target] = value
    result = subprocess.run(
        [bash, "-c", block],
        cwd=tmp_path,
        env={key: val for key, val in env.items() if val is not None},
        capture_output=True,
        text=True,
    )
    expected = [
        ["adb", "disconnect", "device"],
        ["m5vm", "sudo", "docker", "stop", NAME],
        ["limactl", "stop", "machine"],
    ]
    assert [line.split("\t") for line in result.stdout.splitlines()] == expected[:call_count]
    if target:
        assert result.returncode != 0 and target in result.stderr
    else:
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("revision", ["30.0.16248370", "29.0.0"])
def test_native_build(tmp_path, revision):
    ndk = tmp_path / "android-ndk-r30"
    tools = ndk / "toolchains/llvm/prebuilt/darwin-x86_64/bin"
    tools.mkdir(parents=True)
    (ndk / "source.properties").write_text(f"Pkg.Revision = {revision}\n")
    log = tmp_path / "compiler"
    stub(tools / "aarch64-linux-android33-clang", 'echo "$*" >> compiler')
    stub(tools / "llvm-strip", 'echo "$*" >> compiler')
    result = subprocess.run(
        ["sh", RECIPE / "build-native.sh", ndk, tmp_path], cwd=tmp_path, capture_output=True
    )
    if revision != "30.0.16248370":
        assert result.returncode != 0 and not log.exists()
        return
    assert result.returncode == 0, result.stderr
    compile_args, strip_args = log.read_text().splitlines()
    assert str(RECIPE / "gralloc_wrapper.c") in compile_args
    assert "-Wl,-z,max-page-size=4096" in compile_args
    assert f"-o {tmp_path}/gralloc.redroid.so" in compile_args
    assert strip_args == f"--strip-all --remove-section=.comment {tmp_path}/gralloc.redroid.so"


@pytest.fixture
def run_recipe(tmp_path):
    """Restrict PATH, redirect privileged mkdir to tmp_path and run the guest shell locally."""
    commands = tmp_path / "bin"
    commands.mkdir()
    for tool in ("bash", "cat", "cp", "dirname", "install", "mktemp", "rm", "tar"):
        (commands / tool).symlink_to(shutil.which(tool))
    log = tmp_path / "calls"
    log.touch()
    stub(
        commands / "sudo",
        """
case "$1" in
    docker|cat) exec "$@" ;;
    mkdir)
        dir=${!#}
        [[ "$dir" == /var/lib/redroid-wechat* ]]
        exec /bin/mkdir "${@:2:$#-2}" "$TMPDIR/${dir#/var/lib/}" ;;
    *) exit 1 ;;
esac""",
    )
    stub(commands / "ss", 'echo "${LISTENER:-}"')
    stub(commands / "stat", 'echo "${OWNER_MODE:-0:0 644}"')
    stub(
        commands / "docker",
        """
echo "$*" >> "$TMPDIR/calls"
case "$*" in
    "container ls "*) echo "${EXISTING:-}" ;;
    "image inspect "*)
        [[ "${MISSING:-}" != yes ]]
        echo "$LOCAL_ID" ;;
    "build "*)
        cp -pR "${!#}" "$TMPDIR/context"
        while [[ "$1" != --iidfile ]]; do shift; done
        echo "$BUILD_ID" > "$2" ;;
    "run "*|"rm -v cid") ;;
    "create --pull=never --platform=linux/arm64 "*) echo cid ;;
    "cp -a cid:/vendor/lib64/hw/"*) cp "$TMPDIR/${3##*/}" "$4" ;;
    *) exit 1 ;;
esac""",
    )
    stub(
        commands / "limactl",
        """
[[ "$1 $2 $3" == "shell --workdir=/tmp redroid-m5-rebuild" ]]
shift 3
exec "$@" """,
    )
    # Synthetic libraries contain their expected digest. Exercise both checksum gates.
    stub(commands / "shasum", '[[ "$1 $2" == "-a 256" ]]\necho "$(cat "$3")  $3"')
    stub(
        commands / "sha256sum",
        """
[[ "$*" == "-c -" ]]
while read -r digest file; do
    echo "$digest $file" >> "$TMPDIR/checks"
    if [[ "$file" == "${CORRUPT:-}" || "$digest" != "$(cat "$file")" ]]; then
        echo "$file: FAILED"
        exit 1
    fi
done""",
    )
    (tmp_path / "gralloc.redroid.so").write_text(WRAPPER)
    (tmp_path / "gralloc.redroid.stock.so").write_text(STOCK)

    def run(script="create-galaxy-tablet.sh", arg=IMAGE, **settings):
        env = {"PATH": str(commands), "TMPDIR": str(tmp_path), "LOCAL_ID": IMAGE, "BUILD_ID": IMAGE}
        result = subprocess.run(
            ["bash", RECIPE / script, arg],
            cwd=tmp_path,
            env=env | settings,
            capture_output=True,
            text=True,
        )
        return result, log.read_text().splitlines()

    return run


def test_fresh_tablet(run_recipe, tmp_path):
    result, calls = run_recipe()
    assert result.returncode == 0, result.stderr
    assert any(line.startswith("container ls -a ") and f"name=^/{NAME}$" in line for line in calls)
    assert any(line.startswith("image inspect ") and IMAGE in line for line in calls)
    assert (tmp_path / "checks").read_text().splitlines() == LIBRARIES
    assert calls[-1] == "rm -v cid"
    assert (tmp_path / DATA).stat().st_mode & 0o777 == 0o700
    assert [line for line in calls if line.startswith("run ")] == [
        f"run -d --name {NAME} --privileged --restart unless-stopped --pull=never "
        f"--platform linux/arm64 --mount type=bind,src=/var/lib/{DATA},dst=/data "
        f"--publish 127.0.0.1:5557:5555 {IMAGE} "
        "androidboot.use_memfd=1 androidboot.redroid_gpu_mode=guest "
        "androidboot.redroid_width=1752 androidboot.redroid_height=2800 "
        "androidboot.redroid_dpi=340 androidboot.redroid_fps=30 "
        "ro.build.characteristics=tablet ro.product.brand=samsung ro.product.manufacturer=samsung "
        "ro.product.model=SM-X800 ro.product.device=gts8pwifi ro.product.name=gts8pwifi"
    ]


@pytest.mark.parametrize("existing", ["", NAME], ids=["orphaned", "with_container"])
def test_existing_data(run_recipe, tmp_path, existing):
    data = tmp_path / DATA
    data.mkdir(parents=True)
    data.chmod(0o750)
    (data / "marker").write_text("keep")
    result, calls = run_recipe(EXISTING=existing)
    assert result.returncode != 0 and (existing or DATA) in result.stderr
    assert not any(line.startswith("run ") for line in calls)
    assert (data / "marker").read_text() == "keep"
    assert data.stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize(
    "settings,reason",
    [
        ({"EXISTING": NAME}, NAME),
        ({"MISSING": "yes"}, IMAGE),
        ({"LOCAL_ID": BASE}, IMAGE),
        ({"arg": ""}, "build-image.sh"),
        ({"arg": "redroid:latest"}, "redroid:latest"),
        ({"LISTENER": "busy"}, "5557"),
        ({"CORRUPT": "gralloc.redroid.so"}, "gralloc.redroid.so: FAILED"),
        ({"CORRUPT": "gralloc.redroid.stock.so"}, "gralloc.redroid.stock.so: FAILED"),
        ({"OWNER_MODE": "1000:1000 644"}, "owner or mode"),
    ],
    ids=[
        "existing_container",
        "missing_image",
        "wrong_local_id",
        "missing_build_id",
        "tag",
        "port_busy",
        "wrong_wrapper",
        "wrong_stock",
        "wrong_owner",
    ],
)
def test_refuse_launch(run_recipe, tmp_path, settings, reason):
    result, calls = run_recipe(**settings)
    assert result.returncode != 0 and reason in result.stderr
    assert not any(line.startswith("run ") for line in calls)
    assert not (tmp_path / DATA).exists()


def test_pins_match(run_recipe, tmp_path):
    instructions = [
        line
        for line in (RECIPE / "Dockerfile").read_text().splitlines()
        if line and not line.startswith("#")
    ]
    assert instructions == [
        f"FROM {BASE}",
        "COPY --chown=0:0 gralloc.redroid.so /vendor/lib64/hw/gralloc.redroid.so",
        "COPY --chown=0:0 gralloc.redroid.stock.so /vendor/lib64/hw/gralloc.redroid.stock.so",
    ]
    result, calls = run_recipe("build-image.sh", tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == IMAGE
    context = tmp_path / "context"
    assert {p.name for p in context.iterdir()} == {
        "Dockerfile",
        "gralloc.redroid.so",
        "gralloc.redroid.stock.so",
    }
    assert (context / "Dockerfile").read_bytes() == (RECIPE / "Dockerfile").read_bytes()
    assert all(p.stat().st_mode & 0o777 == 0o644 for p in context.iterdir())
    assert (tmp_path / "checks").read_text().splitlines() == LIBRARIES
    assert any(line.startswith("image inspect ") and BASE in line for line in calls)
    (build,) = [line for line in calls if line.startswith("build ")]
    assert {"--pull=false", "--network=none", "--platform=linux/arm64"} <= set(build.split())


@pytest.mark.parametrize("library", ["gralloc.redroid.so", "gralloc.redroid.stock.so"])
@pytest.mark.parametrize("guest", [False, True], ids=["mac", "vm"])
def test_wrong_library(run_recipe, tmp_path, library, guest):
    if not guest:
        (tmp_path / library).write_text("0" * 64)
    result, calls = run_recipe("build-image.sh", tmp_path, CORRUPT=library if guest else "")
    assert result.returncode != 0
    assert not calls and not result.stdout
    assert (tmp_path / "checks").exists() == guest
    if not guest:
        assert library in result.stderr and "0" * 64 in result.stderr


def test_yuv_layout(tmp_path):
    compiler = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if not compiler:
        pytest.skip("No host C compiler (cc, clang or gcc)")
    exe = tmp_path / "test_yuv_layout"
    subprocess.run(
        [compiler, "-std=c11", "-UNDEBUG", RECIPE / "test_yuv_layout.c", "-o", exe],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run([exe], cwd=tmp_path, check=True)


@pytest.mark.parametrize(
    "code,idle,after",
    [
        (0, 600_000_000_001, ["limactl stop vm-a", "pmset sleepnow"]),
        (0, 5, ["limactl stop vm-a"]),
        (1, 600_000_000_001, []),
    ],
)
def test_night_closes_only_after_a_normal_end(tmp_path, code, idle, after):
    calls = tmp_path / "calls"
    for name, extra in {
        "wx-dlh": f"exit {code}",
        "limactl": "",
        "pmset": "exit 1",
        "ioreg": f"""echo '  | "HIDIdleTime" = {idle}'""",
    }.items():
        note = "" if name == "ioreg" else f'echo "{name} $*" >> "{calls}"'
        (tmp_path / name).write_text(f"#!/bin/sh\n{note}\n{extra}\n")
        (tmp_path / name).chmod(0o755)
    script = RECIPE / "night.sh"
    subprocess.run(
        ["bash", "-c", '. "$0" "$@"; wait', script, "vm-a", "UNTIL", "--count", "2"],
        input="A chat\n",
        text=True,
        check=True,
        timeout=20,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "WX_DLH_CAPTURE_DIR": str(tmp_path / "out")},
    )
    run = "wx-dlh redroid-run --conversation A chat --until UNTIL --vm vm-a --count 2"
    assert calls.read_text().splitlines() == [run, *after]
    log = tmp_path / "out/redroid-night.log"
    assert log.stat().st_mode & 0o777 == 0o600
    assert f"redroid-run exit {code}" in log.read_text() and "A chat" not in log.read_text()
    assert ("SleepDisabled" in log.read_text()) == ("pmset sleepnow" in after)
