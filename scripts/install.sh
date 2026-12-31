#!/usr/bin/env bash
# User bootstrap, including macOS Bash 3.2. Run with bash, do not source.
set -u
trap 'exit 130' INT
source_spec='wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip'
uv_help=https://docs.astral.sh/uv/getting-started/installation/
python_help=https://www.python.org/downloads/
project=https://github.com/amyteq/at_wxclip
installer=https://astral.sh/uv/install.sh
original_path=$PATH
export UV_PYTHON_DOWNLOADS=manual

stop() {
    printf '已停止，请手动核对。Stopped. Check manually. %s\n' "$2" >&2
    exit "$1"
}

confirm() {
    local answer
    printf '%s\n同意安装？Install? [y/N] ' "$1"
    IFS=$' \t\r\n' read -r answer || stop 1 "$2"
    case "$answer" in
        y|Y|[Yy][Ee][Ss]) ;;
        *) stop 1 "$2" ;;
    esac
}

# A broken command must not be mistaken for a missing one.
check_version() {
    local output pattern="^$2 [0-9]+[.][0-9]+([.][0-9]+)?((a|b|rc)[0-9]+)?([+ ].*)?$"
    output=$("$1" --version 2>&1) || stop "$?" "$3"
    [[ "$output" != *$'\n'* && "$output" =~ $pattern ]] || stop 1 "$3"
    printf '%s --version OK\n' "$1"
}

check_uv() {
    if ! command -v uv >/dev/null; then
        local dir
        for dir in "${UV_INSTALL_DIR:-}" "${XDG_BIN_HOME:-}" "$HOME/.local/bin"; do
            if [[ -n "$dir" && -x "$dir/uv" ]]; then
                export PATH="$dir:$PATH"
                break
            fi
        done
    fi
    if command -v uv >/dev/null; then
        check_version uv uv "$uv_help"
        have_uv=1
    fi
}

find_tool() {
    app=$(command -v wx-dlh || :)
    if (( have_uv )); then
        tool_dir=$(uv tool dir --bin 2>/dev/null) || stop "$?" "$uv_help"
        [[ "$tool_dir" == /* && "$tool_dir" != *$'\n'* ]] || stop 1 "$uv_help"
        local candidate="$tool_dir/wx-dlh"
        if [[ -e "$candidate" || -L "$candidate" ]]; then
            [[ -x "$candidate" && -f "$candidate" ]] || stop 1 "$project"
            [[ -z "$app" || "$app" -ef "$candidate" ]] || stop 1 "$project"
            app="$candidate"
        fi
    fi
}

start_wizard() {
    local help uv_path
    uv_path=$(command -v uv || :)
    export PATH="${app%/*}:$PATH"
    check_version wx-dlh wx-dlh "$project"
    help=$(wx-dlh setup --help 2>&1) || stop "$?" "$project"
    [[ "$help" == *"wx-dlh setup"*--check* && "$help" == *--lang* ]] || stop 1 "$project"
    if ! PATH=$original_path command -v wx-dlh >/dev/null; then
        printf '新终端找不到 wx-dlh。A new terminal will not find wx-dlh.\n'
        if [[ -n $uv_path ]]; then
            [[ $uv_path == /* ]] || uv_path="$PWD/$uv_path"
            uv_path=${uv_path//\\/\\\\}
            uv_path=${uv_path//\"/\\\"}
            uv_path=${uv_path//\$/\\\$}
            uv_path=${uv_path//\`/\\\`}
            printf '可手动运行下行命令修改启动文件。Run this yourself to edit your shell profile.\n'
            printf '"%s" tool update-shell\n' "$uv_path"
        else
            printf '请手动把此目录加入 PATH。Add this folder to PATH yourself. %s\n' "${app%/*}"
        fi
        printf '修改后请重开终端。Reopen your terminal after the change.\n'
    fi
    export WX_DLH_BOOTSTRAP=1
    wx-dlh setup
    exit "$?"
}

printf '检查本机命令。Checking local commands.\n'
have_uv=0
check_uv
find_tool
[[ -z "$app" ]] || start_wizard
if python_path=$(command -v python3) &&
    { [[ $OSTYPE != darwin* || $python_path != "/usr/bin/python3" ]] || xcode-select -p >/dev/null 2>&1; }; then
    check_version python3 Python "$python_help"
else
    printf '未找到可用的 Python。No usable Python found.\n'
fi

if (( ! have_uv )); then
    command -v curl >/dev/null || stop 1 "$uv_help"
    file=$(umask 077; mktemp "${TMPDIR:-/tmp}/wx-dlh.XXXXXXXX") || stop "$?" "$uv_help"
    trap 'rm -f -- "$file"' EXIT
    download=(curl -fsSL "$installer" -o "$file")
    install=(sh "$file")
    confirm "下载 Astral 安装器并为当前用户安装 uv，不改启动文件。
Download from Astral and install uv for this user without editing shell profiles.
curl -fsSL $installer -o \"$file\"
UV_NO_MODIFY_PATH=1 sh \"$file\"" "$uv_help"
    "${download[@]}" || stop "$?" "$uv_help"
    UV_NO_MODIFY_PATH=1 "${install[@]}" || stop "$?" "$uv_help"
    rm -f -- "$file" || stop "$?" "$uv_help"
    trap - EXIT
    check_uv
    (( have_uv )) || stop 1 "请重开终端。Reopen your terminal. $uv_help"
    find_tool
    [[ -z "$app" ]] || start_wizard
fi

find_python=(uv python find --no-python-downloads 3.12)
code=0
found=$("${find_python[@]}" 2>&1) || code=$?
if (( code )); then
    case "$found" in
        *"No interpreter found"*|*"No Python 3.12"*) ;;
        *) stop "$code" "$python_help" ;;
    esac
    python_install=(uv python install 3.12)
    confirm "通过 Astral uv 下载并安装用户版 Python 3.12。
Download and install Python 3.12 for this user via Astral uv.
${python_install[*]}" "$python_help"
    "${python_install[@]}" || stop "$?" "$python_help"
    found=$("${find_python[@]}" 2>&1) || stop "$?" "$python_help"
fi
[[ "$found" == /* && "$found" != *$'\n'* ]] || stop 1 "$python_help"

tool_install=(uv tool install --python 3.12 "$source_spec")
confirm "从 GitHub 为当前用户安装 wx-dlh 和所声明的依赖。
Install wx-dlh from GitHub and its declared dependencies for this user.
uv tool install --python 3.12 \"$source_spec\"" "$project"
"${tool_install[@]}" || stop "$?" "$project"
[[ -x "$tool_dir/wx-dlh" ]] || stop 1 "请重开终端。Reopen your terminal. $project"
app="$tool_dir/wx-dlh"
start_wizard
