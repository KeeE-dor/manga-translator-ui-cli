<#
.SYNOPSIS
    One-click installer for manga-translator-ui-cli on Windows (PowerShell 5.1+).

.DESCRIPTION
    Sets up a Python 3.12 Conda environment (or .venv fallback), installs PyTorch
    (CUDA or CPU) and project dependencies, installs manga-translator-ui-cli in
    editable mode, initializes config/cli_config.json, and runs `doctor`.

.PARAMETER EnvName
    Conda environment name (default: manga-env).

.PARAMETER CudaVersion
    PyTorch wheel variant: cu124, cu121, or cpu (default: cu124).

.PARAMETER UseMirror
    Use China mirrors for PyPI (Tsinghua) and HuggingFace (hf-mirror.com). Default: $true.

.PARAMETER SkipTorch
    Skip installing PyTorch (useful if already installed).

.PARAMETER CliOnly
    Install lightweight CLI-only dependencies without GPU/ML backend packages.

.EXAMPLE
    .\install.ps1
.EXAMPLE
    .\install.ps1 -CudaVersion cpu -UseMirror:$false
.EXAMPLE
    .\install.ps1 -CliOnly
#>

[CmdletBinding()]
param(
    [string]$EnvName = "manga-env",
    [ValidateSet("cu124", "cu121", "cpu")]
    [string]$CudaVersion = "cu124",
    [bool]$UseMirror = $true,
    [switch]$SkipTorch,
    [switch]$CliOnly
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "=== $Message ===" -ForegroundColor Cyan
}

function Invoke-Checked {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    Write-Host "> $FilePath $($Arguments -join ' ')" -ForegroundColor DarkGray
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}: $FilePath $($Arguments -join ' ')"
    }
}

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

Write-Host "manga-translator-ui-cli Windows Installer" -ForegroundColor Green
Write-Host "Repository: $RepoRoot"
Write-Host "Options   : EnvName=$EnvName, CudaVersion=$CudaVersion, UseMirror=$UseMirror, CliOnly=$CliOnly"

if ($UseMirror) {
    $env:HF_ENDPOINT = "https://hf-mirror.com"
    $PipIndexArgs = @("-i", "https://pypi.tuna.tsinghua.edu.cn/simple")
    Write-Host "Mirrors   : PyPI=Tsinghua, HF_ENDPOINT=https://hf-mirror.com" -ForegroundColor Yellow
} else {
    $PipIndexArgs = @()
}

# 1. Detect Conda or fallback to Python venv
Write-Step "1/5 Preparing Python 3.12 environment"
$CondaCmd = Get-Command conda -ErrorAction SilentlyContinue
$PythonExe = $null

if ($CondaCmd) {
    Write-Host "Found Conda: $($CondaCmd.Source)"
    $envList = (& conda env list 2>$null) -join "`n"
    if ($envList -notmatch "(?m)^\s*$([regex]::Escape($EnvName))\s+") {
        Invoke-Checked "conda" @("create", "-n", $EnvName, "python=3.12", "-y")
    } else {
        Write-Host "Reusing existing Conda environment '$EnvName'."
    }
    $envInfoJson = (& conda info --json | ConvertFrom-Json)
    foreach ($dir in $envInfoJson.envs) {
        if ((Split-Path -Leaf $dir) -ieq $EnvName) {
            $candidate = Join-Path $dir "python.exe"
            if (Test-Path -LiteralPath $candidate) {
                $PythonExe = $candidate
                break
            }
        }
    }
    if (-not $PythonExe) {
        throw "Could not locate python.exe inside Conda environment '$EnvName'."
    }
} else {
    Write-Host "Conda not found; falling back to local Python .venv ..." -ForegroundColor Yellow
    $SysPy = Get-Command python -ErrorAction SilentlyContinue
    if (-not $SysPy) {
        throw "Neither conda nor python was found on PATH. Please install Miniconda or Python 3.12 first."
    }
    $VenvDir = Join-Path $RepoRoot ".venv"
    if (-not (Test-Path -LiteralPath $VenvDir)) {
        Invoke-Checked $SysPy.Source @("-m", "venv", $VenvDir)
    }
    $PythonExe = Join-Path $VenvDir "Scripts\python.exe"
}

Write-Host "Using Python: $PythonExe" -ForegroundColor Green
Invoke-Checked $PythonExe (@("-m", "pip", "install", "--upgrade", "pip") + $PipIndexArgs)

# 2. Install PyTorch (unless -CliOnly or -SkipTorch)
if (-not $CliOnly -and -not $SkipTorch) {
    Write-Step "2/5 Installing PyTorch ($CudaVersion)"
    $TorchUrl = switch ($CudaVersion) {
        "cu124" { "https://download.pytorch.org/whl/cu124" }
        "cu121" { "https://download.pytorch.org/whl/cu121" }
        "cpu"   { "https://download.pytorch.org/whl/cpu" }
    }
    Invoke-Checked $PythonExe @("-m", "pip", "install", "torch", "torchvision", "--index-url", $TorchUrl)
} else {
    Write-Step "2/5 Skipping PyTorch installation"
}

# 3. Install project & CLI dependencies
Write-Step "3/5 Installing project dependencies and manga-translator-ui-cli"
if (-not $CliOnly) {
    $ReqFile = Join-Path $RepoRoot "requirements.txt"
    if (Test-Path -LiteralPath $ReqFile) {
        Invoke-Checked $PythonExe (@("-m", "pip", "install", "-r", $ReqFile) + $PipIndexArgs)
    }
} else {
    Invoke-Checked $PythonExe (@("-m", "pip", "install", "pyyaml", "pillow", "numpy", "opencv-python-headless") + $PipIndexArgs)
}

$HarnessDir = Join-Path $RepoRoot "agent-harness"
Invoke-Checked $PythonExe (@("-m", "pip", "install", "-e", $HarnessDir) + $PipIndexArgs)

# 4. Initialize config/cli_config.json without overwriting existing config
Write-Step "4/5 Initializing CLI configuration"
$CliCfg = Join-Path $RepoRoot "config\cli_config.json"
$CliExample = Join-Path $RepoRoot "config\cli_config.example.json"
if (-not (Test-Path -LiteralPath $CliCfg) -and (Test-Path -LiteralPath $CliExample)) {
    Copy-Item -LiteralPath $CliExample -Destination $CliCfg
    Write-Host "Created $CliCfg from cli_config.example.json." -ForegroundColor Green
} else {
    Write-Host "Keeping existing CLI config at $CliCfg."
}

# 5. Run doctor check
Write-Step "5/5 Running environment self-check (doctor)"
& $PythonExe -m cli_anything.manga_translator doctor
$DoctorExit = $LASTEXITCODE

Write-Host ""
Write-Host "Installation finished!" -ForegroundColor Green
if ($CondaCmd) {
    Write-Host "Activate environment with: conda activate $EnvName"
} else {
    Write-Host "Activate environment with: .\.venv\Scripts\Activate.ps1"
}
Write-Host "Run CLI with: manga-translator-ui-cli --help"
exit $DoctorExit
