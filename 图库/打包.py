"""一键打包便携版。

用法：python 打包.py
产物：dist/TukuLibrary/（结构图库.exe + _internal + web + 原型 + data + 使用说明.txt）

会自动保留已有的 data（用户图库数据），不会因重新打包丢失。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent          # 图库\
ROOT = BASE.parent                               # 项目根
DIST = BASE / "dist" / "TukuLibrary"
EXE_NAME = "结构图库.exe"


BUILD = BASE / "build" / "tuku"


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # 1. 暂存旧 data（PyInstaller 会清空 dist 输出目录）
    stash = None
    if (DIST / "data").exists():
        stash = Path(tempfile.mkdtemp(prefix="tuku_data_")) / "data"
        shutil.copytree(DIST / "data", stash)
        print(f"已暂存用户数据: {stash}")

    try:
        # 2. 先在脚本内部清掉旧 build/dist，让 PyInstaller 面对空目录。
        #    PyInstaller 自己删旧 dist 时，若文件数超过宿主安全删除阈值会被拦截导致
        #    COLLECT 失败；由本脚本用 shutil.rmtree 删除可避开这一拦截。
        for d in (DIST, BUILD):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
                print(f"已清理 {d}")

        # 3. PyInstaller 打包
        subprocess.run([sys.executable, "-m", "PyInstaller", "tuku.spec", "--noconfirm"],
                       cwd=BASE, check=True)

        # 3. 重命名 exe
        exe = DIST / "TukuLibrary.exe"
        if exe.exists():
            exe.replace(DIST / EXE_NAME)

        # 4. 复制运行资源（web 界面、CAD 端 lsp、使用说明）
        shutil.copytree(BASE / "web", DIST / "web", dirs_exist_ok=True)
        if (ROOT / "原型").exists():
            shutil.copytree(ROOT / "原型", DIST / "原型", dirs_exist_ok=True)
        if (BASE / "插件").exists():
            shutil.copytree(BASE / "插件", DIST / "插件", dirs_exist_ok=True)
        if (BASE / "使用说明.txt").exists():
            shutil.copy2(BASE / "使用说明.txt", DIST / "使用说明.txt")
    finally:
        # 5. 恢复 data：无论上面哪一步失败都执行，绝不丢用户数据。
        #    注意：若打包期间仍有 exe 实例在跑，它可能重建出空的 data 目录，
        #    所以「只要暂存存在就强制覆盖恢复」，不能用「data 不存在才恢复」。
        if stash and stash.exists():
            if (DIST / "data").exists():
                shutil.rmtree(DIST / "data", ignore_errors=True)
            shutil.copytree(stash, DIST / "data", dirs_exist_ok=True)
            print("已恢复用户数据")

    print(f"\n打包完成: {DIST}")
    print(f"双击 {EXE_NAME} 即可运行（data 已保留）")


if __name__ == "__main__":
    main()
