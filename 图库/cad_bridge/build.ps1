param(
    [string]$AutoCad2020 = "C:\Program Files\Autodesk\AutoCAD 2020",
    [string]$AutoCad2026 = "C:\Program Files\Autodesk\AutoCAD 2026"
)

$ErrorActionPreference = "Stop"
$source = Join-Path $PSScriptRoot "TukuBridge.cs"
$pluginFolder = -join ([char[]](0x63D2, 0x4EF6))
$output = Join-Path (Split-Path $PSScriptRoot -Parent) $pluginFolder
$legacyOutput = Join-Path $output "net48"
$modernOutput = Join-Path $output "net8"
New-Item -ItemType Directory -Force $legacyOutput, $modernOutput | Out-Null

if (Test-Path $AutoCad2020) {
    $compiler = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    $framework = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319"
    $arguments = @(
        "-nologo", "-target:library", "-platform:anycpu", "-optimize+",
        "-out:`"$legacyOutput\TukuBridge.dll`"",
        "-reference:`"$framework\System.dll`"",
        "-reference:`"$framework\System.Core.dll`"",
        "-reference:`"$framework\System.Runtime.Serialization.dll`"",
        "-reference:`"$AutoCad2020\accoremgd.dll`"",
        "-reference:`"$AutoCad2020\acmgd.dll`"",
        "-reference:`"$AutoCad2020\acdbmgd.dll`"",
        "`"$source`""
    )
    & $compiler $arguments
    if ($LASTEXITCODE -ne 0) { throw "Legacy bridge build failed" }
}

if (Test-Path $AutoCad2026) {
    $roslyn = Join-Path $env:TEMP "tuku-roslyn-4.8.0"
    $compiler = Join-Path $roslyn "tasks\netcore\bincore\csc.dll"
    if (!(Test-Path $compiler)) {
        $archive = Join-Path $env:TEMP "tuku-roslyn-4.8.0.zip"
        Invoke-WebRequest "https://www.nuget.org/api/v2/package/Microsoft.Net.Compilers.Toolset/4.8.0" -OutFile $archive
        Expand-Archive $archive $roslyn -Force
    }
    $runtime = Get-ChildItem "C:\Program Files\dotnet\shared\Microsoft.NETCore.App" -Directory |
        Where-Object { $_.Name -like "8.*" } | Sort-Object Name -Descending | Select-Object -First 1
    if (!$runtime) { throw ".NET 8 runtime was not found" }
    $arguments = @(
        "`"$compiler`"", "-nologo", "-target:library", "-platform:anycpu", "-optimize+",
        "-nostdlib+", "-nowarn:1701,1702", "-out:`"$modernOutput\TukuBridge.dll`""
    )
    Get-ChildItem $runtime.FullName -Filter "*.dll" | ForEach-Object {
        try {
            [System.Reflection.AssemblyName]::GetAssemblyName($_.FullName) | Out-Null
            $arguments += "-reference:`"$($_.FullName)`""
        } catch {
        }
    }
    $arguments += @(
        "-reference:`"$AutoCad2026\accoremgd.dll`"",
        "-reference:`"$AutoCad2026\acmgd.dll`"",
        "-reference:`"$AutoCad2026\acdbmgd.dll`"",
        "`"$source`""
    )
    & dotnet $arguments
    if ($LASTEXITCODE -ne 0) { throw "Modern bridge build failed" }
    @'
{
  "runtimeOptions": {
    "tfm": "net8.0",
    "framework": {
      "name": "Microsoft.NETCore.App",
      "version": "8.0.0"
    }
  }
}
'@ | Set-Content -Encoding UTF8 (Join-Path $modernOutput "TukuBridge.runtimeconfig.json")
}

Write-Host "Bridge output: $output"
