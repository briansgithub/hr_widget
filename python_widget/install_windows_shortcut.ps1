<#
.SYNOPSIS
Creates/updates BPMsworth HR Widget shortcuts (Start Menu + any existing pinned taskbar shortcut)
with the BPMsworth icon and matching System.AppUserModel.ID for Windows 10/11 taskbar grouping.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_windows_shortcut.ps1 -WhatIf
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_windows_shortcut.ps1
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$PythonwPath,
    [string]$AppUserModelId = "bellsworth.hr_widget.1.0",
    [string]$ShortcutName = "BPMsworth HR Widget"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$widgetScript = Join-Path $scriptDir "hr_widget.py"
if (-not (Test-Path -LiteralPath $widgetScript)) {
    throw "Could not find hr_widget.py at $widgetScript"
}

$iconCandidates = @(
    (Join-Path $scriptDir "assets\mobile_BPMsworth_semibot.ico"),
    (Join-Path (Split-Path -Parent (Split-Path -Parent $scriptDir)) "@icons\ico_desktop\mobile_BPMsworth_semibot.ico")
)
$iconPath = $iconCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $iconPath) {
    throw "Could not find mobile_BPMsworth_semibot.ico in expected paths."
}

function Resolve-Pythonw {
    param([string]$ExplicitPath)

    if ($ExplicitPath) {
        if (-not (Test-Path -LiteralPath $ExplicitPath)) {
            throw "Specified PythonwPath does not exist: $ExplicitPath"
        }
        return (Resolve-Path -LiteralPath $ExplicitPath).Path
    }

    # Prefer the default Python registered with py.exe, using sibling pythonw.exe.
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $lines = & $pyLauncher.Source -0p 2>$null
        $defaultLine = $lines | Where-Object { $_ -match "\*" } | Select-Object -First 1
        if (-not $defaultLine) {
            $defaultLine = $lines | Select-Object -First 1
        }
        if ($defaultLine -and ($defaultLine -match "([A-Za-z]:\\.+?python\.exe)\s*$")) {
            $candidate = Join-Path (Split-Path -Parent $Matches[1]) "pythonw.exe"
            if (Test-Path -LiteralPath $candidate) {
                return $candidate
            }
        }
    }

    foreach ($cmd in (Get-Command pythonw.exe -All -ErrorAction SilentlyContinue)) {
        $src = $cmd.Source
        if ($src -and ($src -notmatch "WindowsApps\\pythonw\.exe$") -and (Test-Path -LiteralPath $src)) {
            return $src
        }
    }

    throw "Could not locate pythonw.exe. Pass -PythonwPath explicitly."
}

if (-not ("HrWidgetShortcutPropertyStore" -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

public static class HrWidgetShortcutPropertyStore {
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    public struct PROPERTYKEY {
        public Guid fmtid;
        public uint pid;
    }

    [StructLayout(LayoutKind.Explicit)]
    public struct PROPVARIANT {
        [FieldOffset(0)] public ushort vt;
        [FieldOffset(2)] public ushort wReserved1;
        [FieldOffset(4)] public ushort wReserved2;
        [FieldOffset(6)] public ushort wReserved3;
        [FieldOffset(8)] public IntPtr ptr;
        [FieldOffset(16)] public ulong pad;
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IPropertyStore {
        int GetCount(out uint cProps);
        int GetAt(uint iProp, out PROPERTYKEY pkey);
        int GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);
        int SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);
        int Commit();
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    private static extern int SHGetPropertyStoreFromParsingName(
        string pszPath,
        IntPtr pbc,
        uint flags,
        ref Guid riid,
        out IPropertyStore ppv
    );

    [DllImport("ole32.dll")]
    private static extern int PropVariantClear(ref PROPVARIANT pvar);

    private static readonly Guid IID_IPropertyStore = new Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99");
    private static readonly Guid FMTID_AppUserModel = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
    private const uint PID_AUMID = 5;
    private const uint GPS_DEFAULT = 0;
    private const uint GPS_READWRITE = 2;
    private const ushort VT_LPWSTR = 31;

    public static string GetAumid(string path) {
        Guid iid = IID_IPropertyStore;
        IPropertyStore store;
        int hr = SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, GPS_DEFAULT, ref iid, out store);
        if (hr != 0 || store == null) {
            return "";
        }
        try {
            PROPERTYKEY key = new PROPERTYKEY { fmtid = FMTID_AppUserModel, pid = PID_AUMID };
            PROPVARIANT pv;
            hr = store.GetValue(ref key, out pv);
            try {
                if (hr == 0 && pv.vt == VT_LPWSTR && pv.ptr != IntPtr.Zero) {
                    return Marshal.PtrToStringUni(pv.ptr) ?? "";
                }
                return "";
            } finally {
                PropVariantClear(ref pv);
            }
        } finally {
            Marshal.ReleaseComObject(store);
        }
    }

    public static void SetAumid(string path, string aumid) {
        Guid iid = IID_IPropertyStore;
        IPropertyStore store;
        int hr = SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, GPS_READWRITE, ref iid, out store);
        if (hr != 0 || store == null) {
            Marshal.ThrowExceptionForHR(hr);
        }
        try {
            PROPERTYKEY key = new PROPERTYKEY { fmtid = FMTID_AppUserModel, pid = PID_AUMID };
            PROPVARIANT pv = new PROPVARIANT {
                vt = VT_LPWSTR,
                ptr = Marshal.StringToCoTaskMemUni(aumid)
            };
            try {
                hr = store.SetValue(ref key, ref pv);
                if (hr != 0) Marshal.ThrowExceptionForHR(hr);
                hr = store.Commit();
                if (hr != 0) Marshal.ThrowExceptionForHR(hr);
            } finally {
                PropVariantClear(ref pv);
            }
        } finally {
            Marshal.ReleaseComObject(store);
        }
    }
}
"@
}

$resolvedPythonw = Resolve-Pythonw -ExplicitPath $PythonwPath
$shortcutArgs = "`"$widgetScript`""
$iconLocation = "$iconPath,0"
$wsh = New-Object -ComObject WScript.Shell

function Update-WidgetShortcut {
    param(
        [Parameter(Mandatory = $true)][string]$LinkPath,
        [Parameter(Mandatory = $true)][string]$Kind
    )

    $prevAumid = if (Test-Path -LiteralPath $LinkPath) {
        [HrWidgetShortcutPropertyStore]::GetAumid($LinkPath)
    } else {
        ""
    }

    if ($PSCmdlet.ShouldProcess($LinkPath, "Configure $Kind shortcut (AUMID=$AppUserModelId, Icon=$iconLocation)")) {
        $parentDir = Split-Path -Parent $LinkPath
        if (-not (Test-Path -LiteralPath $parentDir)) {
            New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
        }

        $sc = $wsh.CreateShortcut($LinkPath)
        $sc.TargetPath = $resolvedPythonw
        $sc.Arguments = $shortcutArgs
        $sc.WorkingDirectory = $scriptDir
        $sc.IconLocation = $iconLocation
        $sc.Description = $ShortcutName
        $sc.Save()

        [HrWidgetShortcutPropertyStore]::SetAumid($LinkPath, $AppUserModelId)
        $verified = [HrWidgetShortcutPropertyStore]::GetAumid($LinkPath)
        if ($verified -ne $AppUserModelId) {
            throw "Failed to verify AppUserModel.ID on $LinkPath (got '$verified')"
        }

        [PSCustomObject]@{
            Kind          = $Kind
            Path          = $LinkPath
            PreviousAumid = if ($prevAumid) { $prevAumid } else { "(none)" }
            Aumid         = $verified
            Icon          = $iconLocation
            Target        = $resolvedPythonw
        }
    }
}

$results = @()

# 1. Start Menu shortcut
$startMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$startMenuLink = Join-Path $startMenuDir "$ShortcutName.lnk"
$res = Update-WidgetShortcut -LinkPath $startMenuLink -Kind "StartMenu"
if ($res) { $results += $res }

# 2. Existing pinned taskbar shortcuts pointing to hr_widget.py
$taskbarDir = Join-Path $env:APPDATA "Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar"
$updatedExistingPin = $false
if (Test-Path -LiteralPath $taskbarDir) {
    foreach ($lnk in (Get-ChildItem -LiteralPath $taskbarDir -Filter *.lnk -ErrorAction SilentlyContinue)) {
        $existing = $wsh.CreateShortcut($lnk.FullName)
        $isHrWidget = ($lnk.Name -match "hr_widget|BPMsworth") -or ($existing.Arguments -match "hr_widget\.py")
        if ($isHrWidget) {
            $res = Update-WidgetShortcut -LinkPath $lnk.FullName -Kind "TaskBarPin"
            if ($res) {
                $results += $res
                if ($res.PreviousAumid -ne $AppUserModelId) {
                    $updatedExistingPin = $true
                }
            }
        }
    }
}

if ($results.Count -gt 0) {
    $results | Format-List
}

if ($updatedExistingPin) {
    Write-Output "NOTE: Windows 11 Explorer caches pinned taskbar button metadata. If the running app still opens a separate taskbar icon, unpin the old shortcut and right-click the running BPMsworth taskbar icon -> 'Pin to taskbar' (or restart explorer.exe)."
}
