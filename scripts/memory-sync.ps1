<#
AgentBrain 记忆库跨机同步（阶段 1′）

顺序固定：
  1. 确保 .gitattributes（* text=auto 与 **/30_Diary/** merge=union）
  2. commit 本地变更
  3. git fetch
  4. git pull --rebase
     - 若有冲突：调 python -m agentbrain resolve-conflicts -> git add -A && git rebase --continue
     - 若 unresolved 非空或 rebase 无法继续：git rebase --abort，放弃本次 push，写 SEVERE 日志并落一条 kind=severe 的 notice
  5. python -m agentbrain reindex
  6. git push

退出码恒为 0（计划任务里不该因为网络抖动报警）。
#>
param(
    [string]$VaultRoot = "",
    [string]$Remote = "origin",
    [string]$Branch = "main",
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Continue"

# ★ 外部程序（python）的 UTF-8 输出必须按 UTF-8 解码：默认控制台代码页会把中文 JSON 解成乱码，
#   ConvertFrom-Json 随即失败，整次同步被判 SEVERE 中止。下面前两句给控制台解码兜底，
#   真正的契约是 resolve-conflicts 的 --out 文件（见下方），不依赖控制台编码。
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
try { $OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch { }
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

# --- 路径解析：仓库里不写死任何机器路径 -----------------------------------
# broker.yaml 位置优先级：AGENTBRAIN_BROKER_CONFIG → <runtime_root>/broker.yaml
function Get-RuntimeRoot() {
    if ($env:AGENTBRAIN_HOME) { return $env:AGENTBRAIN_HOME }
    if ($env:LOCALAPPDATA)    { return (Join-Path $env:LOCALAPPDATA "agentbrain") }
    if ($env:XDG_DATA_HOME)   { return (Join-Path $env:XDG_DATA_HOME "agentbrain") }
    return (Join-Path $HOME ".local/share/agentbrain")
}

function Get-BrokerYamlPath() {
    $cfg = $env:AGENTBRAIN_BROKER_CONFIG
    if ($cfg -and (Test-Path $cfg)) { return $cfg }
    return (Join-Path (Get-RuntimeRoot) "broker.yaml")
}

function Get-BrokerYamlValue([string]$key) {
    $cfg = Get-BrokerYamlPath
    if (-not (Test-Path $cfg)) { return "" }
    foreach ($line in (Get-Content -Path $cfg -Encoding utf8 -ErrorAction SilentlyContinue)) {
        if ($line -match ("^\s*" + [regex]::Escape($key) + ':\s*"?([^"\r\n#]+?)"?\s*(?:#.*)?$')) {
            $val = $matches[1].Trim()
            if ($env:LOCALAPPDATA) { $val = $val -replace '%LOCALAPPDATA%', $env:LOCALAPPDATA }
            if ($val -match '^~') { $val = $val -replace '^~', $HOME }
            return $val
        }
    }
    return ""
}

function Resolve-StateDir() {
    # notices 要写进 broker 实际使用的 state_dir：broker.yaml 可改它，写死默认值会两边读不到。
    $explicit = Get-BrokerYamlValue "state_dir"
    if ($explicit) { return ($explicit -replace '/', '\') }
    return (Join-Path (Get-RuntimeRoot) "state")
}

function Resolve-LogDir() {
    $explicit = Get-BrokerYamlValue "log_dir"
    if ($explicit) { return ($explicit -replace '/', '\') }
    return (Join-Path (Get-RuntimeRoot) "logs")
}

function Resolve-VaultRoot() {
    if ($VaultRoot) { return $VaultRoot }
    $fromCfg = Get-BrokerYamlValue "vault_root"
    if ($fromCfg) { return $fromCfg }
    return ""
}

function Resolve-PythonExe() {
    if ($PythonExe) { return $PythonExe }
    if ($env:AGENTBRAIN_PYTHON) { return $env:AGENTBRAIN_PYTHON }
    $repoVenv = Join-Path (Split-Path -Parent $PSScriptRoot) ".venv\Scripts\python.exe"
    if (Test-Path $repoVenv) { return $repoVenv }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return "python"
}

$stateDir = Resolve-StateDir
$logDir = Resolve-LogDir
$VaultRoot = Resolve-VaultRoot
$PythonExe = Resolve-PythonExe
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$logFile = Join-Path $logDir "memory-sync.log"
$noticesFile = Join-Path $stateDir "notices.jsonl"

function Write-Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $logFile -Value $line -Encoding utf8
}

function Write-SevereNotice([string]$text) {
    try {
        $clean = ($text -replace "\s+", " ").Trim()
        if ($clean.Length -gt 120) {
            $clean = $clean.Substring(0, 119).TrimEnd() + "…"
        }
        $entry = [ordered]@{
            id           = ([guid]::NewGuid().ToString("N").Substring(0, 12))
            ts           = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ss+00:00")
            kind         = "severe"
            text         = $clean
            delivered_at = $null
        }
        $json = $entry | ConvertTo-Json -Compress
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $target = $noticesFile
        [System.IO.Directory]::CreateDirectory([System.IO.Path]::GetDirectoryName($target)) | Out-Null
        [System.IO.File]::AppendAllText($target, $json + "`n", $utf8NoBom)
    } catch {
        Write-Log "WARN 写入 severe notice 失败：$($_.Exception.Message)"
    }
}

function Ensure-GitAttributes([string]$root) {
    $attrPath = Join-Path $root ".gitattributes"
    $required = @(
        "* text=auto",
        "**/30_Diary/** merge=union",
        "**/40_Media/**/*.webp binary",
        "**/40_Media/**/*.jpg binary",
        "**/40_Media/**/*.png binary",
        "**/40_Media/**/*.mp4 binary",
        "**/40_Media/**/*.opus binary",
        "**/40_Media/**/*.mp3 binary"
    )
    $existing = @()
    if (Test-Path $attrPath) {
        $existing = @(Get-Content -Path $attrPath -Encoding utf8 -ErrorAction SilentlyContinue)
    }
    # 旧版本写错过模式：`*/30_Diary/**` 只匹配一层目录，匹配不到 profiles/<id>/30_Diary/，
    # 等于日记的 union 合并从来没生效过。就地迁移成 `**/30_Diary/**`。
    $legacy = @("*/30_Diary/** merge=union")
    $legacyHit = $false
    $filtered = @()
    foreach ($line in $existing) {
        if ($legacy -contains $line.Trim()) {
            $legacyHit = $true
            continue
        }
        $filtered += $line
    }
    $existing = $filtered
    $missing = @()
    foreach ($rule in $required) {
        if ($existing -notcontains $rule) {
            $missing += $rule
        }
    }
    if ($missing.Count -gt 0 -or $legacyHit) {
        $allLines = @()
        if ($existing) { $allLines += $existing }
        $allLines += $missing
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($attrPath, ($allLines -join "`n") + "`n", $utf8NoBom)
        Write-Log "ATTR 已补齐 .gitattributes（+$($missing.Count) 条规则，legacy=$legacyHit）"
    }
}

function Test-RebaseInProgress([string]$root) {
    return (Test-Path (Join-Path $root ".git\rebase-merge")) -or (Test-Path (Join-Path $root ".git\rebase-apply"))
}

# 日志轮转：超过 1MB 就滚一份
try {
    if ((Get-Item $logFile -ErrorAction SilentlyContinue).Length -gt 1MB) {
        Move-Item -Force $logFile "$logFile.1"
    }
} catch { }

if (-not $VaultRoot) {
    Write-Log "SKIP 未配置 vault_root：请用 -VaultRoot 指定，或在 broker.yaml 里写 vault_root"
    exit 0
}

# --- 单实例互斥 + 补跑去抖 ------------------------------------------------
# Task Scheduler 实测会在整 10 分钟后约 60 秒再补跑一次同一任务：20:30:01 与
# 20:31:02 各起一个 wscript，父进程都是 svchost.exe，任务 XML 里却只有一个 PT10M
# 触发器（MultipleInstances=IgnoreNew、RestartCount=0）。
#
# 两道闸必须都有，实测缺一不可：
#   1) 命名 mutex：挡住两个实例真正重叠的情况（进程退出自动释放，不会留死锁）。
#   2) 时间窗去抖：补跑是**串行**的 —— 相隔 60 秒时前一个实例早已退出，锁是空的，
#      单靠 mutex 拦不住（实测 20:40:06 与 20:41:06 仍然跑了两轮）。
$mutexName = "Local\AgentBrainMemorySync"
$syncMutex = $null
try {
    $syncMutex = New-Object System.Threading.Mutex($false, $mutexName)
    if (-not $syncMutex.WaitOne(0)) {
        Write-Log "SKIP 另一个同步实例正在运行，本次跳过（防 Task Scheduler 补跑重复）"
        exit 0
    }
} catch {
    Write-Log "WARN 互斥锁初始化失败，继续执行：$($_.Exception.Message)"
}

$stampPath = Join-Path $stateDir "memory-sync.last"
$minGapSeconds = 300
if (Test-Path $stampPath) {
    try {
        $lastStamp = [datetime]::Parse((Get-Content -Path $stampPath -Raw -ErrorAction Stop).Trim())
        $gapSeconds = ((Get-Date) - $lastStamp).TotalSeconds
        if ($gapSeconds -ge 0 -and $gapSeconds -lt $minGapSeconds) {
            Write-Log ("SKIP 距上次同步仅 {0:N0} 秒（<{1}），判定为调度补跑" -f $gapSeconds, $minGapSeconds)
            exit 0
        }
    } catch {
        # 时间戳损坏就当作没有，正常跑一轮并重写
    }
}
try {
    New-Item -ItemType Directory -Force -Path (Split-Path $stampPath) | Out-Null
    (Get-Date).ToString("o") | Set-Content -Path $stampPath -Encoding utf8
} catch { }

if (-not (Test-Path (Join-Path $VaultRoot ".git"))) {
    Write-Log "SKIP vault 不是 git 仓库：$VaultRoot"
    exit 0
}

Push-Location $VaultRoot
try {
    Ensure-GitAttributes $VaultRoot

    # 1. commit 本地变更
    $localCommitted = $false
    $status = git status --porcelain --untracked-files=all 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Log "ERROR git status 失败：$status"
        exit 0
    }

    if ($status) {
        git add -A 2>&1 | Out-Null
        $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        $changed = (git diff --cached --name-only 2>$null | Measure-Object).Count
        git commit -q -m "memory: $stamp ($changed files)" 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $localCommitted = $true
            Write-Log "COMMIT $changed files"
        } else {
            Write-Log "WARN commit 无变更或失败"
        }
    }

    # 2. git fetch
    $fetchOut = git fetch $Remote $Branch 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Log "WARN fetch 失败（离线或远端不可达，跳过本次 pull/push）：$($fetchOut -join ' ')"
        exit 0
    }

    # 3. git pull --rebase
    $headBeforePull = (git rev-parse HEAD 2>$null | Out-String).Trim()
    $pullOut = git pull --rebase $Remote $Branch 2>&1
    $pullExit = $LASTEXITCODE
    if ($pullExit -ne 0) {
        Write-Log "WARN pull --rebase 遇到冲突或异常，尝试自动裁决"
        $abortSync = $false
        $abortReason = ""
        $noticeAlreadyWritten = $false
        $round = 0
        $maxRounds = 10

        while ((Test-RebaseInProgress $VaultRoot) -and ($round -lt $maxRounds)) {
            $round += 1
            $unmerged = @(git diff --name-only --diff-filter=U 2>$null | Where-Object { $_.Trim() -ne "" })
            if ($unmerged.Count -eq 0) {
                $abortSync = $true
                $abortReason = "rebase 中断但未检测到未合并文件：$($pullOut -join ' ')"
                break
            }

            if (-not (Test-Path $PythonExe)) {
                $abortSync = $true
                $abortReason = "找不到解释器 $PythonExe，无法执行 resolve-conflicts"
                break
            }

            $rcOutFile = Join-Path $env:TEMP ("agentbrain-resolve-{0}.json" -f ([guid]::NewGuid().ToString("N")))
            $rcNotices = $noticesFile
            $rcArgs = @("-m", "agentbrain", "resolve-conflicts", "--vault", $VaultRoot, "--files") + $unmerged +
                @("--out", $rcOutFile, "--notices-path", $rcNotices)
            $rcRaw = & $PythonExe @rcArgs 2>&1
            $rcExit = $LASTEXITCODE
            $rcText = ""
            if (Test-Path $rcOutFile) {
                $rcText = (Get-Content -Path $rcOutFile -Raw -Encoding utf8).Trim()
                Remove-Item -Force $rcOutFile -ErrorAction SilentlyContinue
            }
            if (-not $rcText) {
                # 兜底：旧版没有 --out 时才依赖 stdout（可能受控制台编码影响）
                $rcText = ($rcRaw | Out-String).Trim()
            }
            if ($rcExit -ne 0) {
                $abortSync = $true
                $abortReason = "resolve-conflicts 失败（exit=$rcExit）：$rcText"
                break
            }

            try {
                $rcObj = $rcText | ConvertFrom-Json
            } catch {
                $abortSync = $true
                $abortReason = "resolve-conflicts 输出非合法 JSON：$rcText"
                break
            }

            $unresolvedCount = 0
            if ($rcObj.unresolved) {
                $unresolvedCount = @($rcObj.unresolved).Count
            }
            if ($unresolvedCount -gt 0) {
                $abortSync = $true
                $abortReason = "存在 $unresolvedCount 个无法自动裁决的冲突文件，已归档本地副本并放弃本次推送"
                # resolve-conflicts 已写入对应的 severe notice，避免下面重复落第二条
                $noticeAlreadyWritten = $true
                break
            }

            git add -A 2>&1 | Out-Null
            $contOut = git -c core.editor=true rebase --continue 2>&1
            if ($LASTEXITCODE -eq 0) {
                Write-Log "CONFLICT 第 $round 轮自动裁决完成并继续 rebase"
                break
            }
            $pullOut = $contOut
        }

        if ((Test-RebaseInProgress $VaultRoot) -and (-not $abortSync)) {
            $abortSync = $true
            $abortReason = "rebase 超过 $maxRounds 轮仍未完成，已中止"
        }

        if ($abortSync) {
            git rebase --abort 2>&1 | Out-Null
            Write-Log "SEVERE 同步冲突中止 rebase 并放弃本次 push：$abortReason"
            if (-not $noticeAlreadyWritten) {
                Write-SevereNotice "跨机同步冲突中止：$abortReason"
            }
            exit 0
        }
    }

    # 4. 仅当本地有新提交或远端拉取产生变更时才执行 reindex
    $headAfterPull = (git rev-parse HEAD 2>$null | Out-String).Trim()
    $remoteChanged = ($headBeforePull -ne $headAfterPull)
    if ($localCommitted -or $remoteChanged) {
        if (Test-Path $PythonExe) {
            $reindexOut = & $PythonExe -m agentbrain reindex 2>&1
            if ($LASTEXITCODE -eq 0) {
                Write-Log "REINDEX ok"
            } else {
                Write-Log "WARN reindex 失败：$($reindexOut -join ' ')"
            }
        } else {
            Write-Log "WARN 找不到解释器 $PythonExe，跳过 reindex"
        }
    } else {
        Write-Log "SKIP 本地无提交且远端无拉取变更，跳过 reindex"
    }

    # 5. push
    $ahead = git rev-list --count "$Remote/$Branch..HEAD" 2>$null
    if ($LASTEXITCODE -eq 0 -and [int]$ahead -gt 0) {
        $out = git push $Remote "HEAD:$Branch" 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Log "PUSH $ahead commits"
        } else {
            Write-Log "WARN push 失败（下次重试）：$($out -join ' ')"
        }
    }
} catch {
    Write-Log "ERROR $($_.Exception.Message)"
} finally {
    Pop-Location
}

exit 0
