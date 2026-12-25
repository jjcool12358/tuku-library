# 结构图库（Tuku Library）

面向结构专业的 CAD 图块素材库：在 AutoCAD 里框选大样入库，自动转换、生成缩略图、归类命名，之后可直接插回图纸。

- **图库管理器**：Python + Flask 本地服务（`图库/app.py`），界面在浏览器或独立窗口（WebView2）打开
- **入库/插入插件**：AutoCAD 原生 C# 插件（`图库/cad_bridge/`），命令 `XZRK`（框选入库）、`XZDC`（回插队列）
- **数据**：全部存放在程序目录的 `data/` 下，拷走整个目录即可迁移

## 下载使用（普通用户，免装 Python）

无需安装 Python，也不用配置服务器，全部功能在本地离线运行：

1. 前往 [Releases 最新版本](https://github.com/jjcool12358/tuku-library/releases/latest) 下载 `TukuLibrary-Windows.zip`
2. 解压到任意文件夹（不要放在需要管理员权限的目录）
3. 双击 `结构图库.exe` 即可打开独立桌面窗口使用

## 目录

```
图库/
├── app.py                  本地服务（Flask，127.0.0.1:8766）
├── desktop.py              独立窗口入口（pywebview + WebView2）
├── 打包.py                 一键打包便携版（PyInstaller）
├── tuku.spec               PyInstaller 配置
├── core/                   配置、SQLite、DWG 转换、缩略图、入库流水线、目录监听
├── web/index.html          单文件前端界面
├── cad_bridge/
│   ├── Xzrk2026/           XZRK 插件源码（net8，AutoCAD 2025–2026）
│   │   └── build_cad2026.ps1   一键编译并部署到 插件/net8
│   ├── TukuBridge.cs       插入插件源码
│   └── *.ps1               旧版编译脚本
├── 插件/                   预编译的 DLL（随包分发）
├── tests/                  单元测试
└── data/                   运行时数据（不入库）
原型/xzrk.lsp                早期 AutoLISP 原型
图库管理软件开发计划.md        开发计划
xzrk功能开发要求.md            功能需求
```

## 本地运行

```
cd 图库
pip install ezdxf pymupdf flask pillow pywebview pywin32
python app.py          # 浏览器版，http://127.0.0.1:8766
python desktop.py      # 独立窗口版
```

DWG 转换复用本机 AutoCAD 自带的 `accoreconsole.exe`，不需要另外安装转换工具；未安装 AutoCAD 时可直接入库 DXF / 图片。

## 编译 CAD 插件

```
powershell -NoProfile -ExecutionPolicy Bypass -File 图库\cad_bridge\Xzrk2026\build_cad2026.ps1
```

默认只编 AutoCAD 2026（net8）并自动部署到 `图库/插件/net8/`；加 `-IncludeNet48` 才会同时编 2020–2024 版本。

## 打包便携版

```
cd 图库
python 打包.py
```

产物在 `图库/dist/TukuLibrary/`，已存在的 `data/` 会被暂存并恢复。

## 说明

- 功能细节、数据契约、已知限制见 `图库/README.md`
- 给使用者的操作说明见 `图库/使用说明.txt`