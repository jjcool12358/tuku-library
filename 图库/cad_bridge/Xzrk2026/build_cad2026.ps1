param(
    [switch]$IncludeNet48   # 默认只编 AutoCAD 2026 (net8)；定稿后再用 -IncludeNet48 出 2020~2024 版本
)
# 编译 XZRK 图库插件
# 默认：AutoCAD 2026 / .NET 8  ->  插件\net8\Xzrk.dll
# 可选：加 -IncludeNet48      ->  同时产出 插件\net48\Xzrk.dll (AutoCAD 2020~2024)
$ErrorActionPreference='Stop'
$root=$PSScriptRoot
$compilerRoot=Join-Path $env:TEMP 'tuku-roslyn-4.8.0'
$compiler=Join-Path $compilerRoot 'tasks\netcore\bincore\csc.dll'
if(!(Test-Path -LiteralPath $compiler)){
  Write-Host '[setup] 未检测到 Roslyn 4.8.0，正在自动下载 Microsoft.Net.Compilers.Toolset...'
  $zip=Join-Path $env:TEMP 'tuku-roslyn-4.8.0.zip'
  Invoke-WebRequest -Uri 'https://www.nuget.org/api/v2/package/Microsoft.Net.Compilers.Toolset/4.8.0' -OutFile $zip -UseBasicParsing
  if(Test-Path -LiteralPath $compilerRoot){ Remove-Item -LiteralPath $compilerRoot -Recurse -Force }
  Expand-Archive -LiteralPath $zip -DestinationPath $compilerRoot -Force
  Remove-Item -LiteralPath $zip -Force -ErrorAction SilentlyContinue
}
if(!(Test-Path -LiteralPath $compiler)){ throw "compiler not found: $compiler" }
$sources=@('TukuConfig.cs','DetailClusterEngine.cs','DxfTransferService.cs','BatchPreviewForm.cs','TukuCommands.cs')
foreach($name in $sources){
  if(!(Test-Path -LiteralPath (Join-Path $root $name))){ throw "source not found: $name" }
}
$sourceArgs=$sources | ForEach-Object { '"'+(Join-Path $root $_)+'"' }
$pluginRoot=Join-Path (Split-Path (Split-Path $root -Parent) -Parent) (-join ([char[]](0x63D2,0x4EF6)))
$built=New-Object System.Collections.Generic.List[string]

# ---- AutoCAD 2026 / .NET 8 ----
$runtime=Get-ChildItem 'C:\Program Files\dotnet\shared\Microsoft.NETCore.App' -Directory | Where-Object {$_.Name -like '8.*'} | Sort-Object Name -Descending | Select-Object -First 1
$desktop=Get-ChildItem 'C:\Program Files\dotnet\shared\Microsoft.WindowsDesktop.App' -Directory | Where-Object {$_.Name -like '8.*'} | Sort-Object Name -Descending | Select-Object -First 1
if(!$runtime -or !$desktop){ throw '.NET 8 runtime not found' }
$out=Join-Path $root 'bin\Release\net8.0-windows'
New-Item -ItemType Directory -Force -Path $out | Out-Null
$refs=New-Object System.Collections.Generic.List[string]
$seen=@{}
foreach($folder in @($desktop.FullName,$runtime.FullName)){
  foreach($file in Get-ChildItem -LiteralPath $folder -Filter '*.dll'){
    try { $name=[Reflection.AssemblyName]::GetAssemblyName($file.FullName).Name } catch { continue }
    if($seen.ContainsKey($name)){ continue }
    $seen[$name]=$true
    $refs.Add('/reference:"'+$file.FullName+'"') | Out-Null
  }
}
foreach($name in @('accoremgd.dll','acmgd.dll','acdbmgd.dll')){
  $full='C:\Program Files\Autodesk\AutoCAD 2026\'+$name
  if(!(Test-Path -LiteralPath $full)){ throw "AutoCAD assembly not found: $full" }
  $refs.Add('/reference:"'+$full+'"') | Out-Null
}
$outDll=Join-Path $out 'Xzrk.dll'
$arguments=@(
  $compiler,'/nologo','/langversion:latest','/target:library','/platform:anycpu','/optimize+',
  '/codepage:65001','/nostdlib+','/define:NET8_0','/nowarn:1701,1702','/warn:4',
  [string]("/out:" + $outDll)
)+$refs+$sourceArgs
& 'C:\Program Files\dotnet\dotnet.exe' @arguments
if($LASTEXITCODE -ne 0){ throw "AutoCAD 2026 / net8 build failed (exit $LASTEXITCODE)" }
Copy-Item -LiteralPath $outDll -Destination (Join-Path $pluginRoot 'net8\Xzrk.dll') -Force

# ---- 同步到分发目录 dist\TukuLibrary（打包用） ----
$distPluginRoot = Join-Path (Split-Path $pluginRoot -Parent) "dist\TukuLibrary\插件\net8"
if (Test-Path -LiteralPath (Split-Path $distPluginRoot -Parent)) {
  New-Item -ItemType Directory -Force -Path $distPluginRoot | Out-Null
  Copy-Item -LiteralPath $outDll -Destination (Join-Path $distPluginRoot 'Xzrk.dll') -Force
  Write-Host '[sync] 已复制到 dist\TukuLibrary\插件\net8\Xzrk.dll'
} else {
  Write-Host '[sync] 未找到 dist\TukuLibrary，跳过分发目录同步'
}
$built.Add($outDll) | Out-Null

# ---- AutoCAD 2020~2024 / .NET Framework 4.8（可选） ----
if($IncludeNet48){
  $framework='C:\Windows\Microsoft.NET\Framework64\v4.0.30319'
  $out48=Join-Path $root 'bin\Release\net48'
  New-Item -ItemType Directory -Force -Path $out48 | Out-Null
  $refs48=New-Object System.Collections.Generic.List[string]
  foreach($name in @('mscorlib.dll','System.dll','System.Core.dll','System.Windows.Forms.dll','System.Drawing.dll','System.Xml.dll')){
    $full=Join-Path $framework $name
    if(!(Test-Path -LiteralPath $full)){ throw "Framework assembly not found: $full" }
    $refs48.Add('/reference:"'+$full+'"') | Out-Null
  }
  foreach($name in @('accoremgd.dll','acmgd.dll','acdbmgd.dll')){
    $full='C:\Program Files\Autodesk\AutoCAD 2020\'+$name
    if(!(Test-Path -LiteralPath $full)){ throw "AutoCAD assembly not found: $full" }
    $refs48.Add('/reference:"'+$full+'"') | Out-Null
  }
  $outDll48=Join-Path $out48 'Xzrk.dll'
  $arguments48=@(
    $compiler,'/nologo','/langversion:latest','/target:library','/platform:anycpu','/optimize+',
    '/codepage:65001','/nostdlib+','/nowarn:1701,1702','/warn:4',
    [string]("/out:" + $outDll48)
  )+$refs48+$sourceArgs
  & 'C:\Program Files\dotnet\dotnet.exe' @arguments48
  if($LASTEXITCODE -ne 0){ throw "AutoCAD 2020 / net48 build failed (exit $LASTEXITCODE)" }
  Copy-Item -LiteralPath $outDll48 -Destination (Join-Path $pluginRoot 'net48\Xzrk.dll') -Force
  $built.Add($outDll48) | Out-Null
}

Get-Item -LiteralPath $built |
  Select-Object FullName, Length, LastWriteTime | Format-Table -AutoSize

# ---- 同步说明文档（每次编译都要做） ----
$docRoot = Split-Path $pluginRoot -Parent
$usage = Join-Path $docRoot '使用说明.txt'
$distUsage = Join-Path $docRoot 'dist\TukuLibrary\使用说明.txt'
$distDir = Split-Path $distUsage -Parent
if ((Test-Path -LiteralPath $usage) -and (Test-Path -LiteralPath $distDir)) {
  Copy-Item -LiteralPath $usage -Destination $distUsage -Force
  Write-Host '[docs] 使用说明.txt 已同步到 dist'
}
Write-Host ''
Write-Host '[docs] 本次编译请确认以下说明已随改动更新：'
Write-Host '        1) 图库\README.md - 「入库插件」「编译插件」「插件变更记录」'
Write-Host '        2) 图库\使用说明.txt - 「CAD 端配置」「框选入库」'
Write-Host '        3) dist 里的使用说明由脚本自动复制，无需手改'