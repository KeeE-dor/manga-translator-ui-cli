<#
.SYNOPSIS
    Build a self-contained portable Windows bundle for manga-translator-ui-cli.

.DESCRIPTION
    Packages a clean copy of the repository and the local Conda Python environment
    into a path-independent portable folder and optional .7z / .zip archive.
    Private configs (.env, config/config.json, config/cli_config.json, presets/,
    result/, custom prompts) are strictly excluded.

.PARAMETER EnvDir
    Source Conda / Python environment directory. Default: auto-detect 'manga-env' or D:\Anaconda\envs\manga-env.

.PARAMETER OutputDir
    Output directory under which the portable folder and archive are created. Default: .\dist\portable.

.PARAMETER BundleName
    Name of the portable bundle folder and archive stem. Default: manga-translator-ui-cli-portable.

.PARAMETER Format
    Archive format: '7z' (default, requires 7z.exe), 'zip', or 'dir' (folder only, no compression).

.PARAMETER CompressionLevel
    7z compression level 1..9 (default: 5, good balance of speed and size).

.PARAMETER SplitVolume
    Optional 7z split volume size, e.g. '1900m' for GitHub Releases (<2GB per file). Empty = single archive.

.PARAMETER IncludeModels
    Include the local models/ directory inside the bundle (substantially increases archive size).

.PARAMETER SkipVerify
    Skip running the bundled doctor self-check after staging.

.EXAMPLE
    .\build_portable.ps1
.EXAMPLE
    .\build_portable.ps1 -Format dir
.EXAMPLE
    .\build_portable.ps1 -Format 7z -SplitVolume 1900m
.EXAMPLE
    .\build_portable.ps1 -IncludeModels
#>

[CmdletBinding()]
param(
    [string]$EnvDir = "",
    [string]$OutputDir = "",
    [string]$BundleName = "manga-translator-ui-cli-portable",
    [ValidateSet("7z", "zip", "dir")]
    [string]$Format = "7z",
    [ValidateRange(1, 9)]
    [int]$CompressionLevel = 5,
    [string]$SplitVolume = "",
    [switch]$IncludeModels,
    [switch]$IncludeAllFonts,
    [switch]$SkipVerify
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($OutputDir)) {
    $OutputDir = Join-Path $RepoRoot "dist\portable"
}

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "=== $Message ===" -ForegroundColor Cyan
}

function Write-Utf8NoBom {
    param(
        [string]$Path,
        [string]$Content
    )
    $parent = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Invoke-Robocopy {
    param(
        [string]$Source,
        [string]$Destination,
        [string[]]$ExcludeDirs = @(),
        [string[]]$ExcludeFiles = @()
    )
    if (-not (Test-Path -LiteralPath $Source)) {
        throw "Source directory not found: $Source"
    }
    New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    $rcArgs = @(
        $Source,
        $Destination,
        "/E",
        "/MT:16",
        "/R:2",
        "/W:1",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NP"
    )
    if ($ExcludeDirs.Count -gt 0) {
        $rcArgs += "/XD"
        $rcArgs += $ExcludeDirs
    }
    if ($ExcludeFiles.Count -gt 0) {
        $rcArgs += "/XF"
        $rcArgs += $ExcludeFiles
    }
    & robocopy @rcArgs | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed (exit $LASTEXITCODE): $Source -> $Destination"
    }
}

# 1. Resolve source Python environment
Write-Step "1/6 Resolving source Python environment"
if ([string]::IsNullOrWhiteSpace($EnvDir)) {
    $candidates = @(
        "D:\Anaconda\envs\manga-env",
        (Join-Path $env:USERPROFILE "miniconda3\envs\manga-env"),
        (Join-Path $env:USERPROFILE "anaconda3\envs\manga-env")
    )
    $condaCmd = Get-Command conda -ErrorAction SilentlyContinue
    if ($condaCmd) {
        try {
            $info = (& conda info --json 2>$null) | ConvertFrom-Json
            foreach ($d in $info.envs) {
                if ((Split-Path -Leaf $d) -ieq "manga-env") {
                    $candidates = @($d) + $candidates
                }
            }
        } catch { }
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath (Join-Path $c "python.exe"))) {
            $EnvDir = $c
            break
        }
    }
}
if ([string]::IsNullOrWhiteSpace($EnvDir) -or -not (Test-Path -LiteralPath (Join-Path $EnvDir "python.exe"))) {
    throw "Could not locate Python environment (python.exe). Pass -EnvDir '<path-to-manga-env>'."
}
$EnvDir = (Resolve-Path -LiteralPath $EnvDir).Path
Write-Host "Source Env : $EnvDir" -ForegroundColor Green
Write-Host "Repo Root  : $RepoRoot" -ForegroundColor Green
Write-Host "Output Dir : $OutputDir" -ForegroundColor Green

$StageRoot = Join-Path $OutputDir $BundleName
$StagePython = Join-Path $StageRoot "python"
$StageApp = Join-Path $StageRoot "app"

if (Test-Path -LiteralPath $StageRoot) {
    Write-Host "Cleaning previous staging directory: $StageRoot" -ForegroundColor Yellow
    Remove-Item -LiteralPath $StageRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $StageRoot -Force | Out-Null

# 2. Copy Python environment (excluding caches & test suites)
Write-Step "2/6 Copying Python environment (this may take 1-2 minutes)"
Invoke-Robocopy `
    -Source $EnvDir `
    -Destination $StagePython `
    -ExcludeDirs @("__pycache__", "pkgs", "test", "tests", ".pytest_cache", "node_modules") `
    -ExcludeFiles @("*.pyc", "*.pyo", "*.pdb")

# Remove hardcoded editable / launcher artifacts that point to the build machine
$sitePackages = Join-Path $StagePython "Lib\site-packages"
$scriptsDir = Join-Path $StagePython "Scripts"

Get-ChildItem -LiteralPath $sitePackages -Filter "*cli_anything_manga_translator*" -ErrorAction SilentlyContinue | ForEach-Object {
    if ($_.Name -like "__editable__*") {
        Remove-Item -LiteralPath $_.FullName -Recurse -Force
    }
}
Get-ChildItem -LiteralPath $sitePackages -Filter "cli_anything_manga_translator-*.dist-info" -Directory -ErrorAction SilentlyContinue | ForEach-Object {
    $directUrl = Join-Path $_.FullName "direct_url.json"
    if (Test-Path -LiteralPath $directUrl) {
        Remove-Item -LiteralPath $directUrl -Force
    }
}
$hardcodedExe = Join-Path $scriptsDir "manga-translator-ui-cli.exe"
if (Test-Path -LiteralPath $hardcodedExe) {
    Remove-Item -LiteralPath $hardcodedExe -Force
}

# Write relative .pth and sitecustomize.py so portable python works from any folder
Write-Utf8NoBom -Path (Join-Path $sitePackages "manga_portable.pth") -Content @"
..\..\..\app\agent-harness
..\..\..\app
"@

Write-Utf8NoBom -Path (Join-Path $sitePackages "sitecustomize.py") -Content @"
import os
import sys

_py_dir = os.path.dirname(os.path.abspath(sys.executable))
for _rel in ("", os.path.join("Library", "bin"), os.path.join("Library", "usr", "bin"), "DLLs"):
    _cand = os.path.join(_py_dir, _rel) if _rel else _py_dir
    if os.path.isdir(_cand):
        try:
            os.add_dll_directory(_cand)
        except (AttributeError, OSError):
            pass
"@

# 3. Copy clean application code (strict allowlist; zero secrets / private files)
Write-Step "3/6 Copying clean application files (excluding private configs & outputs)"
New-Item -ItemType Directory -Path $StageApp -Force | Out-Null

$codeDirs = @(
    "agent-harness",
    "manga_translator",
    "desktop_qt_ui",
    "local_plugins"
)
foreach ($d in $codeDirs) {
    $src = Join-Path $RepoRoot $d
    if (Test-Path -LiteralPath $src) {
        Invoke-Robocopy `
            -Source $src `
            -Destination (Join-Path $StageApp $d) `
            -ExcludeDirs @("__pycache__", ".pytest_cache", "*.egg-info", "tests", ".font_cache") `
            -ExcludeFiles @("*.pyc", "*.pyo", "admin_config.json", "server_config.json", "*.log")
    }
}

# Copy fonts (default: only official base fonts; pass -IncludeAllFonts to bundle custom fonts)
$stageFonts = Join-Path $StageApp "fonts"
New-Item -ItemType Directory -Path $stageFonts -Force | Out-Null
if ($IncludeAllFonts -and (Test-Path -LiteralPath (Join-Path $RepoRoot "fonts"))) {
    Write-Host "Including ALL local fonts/..." -ForegroundColor Yellow
    Invoke-Robocopy -Source (Join-Path $RepoRoot "fonts") -Destination $stageFonts
} else {
    $officialFonts = @(
        "Arial-Unicode-Regular.ttf",
        "anime_ace.ttf",
        "anime_ace_3.ttf",
        "comic shanns 2.ttf",
        "msgothic.ttc",
        "msyh.ttc"
    )
    foreach ($ff in $officialFonts) {
        $fsrc = Join-Path $RepoRoot "fonts\$ff"
        if (Test-Path -LiteralPath $fsrc) {
            Copy-Item -LiteralPath $fsrc -Destination (Join-Path $stageFonts $ff) -Force
        }
    }
}

# Copy public SKILL.md
$skillSrc = Join-Path $RepoRoot "skills\manga-translator-ui-cli"
if (Test-Path -LiteralPath $skillSrc) {
    Invoke-Robocopy -Source $skillSrc -Destination (Join-Path $StageApp "skills\manga-translator-ui-cli")
}

# Copy sanitized config/ files and initialize clean defaults (via: agent)
$stageConfig = Join-Path $StageApp "config"
New-Item -ItemType Directory -Path $stageConfig -Force | Out-Null

$configFilesToCopy = @(
    "config\cli_config.example.json",
    "config\config-example.json",
    "config\config\translators.json"
)
foreach ($rel in $configFilesToCopy) {
    $src = Join-Path $RepoRoot $rel
    if (Test-Path -LiteralPath $src) {
        $dst = Join-Path $StageApp $rel
        New-Item -ItemType Directory -Path (Split-Path -Parent $dst) -Force | Out-Null
        Copy-Item -LiteralPath $src -Destination $dst -Force
    }
}

# Create clean default config.json and cli_config.json from clean git HEAD examples (fallback to disk)
$cleanCfgExample = $null
if (Get-Command git -ErrorAction SilentlyContinue) {
    try {
        $prevEapGit = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $gitOut = & git -C $RepoRoot show HEAD:config/config-example.json 2>$null
        $gitExit = $LASTEXITCODE
        $ErrorActionPreference = $prevEapGit
        if ($gitExit -eq 0 -and $gitOut) {
            $cleanCfgExample = ($gitOut -join "`n")
        }
    } catch { }
}
if ($cleanCfgExample) {
    Write-Utf8NoBom -Path (Join-Path $stageConfig "config-example.json") -Content $cleanCfgExample
}
Copy-Item -LiteralPath (Join-Path $stageConfig "config-example.json") -Destination (Join-Path $stageConfig "config.json") -Force
Copy-Item -LiteralPath (Join-Path $stageConfig "cli_config.example.json") -Destination (Join-Path $stageConfig "cli_config.json") -Force

# Copy only official dict/ files (no private user prompts)
$stageDict = Join-Path $StageApp "dict"
New-Item -ItemType Directory -Path $stageDict -Force | Out-Null
$officialDictFiles = @(
    "galtransl_dict.txt",
    "glossary_extraction_prompt.yaml",
    "mit_glossary.txt",
    "post_dict.txt",
    "pre_dict.txt",
    "prompt_example.yaml",
    "sakura_dict.txt",
    "system_prompt_hq.yaml",
    "system_prompt_hq_format.yaml",
    "system_prompt_line_break.yaml"
)
foreach ($f in $officialDictFiles) {
    $src = Join-Path $RepoRoot "dict\$f"
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination (Join-Path $stageDict $f) -Force
    }
}

# Create clean empty presets/ and models/ (optionally copy models)
New-Item -ItemType Directory -Path (Join-Path $StageApp "presets") -Force | Out-Null
$stageModels = Join-Path $StageApp "models"
if ($IncludeModels -and (Test-Path -LiteralPath (Join-Path $RepoRoot "models"))) {
    Write-Host "Including local models/ directory..." -ForegroundColor Yellow
    Invoke-Robocopy -Source (Join-Path $RepoRoot "models") -Destination $stageModels
} else {
    New-Item -ItemType Directory -Path $stageModels -Force | Out-Null
}

# Copy docs and license
foreach ($docFile in @("README.md", "CLI_DEPLOYMENT_AND_USAGE.md", "LICENSE.txt", "pyproject.toml")) {
    $src = Join-Path $RepoRoot $docFile
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination (Join-Path $StageApp $docFile) -Force
    }
}

# 4. Generate portable entrypoints & helper batch scripts
Write-Step "4/6 Generating portable launcher scripts"

$cliBatContent = @'
@echo off
setlocal
set "PORTABLE_ROOT=%~dp0"
set "MANGA_TRANSLATOR_ROOT=%PORTABLE_ROOT%app"
set "PYTHONPATH=%PORTABLE_ROOT%app\agent-harness;%PORTABLE_ROOT%app;%PYTHONPATH%"
set "HF_ENDPOINT=https://hf-mirror.com"
set "PYTHONUTF8=1"
set "PATH=%PORTABLE_ROOT%python;%PORTABLE_ROOT%python\Library\bin;%PORTABLE_ROOT%python\Scripts;%PATH%"
"%PORTABLE_ROOT%python\python.exe" -m cli_anything.manga_translator %*
exit /b %ERRORLEVEL%
'@
Write-Utf8NoBom -Path (Join-Path $StageRoot "manga-translator-ui-cli.bat") -Content $cliBatContent

# Also place a shim in python\Scripts\ so tools calling Scripts\manga-translator-ui-cli work
$scriptsShim = @'
@echo off
call "%~dp0..\..\manga-translator-ui-cli.bat" %*
exit /b %ERRORLEVEL%
'@
Write-Utf8NoBom -Path (Join-Path $scriptsDir "manga-translator-ui-cli.bat") -Content $scriptsShim

$doctorBatContent = @'
@echo off
chcp 65001 >nul
setlocal
echo ============================================================
echo   manga-translator-ui-cli Portable - Environment Check
echo ============================================================
echo.
call "%~dp0manga-translator-ui-cli.bat" doctor --no-gemlatch
echo.
echo (Tip: if you use GemLatch, run "manga-translator-ui-cli doctor" after starting GemLatch)
echo.
pause
'@
Write-Utf8NoBom -Path (Join-Path $StageRoot "01_环境自检(doctor).bat") -Content $doctorBatContent

$addPathBatContent = @'
@echo off
chcp 65001 >nul
setlocal
set "TARGET_DIR=%~dp0"
if "%TARGET_DIR:~-1%"=="\" set "TARGET_DIR=%TARGET_DIR:~0,-1%"
echo ============================================================
echo   将便携版 manga-translator-ui-cli 注册到当前用户 PATH
echo ============================================================
echo 目标目录: %TARGET_DIR%
echo.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$dir = $env:TARGET_DIR; $cur = [Environment]::GetEnvironmentVariable('Path', 'User'); $parts = @(); if ($cur) { $parts = $cur -split ';' | Where-Object { $_ -and $_.Trim() -ne '' } }; if ($parts -contains $dir) { Write-Host 'PATH 中已包含该目录，无需重复添加。' -ForegroundColor Yellow } else { $newPath = (($parts + $dir) -join ';'); [Environment]::SetEnvironmentVariable('Path', $newPath, 'User'); Write-Host '已成功添加到用户 PATH！' -ForegroundColor Green }"
echo.
echo 请重新打开终端或 AI Agent 后，即可在任意位置直接运行:
echo   manga-translator-ui-cli doctor
echo.
pause
'@
Write-Utf8NoBom -Path (Join-Path $StageRoot "02_注册CLI到系统PATH.bat") -Content $addPathBatContent

$uiBatContent = @'
@echo off
chcp 65001 >nul
setlocal
set "PORTABLE_ROOT=%~dp0"
set "PYTHONPATH=%PORTABLE_ROOT%app;%PYTHONPATH%"
set "HF_ENDPOINT=https://hf-mirror.com"
set "PYTHONUTF8=1"
set "PATH=%PORTABLE_ROOT%python;%PORTABLE_ROOT%python\Library\bin;%PORTABLE_ROOT%python\Scripts;%PATH%"
cd /d "%PORTABLE_ROOT%app"
"%PORTABLE_ROOT%python\python.exe" -m desktop_qt_ui.main
pause
'@
Write-Utf8NoBom -Path (Join-Path $StageRoot "03_启动桌面端UI.bat") -Content $uiBatContent

$readmeTxt = @'
============================================================
  manga-translator-ui-cli 绿色便携整合包 使用说明
============================================================

1. 解压位置
   请解压到任意非系统受限目录（建议路径简洁，例如 D:\manga-translator-ui-cli-portable\）。
   如果移动了文件夹位置，重新双击一次 02_注册CLI到系统PATH.bat 即可。

2. 快速开始（两步完成）
   第一步：双击「01_环境自检(doctor).bat」，确认显卡与环境显示 HEALTHY。
           （若使用 NVIDIA 显卡且提示 CUDA 不可用，请更新 NVIDIA 显卡驱动至最新版。）
   第二步：双击「02_注册CLI到系统PATH.bat」，将命令行工具加入系统 PATH。
           完成后新开终端或重启你的 AI Agent，即可直接调用 manga-translator-ui-cli。

3. 接入 AI Agent
   将本目录下 app\skills\manga-translator-ui-cli\SKILL.md 导入或复制到你所使用的
   AI Agent（如 WorkBuddy、Antigravity、Cursor、Claude Code 等）的技能目录即可。
   默认翻译通道为 via agent（完全免费，无需 API Key，也无需部署本地大语言模型）。

4. 首次运行说明
   首次翻译时，文字检测、OCR 和修图模型会自动通过国内镜像 (hf-mirror.com) 下载到
   app\models\ 目录。如你已有原版 manga-translator-ui 的 models 文件夹，可直接
   复制覆盖到 app\models\ 免去重复下载。

5. 可选：桌面端配置同步与 GemLatch
   - 双击「03_启动桌面端UI.bat」可打开原版桌面端调整字体/检测器/修图参数，CLI 会自动同步读取。
   - 如需外挂 GemLatch 调用免费网页端 Gemini，请参考 app\README.md 中的配置步骤。
'@
Write-Utf8NoBom -Path (Join-Path $StageRoot "使用说明.txt") -Content $readmeTxt

# 5. Self-verify staged portable bundle (run from TEMP + scan bundle for secrets)
if (-not $SkipVerify) {
    Write-Step "5/6 Verifying staged portable bundle"
    $batPath = Join-Path $StageRoot "manga-translator-ui-cli.bat"
    $prevLoc = Get-Location
    $prevEap = $ErrorActionPreference
    try {
        Set-Location -LiteralPath $env:TEMP
        $ErrorActionPreference = "Continue"
        $docOut = & cmd.exe /c "`"$batPath`" --json doctor --no-gemlatch --no-api" 2>$null
        $docExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
        Set-Location -LiteralPath $prevLoc
    }
    if ($docExit -ne 0) {
        Write-Host ($docOut -join "`n") -ForegroundColor Red
        throw "Portable bundle doctor check failed with exit code $docExit"
    }
    $jsonLine = ($docOut | Where-Object { $_ -match '^\s*\{.*\}\s*$' } | Select-Object -Last 1)
    if (-not $jsonLine) {
        throw "Could not parse JSON output from bundled doctor."
    }
    $docObj = $jsonLine | ConvertFrom-Json
    Write-Host "Doctor ok     : $($docObj.ok) (ok=$($docObj.summary.ok), warn=$($docObj.summary.warn), error=$($docObj.summary.error))" -ForegroundColor Green
    $repoCheck = $docObj.checks | Where-Object { $_.name -eq "repo_root" } | Select-Object -First 1
    if ($repoCheck) {
        Write-Host "Bundled repo  : $($repoCheck.summary)" -ForegroundColor Green
        if ($repoCheck.summary -notlike "*$BundleName*") {
            throw "Portable bundle repo_root leaked to host directory: $($repoCheck.summary)"
        }
    }
    # Verify no .env or private configs exist inside the staged bundle
    $leakedEnv = @(Get-ChildItem -LiteralPath $StageRoot -Recurse -Force -Filter ".env*" -ErrorAction SilentlyContinue)
    if ($leakedEnv.Count -gt 0) {
        throw "Security check failed: found .env file(s) inside staged bundle: $($leakedEnv.FullName -join ', ')"
    }
    $cfgCheck = $docObj.checks | Where-Object { $_.name -eq "configs" } | Select-Object -First 1
    if ($cfgCheck -and $cfgCheck.details -and $cfgCheck.details.effective_via -ne "agent") {
        throw "Config check failed: expected effective_via='agent', got '$($cfgCheck.details.effective_via)'"
    }
    Write-Host "Sanitization  : PASS (no .env, default via=agent, isolated repo_root)" -ForegroundColor Green
} else {
    Write-Step "5/6 Skipping verification (-SkipVerify)"
}

# 6. Compress archive (optional)
Write-Step "6/6 Creating archive (Format=$Format)"
$stageSizeGB = [math]::Round(((Get-ChildItem -LiteralPath $StageRoot -Recurse -Force -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum / 1GB), 2)
Write-Host "Uncompressed bundle size: $stageSizeGB GB" -ForegroundColor Cyan

if ($Format -eq "dir") {
    Write-Host "Portable directory ready: $StageRoot" -ForegroundColor Green
    exit 0
}

$sevenZip = Get-Command 7z -ErrorAction SilentlyContinue
if ($Format -eq "7z") {
    if (-not $sevenZip) {
        throw "7z.exe not found on PATH. Install 7-Zip or use -Format zip / -Format dir."
    }
    $archivePath = Join-Path $OutputDir "$BundleName.7z"
    Get-ChildItem -LiteralPath $OutputDir -Filter "$BundleName.7z*" -ErrorAction SilentlyContinue | Remove-Item -Force
    $zArgs = @("a", "-t7z", "-mx=$CompressionLevel", "-mmt=on")
    if (-not [string]::IsNullOrWhiteSpace($SplitVolume)) {
        $zArgs += "-v$SplitVolume"
    }
    $zArgs += $archivePath
    $zArgs += $StageRoot
    Write-Host "Running 7z $($zArgs -join ' ')" -ForegroundColor DarkGray
    & $sevenZip.Source @zArgs
    if ($LASTEXITCODE -ne 0) {
        throw "7z compression failed with exit code $LASTEXITCODE"
    }
    $produced = Get-ChildItem -LiteralPath $OutputDir -Filter "$BundleName.7z*"
    foreach ($p in $produced) {
        $mb = [math]::Round($p.Length / 1MB, 1)
        Write-Host "Archive ready: $($p.FullName) ($mb MB)" -ForegroundColor Green
    }
} elseif ($Format -eq "zip") {
    $archivePath = Join-Path $OutputDir "$BundleName.zip"
    if (Test-Path -LiteralPath $archivePath) { Remove-Item -LiteralPath $archivePath -Force }
    if ($sevenZip) {
        & $sevenZip.Source a -tzip "-mx=$CompressionLevel" -mmt=on $archivePath $StageRoot
        if ($LASTEXITCODE -ne 0) {
            throw "7z zip compression failed with exit code $LASTEXITCODE"
        }
    } else {
        Compress-Archive -Path $StageRoot -DestinationPath $archivePath -Force
    }
    $mb = [math]::Round((Get-Item -LiteralPath $archivePath).Length / 1MB, 1)
    Write-Host "Archive ready: $archivePath ($mb MB)" -ForegroundColor Green
}

Write-Host ""
Write-Host "Build completed successfully." -ForegroundColor Green
