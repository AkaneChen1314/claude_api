"""API大神 啟動器

  launcher.py            準備環境後直接啟動主程式（舊的用法，保留相容）
  launcher.py --prepare  只準備環境（第一次會建立虛擬環境並安裝套件）
  launcher.py --wait     等主程式啟動完成（最多 25 秒），沒成功就回傳錯誤
  launcher.py --hidden   桌面圖示用：不開黑色視窗，直接在背景啟動（第一次會改開 .bat 安裝）
"""
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent
BASE = APP.parent
VENV = BASE / ".venv"
REQ = APP / "requirements.txt"
MARK = VENV / ".installed"
PORTS = range(8765, 8785)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def venv_python():
    for p in (VENV / "Scripts" / "python.exe", VENV / "bin" / "python.exe", VENV / "bin" / "python"):
        if p.exists():
            return p
    return None


def venv_ok(py) -> bool:
    if py is None or not MARK.exists():
        return False
    if MARK.read_text(encoding="utf-8") != REQ.read_text(encoding="utf-8"):
        return False
    return subprocess.call([str(py), "-c", "import anthropic, PIL"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=NO_WINDOW) == 0


def prepare() -> Path:
    py = venv_python()
    if venv_ok(py):
        return py
    print("正在準備執行環境（第一次大約需要 1 分鐘，之後就不用了）…")
    if py is not None and subprocess.call([str(py), "-c", "print()"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        shutil.rmtree(VENV, ignore_errors=True)  # 資料夾被搬過，舊的環境壞了
        py = None
    if py is None:
        if sys.version_info < (3, 10):
            print("需要 Python 3.10 以上版本，請到 https://www.python.org/downloads/ 下載安裝。")
            sys.exit(1)
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV)])
        py = venv_python()
        if py is None:
            print("建立虛擬環境失敗。")
            sys.exit(1)
    for attempt in (1, 2):
        try:
            subprocess.check_call([str(py), "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", str(REQ)])
            break
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            print("安裝失敗，3 秒後再試一次…")
            time.sleep(3)
    MARK.write_text(REQ.read_text(encoding="utf-8"), encoding="utf-8")
    print("環境準備完成！")
    return py


def wait_ready(seconds: float = 25) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        for port in PORTS:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=0.4) as r:
                    if r.read().decode().startswith("api-dashen"):
                        return True
            except Exception:
                continue
        time.sleep(0.5)
    return False


def start_hidden() -> int:
    """桌面圖示：環境好了就在背景啟動主程式；還沒準備好就開 .bat 讓使用者看到安裝過程。"""
    py = venv_python()
    if not venv_ok(py):
        bat = next(iter(sorted(BASE.glob("*.bat"))), None)
        if bat is not None:
            subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(BASE), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        return 0
    # 用 python.exe ＋「沒有視窗的主控台」：它和它啟動的子程式都不會跳出黑色視窗
    # （有些 Python 版本的虛擬環境裡，pythonw.exe 反而會開出主控台視窗）
    subprocess.Popen([str(py), str(APP / "server.py"), "--hidden"], cwd=str(BASE),
                     creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def main() -> int:
    if "--wait" in sys.argv:
        return 0 if wait_ready() else 1
    if "--hidden" in sys.argv:
        return start_hidden()
    try:
        py = prepare()
    except subprocess.CalledProcessError:
        print("安裝套件失敗，請確認網路連線後再試一次。")
        return 1
    if "--prepare" in sys.argv:
        return 0
    try:
        return subprocess.call([str(py), str(APP / "server.py")])
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
