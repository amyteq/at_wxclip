# Run this file in a regular PowerShell window. Do not dot-source it.
$Source = 'wx-dlh @ https://github.com/amyteq/at_wxclip/archive/refs/heads/main.zip'
$UvHelp = 'https://docs.astral.sh/uv/getting-started/installation/'
$PythonHelp = 'https://www.python.org/downloads/'
$Project = 'https://github.com/amyteq/at_wxclip'
$AbsolutePath = '^(?:[a-z]:[\\/]|\\\\)[^\r\n]*\z'
$OriginalPath = $env:PATH
$Downloads = $env:UV_PYTHON_DOWNLOADS
$NoModify = $env:UV_NO_MODIFY_PATH
$Bootstrap = $env:WX_DLH_BOOTSTRAP
$env:UV_PYTHON_DOWNLOADS = 'manual'

function Stop-Bootstrap([int]$Code, [string]$HelpUrl) {
    Write-Host "已停止，请手动核对。Stopped. Check manually. $HelpUrl"
    if ($Code -eq -1073741510) { exit 130 }
    exit $Code
}

function Find-Application([string]$Name) {
    foreach ($entry in Get-Command $Name -CommandType Application -All -ErrorAction SilentlyContinue) {
        if ($entry.Path -notmatch '\\WindowsApps\\' -and $entry.Extension -eq '.exe') {
            return $entry.Path
        }
    }
}

function Confirm-Install([string]$Description, [string]$HelpUrl) {
    Write-Host $Description
    $answer = [Console]::ReadLine()
    if ($null -eq $answer -or $answer.Trim() -notin @('y', 'yes')) {
        Stop-Bootstrap 1 $HelpUrl
    }
}

function Invoke-Checked([string]$File, [string[]]$Arguments, [string]$HelpUrl) {
    $output = & $File @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) { Stop-Bootstrap $LASTEXITCODE $HelpUrl }
    return ($output -join [Environment]::NewLine).Trim()
}

function Test-Version([string]$File, [string]$Name, [string]$HelpUrl) {
    $version = Invoke-Checked $File @('--version') $HelpUrl
    if ($version -notmatch "^$Name [0-9]+\.[0-9]+(\.[0-9]+)?((a|b|rc)[0-9]+)?([+ ][^\r\n]*)?$") {
        Stop-Bootstrap 1 $HelpUrl
    }
    Write-Host "$Name --version OK"
}

function Find-Uv {
    $file = Find-Application 'uv.exe'
    if (!$file) {
        foreach ($dir in @($env:UV_INSTALL_DIR, $env:XDG_BIN_HOME, "$HOME\.local\bin")) {
            if ($dir -and (Test-Path -LiteralPath "$dir\uv.exe" -PathType Leaf)) {
                $env:PATH = "$dir;$env:PATH"
                $file = (Get-Item -LiteralPath "$dir\uv.exe").FullName
                break
            }
        }
    }
    if ($file) { Test-Version $file 'uv' $UvHelp }
    return $file
}

function Find-Wizard {
    $entry = Get-Command 'wx-dlh' -ErrorAction SilentlyContinue
    if ($entry -and ($entry.CommandType -ne 'Application' -or $entry.Extension -ne '.exe')) {
        Stop-Bootstrap 1 $Project
    }
    $app = $entry.Path
    if ($Uv) {
        $dir = Invoke-Checked $Uv @('tool', 'dir', '--bin') $UvHelp
        if ($dir -notmatch $AbsolutePath) { Stop-Bootstrap 1 $UvHelp }
        $candidate = Join-Path $dir 'wx-dlh.exe'
        if (Test-Path -LiteralPath $candidate) {
            if ($app -and $app -ne $candidate) { Stop-Bootstrap 1 $Project }
            $app = $candidate
        }
    }
    return $app
}

function Start-Wizard([string]$App) {
    if (!$App) { Stop-Bootstrap 1 "请重开终端。Reopen your terminal. $Project" }
    $env:PATH = "$(Split-Path -Parent $App);$env:PATH"
    Test-Version $App 'wx-dlh' $Project
    $usage = Invoke-Checked $App @('setup', '--help') $Project
    if (!$usage.Contains('wx-dlh setup') -or !$usage.Contains('--check') -or !$usage.Contains('--lang')) {
        Stop-Bootstrap 1 $Project
    }
    $wizardPath = $env:PATH
    $env:PATH = $OriginalPath
    if (!(Find-Application 'wx-dlh.exe')) {
        Write-Host '新终端找不到 wx-dlh。A new terminal will not find wx-dlh.'
        if ($Uv) {
            Write-Host '可手动运行下行命令修改用户 PATH。Run this yourself to edit your user PATH.'
            Write-Host ('& "{0}" tool update-shell' -f $Uv.Replace('`', '``').Replace('$', '`$'))
        } else {
            Write-Host "请手动把此目录加入 PATH。Add this folder to PATH yourself. $(Split-Path -Parent $App)"
        }
        Write-Host '修改后请重开终端。Reopen your terminal after the change.'
    }
    $env:PATH = $wizardPath
    $env:WX_DLH_BOOTSTRAP = '1'
    & $App 'setup'
    if ($LASTEXITCODE -eq -1073741510) { exit 130 }
    exit $LASTEXITCODE
}

function Find-Python {
    $arguments = @('python', 'find', '--no-python-downloads', '3.12')
    $output = & $Uv @arguments 2>&1
    $code = $LASTEXITCODE
    if ($code -eq 0) {
        if (($output -join [Environment]::NewLine) -notmatch $AbsolutePath) { Stop-Bootstrap 1 $PythonHelp }
        return $true
    }
    if (($output -join ' ') -match 'No interpreter found|No Python 3\.12') { return $false }
    Stop-Bootstrap $code $PythonHelp
}

try {
    Write-Host '检查本机命令。Checking local commands.'
    $Uv = Find-Uv
    $App = Find-Wizard
    if ($App) { Start-Wizard $App }
    $Python = Find-Application 'python.exe'
    if ($Python) { Test-Version $Python 'Python' $PythonHelp }
    else { Write-Host '未找到 Python 解释器。Python interpreter not found.' }
    if (!$Uv) {
        $url = 'https://astral.sh/uv/install.ps1'
        $file = Join-Path ([IO.Path]::GetTempPath()) ("wx-dlh-" + [guid]::NewGuid() + ".ps1")
        $shell = (Get-Process -Id $PID).Path
        Confirm-Install "从 Astral 为当前用户安装 uv，不改配置。Install uv for this user from Astral without profile changes.
Invoke-WebRequest -UseBasicParsing -Uri '$url' -OutFile '$file'
UV_NO_MODIFY_PATH=1
& '$shell' -NoProfile -File '$file'
同意安装？Install? [y/N]" $UvHelp
        $temp = [IO.File]::Open($file, 'CreateNew', 'Write', 'None')
        try {
            $temp.Dispose()
            Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $file -ErrorAction Stop
            $env:UV_NO_MODIFY_PATH = '1'
            & $shell -NoProfile -File $file
            if ($LASTEXITCODE -ne 0) { Stop-Bootstrap $LASTEXITCODE $UvHelp }
        } finally {
            Remove-Item -LiteralPath $file -Force -ErrorAction Stop
        }
        $Uv = Find-Uv
        if (!$Uv) { Stop-Bootstrap 1 "请重开终端。Reopen your terminal. $UvHelp" }
        $App = Find-Wizard
        if ($App) { Start-Wizard $App }
    }

    if (!(Find-Python)) {
        Confirm-Install "通过 Astral uv 为当前用户安装 Python。Install Python for this user via Astral uv.
uv python install 3.12
同意安装？Install? [y/N]" $PythonHelp
        & $Uv python install 3.12
        if ($LASTEXITCODE -ne 0) { Stop-Bootstrap $LASTEXITCODE $PythonHelp }
        if (!(Find-Python)) { Stop-Bootstrap $LASTEXITCODE $PythonHelp }
    }
    Confirm-Install "从 GitHub 为当前用户安装 wx-dlh 及依赖。Install wx-dlh from GitHub and its dependencies for this user.
uv tool install --python 3.12 ""$Source""
同意安装？Install? [y/N]" $Project
    & $Uv tool install --python 3.12 $Source
    if ($LASTEXITCODE -ne 0) { Stop-Bootstrap $LASTEXITCODE $Project }
    Start-Wizard (Find-Wizard)
} catch [System.Management.Automation.PipelineStoppedException] {
    exit 130
} catch {
    Write-Host "检查或安装失败，请手动核对。Check or install failed. $UvHelp $Project"
    exit 1
} finally {
    $env:PATH = $OriginalPath
    $env:UV_PYTHON_DOWNLOADS = $Downloads
    $env:UV_NO_MODIFY_PATH = $NoModify
    $env:WX_DLH_BOOTSTRAP = $Bootstrap
}
