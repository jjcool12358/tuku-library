# -*- mode: python ; coding: utf-8 -*-
"""结构图库打包配置。

用法：python -m PyInstaller tuku.spec
产物：dist/TukuLibrary/TukuLibrary.exe（onedir 模式，web/ data/ 放 exe 旁边）。
"""
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = []
datas += collect_data_files('ezdxf')      # 字体、颜色表、线型等
datas += collect_data_files('pymupdf')
datas += collect_data_files('webview')    # pywebview 的 js/lib（含 WebView2 相关 DLL）

hiddenimports = []
hiddenimports += collect_submodules('win32com')   # cad.py 里函数内延迟 import
hiddenimports += collect_submodules('webview')    # 窗口版：各平台后端按需加载
hiddenimports += [
    'win32gui', 'win32api', 'win32con', 'win32process', 'win32ui',
    'pythoncom', 'pywintypes',
    # pywebview Windows 后端：EdgeChromium 经 pythonnet 调 .NET
    'clr_loader', 'pythonnet', 'proxy_tools', 'bottle',
]

a = Analysis(
    ['desktop.py'],                       # 入口改为窗口版（--browser 可回退浏览器）
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # matplotlib 未被 ezdxf 顶层加载，我们只用 pymupdf 后端，排除以减体积
    excludes=['matplotlib', 'ezdxf.addons.drawing.matplotlib'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TukuLibrary',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                # windowed：双击无黑窗，日志走 data/server.log
    disable_windowed_traceback=False,
    icon=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='TukuLibrary',
)
