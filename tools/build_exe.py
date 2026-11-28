# tools/build_exe.py — 打包单文件 exe（输出 dist/QuickFilesSharing.exe）
# 用法: .venv/Scripts/python.exe tools/build_exe.py
# 产物不入库（dist/、build/ 已 gitignore）；数据目录在 exe 旁边，不需要随包携带。

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

cmd = [
    sys.executable, "-m", "PyInstaller",
    "--noconfirm", "--clean",
    "--onefile",
    "--console",
    "--name", "QuickFilesSharing",
    "--icon", os.path.join(ROOT, "static", "img", "app.ico"),
    "--distpath", os.path.join(ROOT, "dist"),
    "--workpath", os.path.join(ROOT, "build"),
    "--specpath", os.path.join(ROOT, "build"),
    "--add-data", f"{os.path.join(ROOT, 'templates')}{os.pathsep}templates",
    "--add-data", f"{os.path.join(ROOT, 'static')}{os.pathsep}static",
    "--exclude-module", "gunicorn",
    "--exclude-module", "gevent",
    os.path.join(ROOT, "http_messages_share.py"),
]

print(" ".join(cmd))
subprocess.run(cmd, cwd=ROOT, check=True)
print("OK ->", os.path.join(ROOT, "dist", "QuickFilesSharing.exe"))