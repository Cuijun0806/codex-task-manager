import base64
import json
import locale
import os
import subprocess
from xml.etree import ElementTree


MODEL_SWITCH_SCRIPT = r'''
param([string]$payloadBase64)

function Set-Stage([string]$name) {
    [Console]::WriteLine("CODEX_MODEL_STAGE|$name")
    [Console]::Out.Flush()
}

function Normalize-Text([string]$value) {
    if ($null -eq $value) { return '' }
    return ($value -replace '[^\p{L}\p{Nd}]', '').ToLowerInvariant()
}

function Get-AllDescendants($window) {
    return $window.FindAll(
        [System.Windows.Automation.TreeScope]::Descendants,
        [System.Windows.Automation.Condition]::TrueCondition
    )
}

function Test-TitleMatch([string]$documentName, [string]$targetTitle) {
    if ([string]::IsNullOrWhiteSpace($targetTitle)) { return $true }
    $left = (($documentName -replace '\s+', ' ').Trim() -replace '[.…]+$', '')
    $right = (($targetTitle -replace '\s+', ' ').Trim() -replace '[.…]+$', '')
    if (-not $left -or -not $right) { return $false }
    if ($left -ieq $right) { return $true }
    $shorter = [Math]::Min($left.Length, $right.Length)
    return $shorter -ge 12 -and ($left.StartsWith($right) -or $right.StartsWith($left))
}

function Find-TargetWindow([string]$targetTitle) {
    $root = [System.Windows.Automation.AutomationElement]::RootElement
    $fallback = $null
    $seenDocuments = @()
    foreach ($window in $root.FindAll(
            [System.Windows.Automation.TreeScope]::Children,
            [System.Windows.Automation.Condition]::TrueCondition)) {
        try {
            $owner = Get-Process -Id $window.Current.ProcessId -ErrorAction Stop
        } catch {
            continue
        }
        if ($owner.ProcessName -notin @('ChatGPT', 'Codex') -or $window.Current.IsOffscreen) {
            continue
        }
        if (-not $fallback) { $fallback = $window }
        if ([string]::IsNullOrWhiteSpace($targetTitle)) {
            return $window
        }
        foreach ($element in (Get-AllDescendants $window)) {
            try {
                if ($element.Current.ControlType -ne [System.Windows.Automation.ControlType]::Document -or
                    $element.Current.IsOffscreen) {
                    continue
                }
                $seenDocuments += $element.Current.Name
                if (Test-TitleMatch $element.Current.Name $targetTitle) {
                    return $window
                }
            } catch {}
        }
    }
    if ([string]::IsNullOrWhiteSpace($targetTitle)) { return $fallback }
    if ($seenDocuments.Count -gt 0) {
        $script:LastDocuments = ($seenDocuments | Select-Object -Unique) -join '、'
    }
    return $null
}

function Activate-AppWindow($window) {
    try {
        [Microsoft.VisualBasic.Interaction]::AppActivate($window.Current.ProcessId) | Out-Null
    } catch {}
    Start-Sleep -Milliseconds 150
    try {
        [CodexModelUiNative]::SwitchToThisWindow(
            [IntPtr]$window.Current.NativeWindowHandle, $true
        ) | Out-Null
    } catch {}
    Start-Sleep -Milliseconds 250
}

function Test-KnownModelName([string]$name, [string[]]$knownNorms) {
    $normalized = Normalize-Text $name
    foreach ($candidate in $knownNorms) {
        if ($candidate -and $normalized.StartsWith($candidate)) { return $true }
    }
    return $false
}

function Find-ModelTrigger($window, [string[]]$knownNorms) {
    foreach ($element in (Get-AllDescendants $window)) {
        try {
            if ($element.Current.ControlType -eq [System.Windows.Automation.ControlType]::Button -and
                -not $element.Current.IsOffscreen -and
                (Test-KnownModelName $element.Current.Name $knownNorms)) {
                $pattern = $null
                if ($element.TryGetCurrentPattern(
                        [System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pattern)) {
                    return $element
                }
            }
        } catch {}
    }
    return $null
}

function Find-ModelMenuChoice($window) {
    $fallback = $null
    foreach ($element in (Get-AllDescendants $window)) {
        try {
            if ($element.Current.ControlType -ne [System.Windows.Automation.ControlType]::MenuItem -or
                $element.Current.IsOffscreen) {
                continue
            }
            $name = $element.Current.Name
            if ($name -match '^(选择模型|Choose model|Select model|Model)$') { return $element }
            if ($name -match '模型|model' -and $name -notmatch '强度|reason') { $fallback = $element }
        } catch {}
    }
    return $fallback
}

function Get-VisibleModelRadios($window) {
    $radios = @()
    foreach ($element in (Get-AllDescendants $window)) {
        try {
            if ($element.Current.ControlType -eq [System.Windows.Automation.ControlType]::RadioButton -and
                -not $element.Current.IsOffscreen) {
                $radios += $element
            }
        } catch {}
    }
    return $radios
}

function Find-TargetRadio($window, [string]$targetNorm) {
    foreach ($element in (Get-VisibleModelRadios $window)) {
        if ((Normalize-Text $element.Current.Name) -ieq $targetNorm) { return $element }
    }
    return $null
}

try {
    Set-Stage 'initializing'
    Add-Type -AssemblyName UIAutomationClient
    Add-Type -AssemblyName UIAutomationTypes
    Add-Type -AssemblyName Microsoft.VisualBasic
    Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class CodexModelUiNative {
    [DllImport("user32.dll")]
    public static extern bool SwitchToThisWindow(IntPtr hWnd, bool fAltTab);
}
"@

    $payloadJson = [Text.Encoding]::UTF8.GetString(
        [Convert]::FromBase64String($payloadBase64)
    )
    $payload = $payloadJson | ConvertFrom-Json
    $targetTitle = [string]$payload.threadTitle
    $targetName = [string]$payload.modelName
    $targetNorm = Normalize-Text $targetName
    $knownNorms = @($payload.knownNames | ForEach-Object { Normalize-Text ([string]$_) } |
        Where-Object { $_ })
    if (-not $targetNorm) { throw '未指定目标模型名称。' }

    Set-Stage 'activating'
    $target = $null
    $script:LastDocuments = ''
    for ($attempt = 0; $attempt -lt 18 -and -not $target; $attempt += 1) {
        $window = Find-TargetWindow $targetTitle
        if (-not $window) {
            Start-Sleep -Milliseconds 450
            continue
        }
        Activate-AppWindow $window
        $target = Find-TargetRadio $window $targetNorm
        if ($target) { break }

        $trigger = Find-ModelTrigger $window $knownNorms
        if (-not $trigger) {
            Start-Sleep -Milliseconds 300
            continue
        }
        $expand = $trigger.GetCurrentPattern(
            [System.Windows.Automation.ExpandCollapsePattern]::Pattern
        )
        if ($expand.Current.ExpandCollapseState -eq
            [System.Windows.Automation.ExpandCollapseState]::Expanded) {
            try { $expand.Collapse() } catch {}
            Start-Sleep -Milliseconds 250
            $trigger = Find-ModelTrigger $window $knownNorms
            if (-not $trigger) { continue }
            $expand = $trigger.GetCurrentPattern(
                [System.Windows.Automation.ExpandCollapsePattern]::Pattern
            )
        }
        try {
            $expand.Expand()
        } catch {
            Start-Sleep -Milliseconds 400
            continue
        }
        Start-Sleep -Milliseconds 800

        $choice = Find-ModelMenuChoice $window
        if ($choice) {
            try {
                $choice.GetCurrentPattern(
                    [System.Windows.Automation.InvokePattern]::Pattern
                ).Invoke()
            } catch {}
            Start-Sleep -Milliseconds 800
            $target = Find-TargetRadio $window $targetNorm
        }
        if (-not $target) { Start-Sleep -Milliseconds 300 }
    }

    if (-not $target) {
        $radios = @()
        $window = Find-TargetWindow $targetTitle
        if ($window) {
            $radios = @(Get-VisibleModelRadios $window | ForEach-Object { $_.Current.Name })
        }
        if ($radios.Count -gt 0) {
            throw "模型菜单中没有 $targetName。可见选项：$($radios -join '、')"
        }
        if ($script:LastDocuments) {
            throw "未找到目标 Codex 会话「$targetTitle」。当前可见会话：$($script:LastDocuments)"
        }
        throw "未能在 Codex 桌面端找到 $targetName 的模型选项。请确认目标会话已打开且 Windows 桌面未锁定。"
    }

    Set-Stage 'selecting'
    $target.GetCurrentPattern(
        [System.Windows.Automation.InvokePattern]::Pattern
    ).Invoke()
    Start-Sleep -Milliseconds 600

    Set-Stage 'confirming'
    $confirmed = ''
    for ($attempt = 0; $attempt -lt 16 -and -not $confirmed; $attempt += 1) {
        Start-Sleep -Milliseconds 400
        $window = Find-TargetWindow $targetTitle
        if (-not $window) { continue }
        $trigger = Find-ModelTrigger $window $knownNorms
        if ($trigger -and (Normalize-Text $trigger.Current.Name).StartsWith($targetNorm)) {
            $confirmed = $trigger.Current.Name
        }
    }
    if (-not $confirmed) {
        throw "已点击 $targetName，但未能确认 Codex 桌面会话模型已切换。"
    }
    [Console]::WriteLine("CODEX_MODEL_SWITCHED|$confirmed")
    [Console]::Out.Flush()
    exit 0
} catch {
    [Console]::WriteLine('CODEX_MODEL_ERROR|' + ($_.Exception.Message -replace '[\r\n]+', ' '))
    [Console]::Out.Flush()
    exit 1
}
'''


BOOTSTRAP = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
try {
    $source = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::In.ReadLine()))
    $payload = [Console]::In.ReadLine()
    & ([ScriptBlock]::Create($source)) $payload
} catch {
    [Console]::WriteLine('CODEX_MODEL_ERROR|' + ($_.Exception.Message -replace '[\r\n]+', ' '))
    exit 1
}
'''


STAGES = {
    'initializing': '初始化 Windows 桌面组件',
    'activating': '定位并激活目标 Codex 会话',
    'selecting': '选择目标模型',
    'confirming': '确认模型切换',
}


class ModelSwitchError(RuntimeError):
    pass


def decode_output(value):
    if not value:
        return ''
    try:
        return value.decode('utf-8-sig')
    except UnicodeDecodeError:
        return value.decode(locale.getpreferredencoding(False), errors='replace')


def powershell_error(value):
    text = decode_output(value).strip()
    if not text.startswith('#< CLIXML'):
        return text
    _, _, xml = text.partition('\n')
    try:
        document = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return ''
    messages = [part.text for part in document.iter()
                if part.tag.endswith('}S') and part.get('S') == 'Error' and part.text]
    return ' '.join(messages).replace('_x000D__x000A_', ' ').strip()


def switch_desktop_model(thread_title, model_id, model_name, known_names):
    if os.name != 'nt':
        raise ModelSwitchError('自动切换 Codex 桌面模型仅支持 Windows。')
    if not model_name:
        raise ModelSwitchError('未提供要切换的目标模型名称。')
    payload = {
        'threadTitle': thread_title or '',
        'modelId': model_id or '',
        'modelName': model_name,
        'knownNames': [name for name in dict.fromkeys([*(known_names or []), model_name]) if name],
    }
    command = base64.b64encode(BOOTSTRAP.encode('utf-16le')).decode('ascii')
    script_input = b'\n'.join((
        base64.b64encode(MODEL_SWITCH_SCRIPT.encode('utf-8')),
        base64.b64encode(json.dumps(payload, ensure_ascii=False).encode('utf-8')),
    )) + b'\n'
    try:
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-STA', '-EncodedCommand', command],
            input=script_input, capture_output=True, timeout=65,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except subprocess.TimeoutExpired as error:
        raise ModelSwitchError('Codex 桌面端切换模型超时。请确认目标会话已打开且 Windows 桌面未锁定。') from error
    except OSError as error:
        raise ModelSwitchError(f'无法启动 Windows 桌面组件。{error}') from error
    lines = decode_output(result.stdout).splitlines()
    stages = [line.split('|', 1)[1] for line in lines if line.startswith('CODEX_MODEL_STAGE|')]
    errors = [line.split('|', 1)[1] for line in lines if line.startswith('CODEX_MODEL_ERROR|')]
    switched = [line.split('|', 1)[1] for line in lines if line.startswith('CODEX_MODEL_SWITCHED|')]
    if result.returncode != 0 or not switched:
        last = stages[-1] if stages else ''
        detail = errors[-1] if errors else powershell_error(result.stderr) or f'桌面组件退出，代码 {result.returncode}。'
        prefix = f'{STAGES[last]}：' if last in STAGES else 'Codex 桌面端切换模型失败：'
        raise ModelSwitchError(prefix + detail[:600])
    return switched[-1]
