param(
    [string]$AutoCad2020 = "C:\Program Files\Autodesk\AutoCAD 2020",
    [string]$AutoCad2026 = "C:\Program Files\Autodesk\AutoCAD 2026"
)

$ErrorActionPreference = "Stop"
$source = Join-Path $PSScriptRoot "XzrkGemini.cs"
$pluginFolder = -join ([char[]](0x63D2, 0x4EF6))
$output = Join-Path (Split-Path $PSScriptRoot -Parent) $pluginFolder
$legacyOutput = Join-Path $output "net48"
$modernOutput = Join-Path $output "net8"
$roslyn = Join-Path $env:TEMP "tuku-roslyn-4.8.0"
$compiler = Join-Path $roslyn "tasks\netcore\bincore\csc.dll"

if (!(Test-Path -LiteralPath $source)) { throw "Source not found: $source" }
if (!(Test-Path -LiteralPath $compiler)) { throw "Roslyn compiler not found: $compiler" }
New-Item -ItemType Directory -Force $legacyOutput, $modernOutput | Out-Null

function Write-ResponseFile {
    param([string]$Path, [string[]]$Lines)
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [IO.File]::WriteAllLines($Path, $Lines, $encoding)
}

function Add-AutoCadReferences {
    param([System.Collections.Generic.List[string]]$Lines, [string]$Folder)
    foreach ($name in @("accoremgd.dll", "acmgd.dll", "acdbmgd.dll")) {
        $full = Join-Path $Folder $name
        if (!(Test-Path -LiteralPath $full)) { throw "AutoCAD assembly not found: $full" }
        $Lines.Add("/reference:`"$full`"") | Out-Null
    }
}

# AutoCAD 2020 / .NET Framework 4.8
$framework = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
$legacyRefs = New-Object System.Collections.Generic.List[string]
foreach ($name in @("mscorlib.dll", "System.dll", "System.Core.dll", "System.Windows.Forms.dll", "System.Drawing.dll", "System.Xml.dll")) {
    $full = Join-Path $framework $name
    if (!(Test-Path -LiteralPath $full)) { throw "Framework assembly not found: $full" }
    $legacyRefs.Add("/reference:`"$full`"") | Out-Null
}
Add-AutoCadReferences $legacyRefs $AutoCad2020

$legacyDll = Join-Path $legacyOutput "Xzrk.dll"
$legacyRsp = Join-Path $env:TEMP "xzrk-net48.rsp"
$legacyLines = New-Object System.Collections.Generic.List[string]
$legacyLines.Add("/nologo") | Out-Null
$legacyLines.Add("/langversion:latest") | Out-Null
$legacyLines.Add("/target:library") | Out-Null
$legacyLines.Add("/platform:anycpu") | Out-Null
$legacyLines.Add("/optimize+") | Out-Null
$legacyLines.Add("/codepage:65001") | Out-Null
$legacyLines.Add("/nostdlib+") | Out-Null
$legacyLines.Add("/warn:4") | Out-Null
$legacyLines.Add("/out:`"$legacyDll`"") | Out-Null
foreach ($line in $legacyRefs) { $legacyLines.Add($line) | Out-Null }
$legacyLines.Add("`"$source`"") | Out-Null
Write-ResponseFile $legacyRsp $legacyLines.ToArray()
& dotnet $compiler "@$legacyRsp"
if ($LASTEXITCODE -ne 0) { throw "AutoCAD 2020 / net48 build failed (exit $LASTEXITCODE)" }

# AutoCAD 2026 / .NET 8. Reference implementations are deduplicated by simple
# assembly name, with WindowsDesktop taking priority for WPF/WinForms facades.
$runtime = Get-ChildItem "C:\Program Files\dotnet\shared\Microsoft.NETCore.App" -Directory |
    Where-Object { $_.Name -like "8.*" } | Sort-Object Name -Descending | Select-Object -First 1
$desktop = Get-ChildItem "C:\Program Files\dotnet\shared\Microsoft.WindowsDesktop.App" -Directory |
    Where-Object { $_.Name -like "8.*" } | Sort-Object Name -Descending | Select-Object -First 1
$aspnet = Get-ChildItem "C:\Program Files\dotnet\shared\Microsoft.AspNetCore.App" -Directory |
    Where-Object { $_.Name -like "8.*" } | Sort-Object Name -Descending | Select-Object -First 1
if (!$runtime -or !$desktop -or !$aspnet) { throw ".NET 8 runtime packs were not found" }

$modernRefs = New-Object System.Collections.Generic.List[string]
$seen = @{}
foreach ($folder in @($desktop.FullName, $runtime.FullName, $aspnet.FullName)) {
    foreach ($file in Get-ChildItem $folder -Filter "*.dll") {
        try { $assemblyName = [Reflection.AssemblyName]::GetAssemblyName($file.FullName).Name } catch { continue }
        if ($seen.ContainsKey($assemblyName)) { continue }
        $seen[$assemblyName] = $true
        $modernRefs.Add("/reference:`"$($file.FullName)`"") | Out-Null
    }
}
Add-AutoCadReferences $modernRefs $AutoCad2026

# Keep external compile-time assemblies from winning over the runtime facades.
$modernDll = Join-Path $modernOutput "Xzrk.dll"
$modernRsp = Join-Path $env:TEMP "xzrk-net8.rsp"
$modernLines = New-Object System.Collections.Generic.List[string]
$modernLines.Add("/nologo") | Out-Null
$modernLines.Add("/langversion:latest") | Out-Null
$modernLines.Add("/target:library") | Out-Null
$modernLines.Add("/platform:anycpu") | Out-Null
$modernLines.Add("/optimize+") | Out-Null
$modernLines.Add("/codepage:65001") | Out-Null
$modernLines.Add("/nostdlib+") | Out-Null
$modernLines.Add("/define:NET8_0") | Out-Null
$modernLines.Add("/nowarn:1701,1702") | Out-Null
$modernLines.Add("/warn:4") | Out-Null
$modernLines.Add("/out:`"$modernDll`"") | Out-Null
foreach ($line in $modernRefs) { $modernLines.Add($line) | Out-Null }
$modernLines.Add("`"$source`"") | Out-Null
Write-ResponseFile $modernRsp $modernLines.ToArray()
& dotnet $compiler "@$modernRsp"
if ($LASTEXITCODE -ne 0) { throw "AutoCAD 2026 / net8 build failed (exit $LASTEXITCODE)" }

Write-Host "Xzrk outputs:"
Get-ChildItem -LiteralPath $legacyDll, $modernDll | Select-Object FullName, Length, LastWriteTime | Format-Table -AutoSize