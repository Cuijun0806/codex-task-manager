import json
import subprocess
import sys
from pathlib import Path


def choose_folder():
    try:
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', '-m', __name__],
            cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True,
            encoding='utf-8', timeout=300, check=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError('目录选择超时，请重试。') from error
    if result.returncode:
        raise RuntimeError(f'无法打开系统目录选择器。{result.stderr.strip()[-400:]}')
    return json.loads(result.stdout)


def main():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes('-topmost', True)
        directory = filedialog.askdirectory(parent=root, title='选择 Codex 项目目录', mustexist=True)
        print(json.dumps(directory or None))
    finally:
        root.destroy()


if __name__ == '__main__':
    main()
