# SPDX-License-Identifier: Apache-2.0
#
# Turn the Windows GPU debugger interface on or off for compute-sanitizer.
#
# Under WSL 2, compute-sanitizer stops with "Failed to initialize WDDM
# debugger interface" unless a Windows registry value is set. NVIDIA's Compute
# Sanitizer documentation ("Windows Specific Behavior") says:
#   "The registry key HKEY_LOCAL_MACHINE\SOFTWARE\NVIDIA Corporation\GPUDebugger\EnableInterface
#    must be set to (DWORD) 1. This is required to enable the debugging
#    interface for the Compute Sanitizer tools."
#
# -Enable sets it and records in the same key what it changed, so -Disable
# undoes exactly that and nothing else. With no switch it only shows the state.
#
# From an elevated PowerShell at the repo root:
#   powershell -ExecutionPolicy Bypass -File dev\wsl-toolchain\sanitizer-debug-interface.ps1           # show
#   powershell -ExecutionPolicy Bypass -File dev\wsl-toolchain\sanitizer-debug-interface.ps1 -Enable
#   powershell -ExecutionPolicy Bypass -File dev\wsl-toolchain\sanitizer-debug-interface.ps1 -Disable
#
# -KeyPath exists for testing against a throwaway key (for example under
# HKCU:); administrator rights are required only for keys under HKLM.

param(
    [switch]$Enable,
    [switch]$Disable,
    [string]$KeyPath = 'HKLM:\SOFTWARE\NVIDIA Corporation\GPUDebugger'
)

$ErrorActionPreference = 'Stop'

$ValueName   = 'EnableInterface'
$OwnedName   = 'NsightSkillDevOwned'      # 1: EnableInterface was set by this script
$PrevName    = 'NsightSkillDevPrevious'   # the value EnableInterface had before, if any
$CreatedName = 'NsightSkillDevCreatedKey' # 1: this script created the key

function Say([string]$Text) { Write-Output $Text }
function Fail([string]$Text, [int]$Code) { [Console]::Error.WriteLine("ERROR: $Text"); exit $Code }

function Get-Key { Get-Item -LiteralPath $KeyPath -ErrorAction SilentlyContinue }
function Get-Value([string]$Name) {
    $k = Get-Key
    if ($null -eq $k) { return $null }
    return $k.GetValue($Name, $null)
}

if ($Enable -and $Disable) { Fail 'Use -Enable or -Disable, not both.' 2 }

if ($Enable -or $Disable) {
    $isHklm = $KeyPath -match '^(HKLM:|(Microsoft\.PowerShell\.Core\\)?Registry::HKEY_LOCAL_MACHINE)'
    if ($isHklm) {
        $id = [Security.Principal.WindowsIdentity]::GetCurrent()
        $admin = (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator)
        if (-not $admin) {
            Fail 'Changing HKLM needs an administrator: run this from an elevated PowerShell.' 1
        }
    }
}

$key     = Get-Key
$current = Get-Value $ValueName
$owned   = (Get-Value $OwnedName) -eq 1

if (-not $Enable -and -not $Disable) {
    Say "Key:             $KeyPath"
    if ($null -eq $key) {
        Say 'Key present:     no'
        Say "$($ValueName): not set (compute-sanitizer under WSL will fail)"
    } else {
        Say 'Key present:     yes'
        if ($null -eq $current) { Say "$($ValueName): not set" } else { Say "$($ValueName): $current" }
        Say "Set by script:   $(if ($owned) { 'yes' } else { 'no' })"
        if ($owned) {
            $prev = Get-Value $PrevName
            Say "Value before:    $(if ($null -eq $prev) { 'none' } else { $prev })"
            Say "Key created by script: $(if ((Get-Value $CreatedName) -eq 1) { 'yes' } else { 'no' })"
        }
    }
    exit 0
}

if ($Enable) {
    if ($current -eq 1) {
        if ($owned) { Say "$ValueName is already 1 (set earlier by this script). Nothing changed." }
        else { Say "$ValueName is already 1 and was not set by this script. Nothing changed." }
        exit 0
    }
    if ($null -eq $key) {
        $parent = Split-Path -Path $KeyPath -Parent
        if (-not (Test-Path -LiteralPath $parent)) {
            Fail "Parent key $parent does not exist. Is the NVIDIA driver installed?" 1
        }
        New-Item -Path $parent -Name (Split-Path -Path $KeyPath -Leaf) | Out-Null
        New-ItemProperty -LiteralPath $KeyPath -Name $CreatedName -PropertyType DWord -Value 1 | Out-Null
        Say "Created key $KeyPath"
    }
    if ($null -ne $current) {
        New-ItemProperty -LiteralPath $KeyPath -Name $PrevName -PropertyType DWord -Value ([int]$current) -Force | Out-Null
    }
    New-ItemProperty -LiteralPath $KeyPath -Name $OwnedName -PropertyType DWord -Value 1 -Force | Out-Null
    New-ItemProperty -LiteralPath $KeyPath -Name $ValueName -PropertyType DWord -Value 1 -Force | Out-Null
    Say "Set $ValueName = 1 (was $(if ($null -eq $current) { 'not set' } else { $current }))."
    Say 'Re-run the compute-sanitizer check in WSL; -Disable undoes this.'
    exit 0
}

# -Disable
if (-not $owned) {
    if ($current -eq 1) {
        Fail "$ValueName is 1 but was not set by this script; leaving it alone." 1
    }
    Say 'Nothing to undo: this script has not enabled the debugger interface.'
    exit 0
}
$prev = Get-Value $PrevName
if ($null -eq $prev) {
    Remove-ItemProperty -LiteralPath $KeyPath -Name $ValueName -ErrorAction SilentlyContinue
    Say "Removed $ValueName."
} else {
    New-ItemProperty -LiteralPath $KeyPath -Name $ValueName -PropertyType DWord -Value ([int]$prev) -Force | Out-Null
    Remove-ItemProperty -LiteralPath $KeyPath -Name $PrevName
    Say "Restored $ValueName = $prev."
}
Remove-ItemProperty -LiteralPath $KeyPath -Name $OwnedName
if ((Get-Value $CreatedName) -eq 1) {
    Remove-ItemProperty -LiteralPath $KeyPath -Name $CreatedName
    $k = Get-Key
    if ($k.ValueCount -eq 0 -and $k.SubKeyCount -eq 0) {
        Remove-Item -LiteralPath $KeyPath
        Say "Removed key $KeyPath (this script created it and it is now empty)."
    } else {
        Say "Kept key $($KeyPath): it now holds other values or subkeys."
    }
}
exit 0
