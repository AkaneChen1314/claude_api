"""API大神 - 本機 Claude 聊天＋Claude Code 助理（伺服器端）

在 127.0.0.1 上開一個只有本機能連的小網站，瀏覽器畫面負責介面，
這支程式負責呼叫 Claude API，並在「Claude Code」模式中替 Claude 讀寫使用者指定的資料夾、執行指令。
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anthropic

# ---------------------------------------------------------------------------
# 路徑與常數
# ---------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
BASE_DIR = APP_DIR.parent
STATIC_DIR = APP_DIR / "static"
VENV_DIR = (BASE_DIR / ".venv").resolve()
DATA_DIR = Path(os.environ.get("API_DASHEN_DATA") or (BASE_DIR / ".data")).resolve()
CHATS_DIR = DATA_DIR / "chats"
UPLOADS_DIR = DATA_DIR / "uploads"
CONFIG_FILE = DATA_DIR / "config.json"
DEFAULT_WORKSPACE = Path(os.environ.get("API_DASHEN_WORKSPACE") or (BASE_DIR / "工作區")).resolve()
TRASH_NAME = ".回收桶"
ATTACH_DIR_NAME = "附件"
DEFAULT_PORT = int(os.environ.get("API_DASHEN_PORT", "8765"))
APP_ID = "api-dashen"
# 同一台電腦可能有好幾份 API大神（例如 C 槽和 E 槽），用資料夾位置區分
INSTANCE = APP_ID + "|" + __import__("hashlib").sha1(str(BASE_DIR).lower().encode()).hexdigest()[:12]
TOKEN = secrets.token_urlsafe(24)
# 從桌面圖示啟動時沒有黑色視窗；聊天視窗關掉一段時間後自動結束
HIDDEN = "--hidden" in sys.argv or sys.stdout is None
IDLE_EXIT_SECONDS = int(os.environ.get("API_DASHEN_IDLE", str(10 * 60)))
LAST_SEEN = time.time()
STATIC_FILES = {"/icon.png": "image/png", "/favicon.ico": "image/x-icon",
                **{f"/icon-{s}.png": "image/png" for s in (16, 32, 48, 64, 128, 192, 256, 512)}}

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# 對話開頭（系統提示、工具）若有不一致，丟掉舊的思考區塊而不是整個請求失敗
BINDING_BETA = "thinking-binding-controls-2026-08-01"
ERROR_LOG = DATA_DIR / "錯誤紀錄.log"
MAX_TOKENS = 64000
MAX_TOOL_ROUNDS = 150
MAX_TOOL_OUTPUT = 30_000
MAX_READ_CHARS = 120_000
WEB_SEARCH_PRICE = 0.01  # 每次搜尋約 US$0.01

# 價格：美元 / 每百萬 tokens（估算用）
MODELS = {
    "claude-opus-5-5": {"label": "Opus 5.5", "desc": "推薦｜聰明又穩定，寫程式首選", "in": 4.0, "out": 20.0, "cache_read": 0.20, "fallbacks": True, "pick": True, "web": "new"},
    "claude-sonnet-5-5": {"label": "Sonnet 5.5", "desc": "較便宜｜日常聊天、一般任務", "in": 2.0, "out": 10.0, "cache_read": 0.10, "fallbacks": True, "pick": True, "web": "new"},
    "claude-haiku-5-5": {"label": "Haiku 5.5", "desc": "最快最省｜簡單問題", "in": 0.10, "out": 0.50, "cache_read": 0.01, "fallbacks": False, "pick": True, "web": "basic"},
    "claude-fable-5-2": {"label": "Fable 5.2", "desc": "最強｜困難任務，價格最高", "in": 8.0, "out": 40.0, "cache_read": 0.20, "fallbacks": True, "pick": True, "web": "new"},
    # 下面這些只會在「安全機制自動改派其他模型」時出現，用來估算費用
    "claude-opus-5": {"label": "Opus 5", "desc": "", "in": 5.0, "out": 25.0, "cache_read": 0.50, "fallbacks": False, "pick": False, "web": "new"},
    "claude-opus-4-8": {"label": "Opus 4.8", "desc": "", "in": 5.0, "out": 25.0, "cache_read": 0.50, "fallbacks": False, "pick": False, "web": "new"},
    "claude-sonnet-5": {"label": "Sonnet 5", "desc": "", "in": 2.0, "out": 10.0, "cache_read": 0.20, "fallbacks": False, "pick": False, "web": "new"},
}
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
MODES = ("chat", "code")
PERMISSIONS = {
    "read": {"label": "唯讀", "desc": "只能查看檔案，不能修改，也不能執行指令"},
    "ask": {"label": "每次都問我", "desc": "建立、修改、刪除檔案或執行指令前都先問我"},
    "edits": {"label": "自動改檔", "desc": "直接建立和修改檔案；刪除和執行指令前先問我"},
    "auto": {"label": "全部自動", "desc": "所有動作都直接做，不再詢問（請小心使用）"},
}
READ_TOOLS = ("list_files", "read_file")
NEEDS_APPROVAL = {
    "read": set(),
    "ask": {"write_file", "edit_file", "delete_file", "run_command"},
    "edits": {"delete_file", "run_command"},
    "auto": set(),
}
DEFAULT_CONFIG = {
    "api_key": "", "model": DEFAULT_MODEL, "effort": "high", "web_search": True,
    "default_permission": "edits", "recent_folders": [],
}


class ToolError(Exception):
    """工具執行失敗，訊息會回傳給 Claude。"""


class UserFacingError(Exception):
    """要直接顯示給使用者看的錯誤。"""


class Cancelled(Exception):
    """使用者按了停止。"""


def log_error(where: str) -> None:
    """把非預期的錯誤記到 .data/錯誤紀錄.log，方便之後查原因。"""
    detail = traceback.format_exc()
    print(f"⚠ {where} 發生錯誤（詳細內容已記錄到 {ERROR_LOG.name}）")
    try:
        ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} {where} =====\n{detail}")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 設定檔
# ---------------------------------------------------------------------------
_cfg_lock = threading.Lock()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    raw: dict = {}
    with _cfg_lock:
        try:
            raw = json.loads(CONFIG_FILE.read_text("utf-8"))
        except FileNotFoundError:
            pass
        except Exception:
            print("⚠ 設定檔讀取失敗，使用預設值")
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if k in DEFAULT_CONFIG})
        # 舊版設定轉換
        if raw.get("auto_approve") and "default_permission" not in raw:
            cfg["default_permission"] = "auto"
        if raw.get("workspace") and not raw.get("recent_folders"):
            cfg["recent_folders"] = [raw["workspace"]]
    if cfg.get("model") not in MODELS or not MODELS[cfg["model"]]["pick"]:
        cfg["model"] = DEFAULT_MODEL
    if cfg.get("effort") not in EFFORTS:
        cfg["effort"] = "high"
    if cfg.get("default_permission") not in PERMISSIONS:
        cfg["default_permission"] = "edits"
    if not isinstance(cfg.get("recent_folders"), list):
        cfg["recent_folders"] = []
    cfg["web_search"] = bool(cfg.get("web_search"))
    return cfg


def save_config(cfg: dict) -> None:
    with _cfg_lock:
        _write_json(CONFIG_FILE, {k: cfg.get(k, v) for k, v in DEFAULT_CONFIG.items()})


def remember_folder(folder: str) -> None:
    cfg = load_config()
    rest = [f for f in cfg["recent_folders"] if isinstance(f, str) and f.lower() != folder.lower()]
    cfg["recent_folders"] = [folder] + rest[:7]
    save_config(cfg)


def env_has_credentials() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def make_client(cfg: dict) -> anthropic.Anthropic:
    key = (cfg.get("api_key") or "").strip()
    try:
        return anthropic.Anthropic(api_key=key, max_retries=3) if key else anthropic.Anthropic(max_retries=3)
    except Exception as e:  # 沒有任何金鑰時 SDK 會在這裡出錯
        raise UserFacingError("還沒有設定 API 金鑰，請點左下角「設定」輸入你的 Claude API 金鑰。") from e


def key_hint(key: str) -> str:
    key = key or ""
    return f"{key[:10]}…{key[-4:]}" if len(key) > 16 else ("已設定" if key else "")


# ---------------------------------------------------------------------------
# 資料夾權限
# ---------------------------------------------------------------------------
def _blocked_roots() -> list[Path]:
    roots = []
    for key in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        v = os.environ.get(key)
        if v:
            roots.append(Path(v).resolve())
    return roots


def check_folder(raw: str | None) -> Path:
    """檢查使用者要交給 Claude 的資料夾是否安全可用，回傳完整路徑。"""
    raw = (raw or "").strip().strip('"')
    if not raw:
        raise UserFacingError("請先選擇要讓 Claude 工作的資料夾。")
    p = Path(os.path.expandvars(raw)).expanduser()
    if not p.is_absolute():
        raise UserFacingError("請提供完整的資料夾路徑，例如 C:\\Users\\你的名字\\Desktop\\我的專案")
    p = p.resolve()
    if p == DEFAULT_WORKSPACE:
        p.mkdir(parents=True, exist_ok=True)
    if not p.is_dir():
        raise UserFacingError(f"找不到資料夾「{p}」，可能已經被移動或刪除了。")
    if p.parent == p:
        raise UserFacingError("不能把整個磁碟交給 Claude，請選擇裡面的某個資料夾。")
    if p == Path.home().resolve():
        raise UserFacingError("不能把整個使用者資料夾交給 Claude，請選擇更明確的資料夾（例如桌面上的某個專案資料夾）。")
    for b in _blocked_roots():
        if p == b or p.is_relative_to(b):
            raise UserFacingError("這是 Windows 系統資料夾，為了安全不能交給 Claude。")
    for own in (DATA_DIR, VENV_DIR, APP_DIR):
        if p == own or p.is_relative_to(own):
            raise UserFacingError("這是 API大神 程式自己的資料夾，不能交給 Claude。")
    return p


def resolve_path(ws: Path, rel: str | None) -> Path:
    rel = (rel or ".").strip() or "."
    p = (ws / rel).resolve()
    if p != ws and not p.is_relative_to(ws):
        raise ToolError(f"路徑「{rel}」在允許的資料夾之外，無法存取。請使用相對於資料夾的路徑。")
    if p == DATA_DIR or p.is_relative_to(DATA_DIR) or p.is_relative_to(VENV_DIR):
        raise ToolError("這是 API大神 自己的設定資料，不能存取。")
    return p


# ---------------------------------------------------------------------------
# 對話紀錄
# ---------------------------------------------------------------------------
_chat_lock = threading.Lock()
HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


def chat_file(cid: str) -> Path:
    if not HEX32_RE.match(cid or ""):
        raise UserFacingError("對話編號不正確")
    return CHATS_DIR / f"{cid}.json"


def normalize_chat(c: dict) -> dict:
    if "mode" not in c:  # 舊版對話：有用過檔案工具的歸到 Claude Code，其他歸到聊天
        used_tools = any(
            isinstance(m.get("content"), list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in m["content"])
            for m in c.get("messages", []) if m.get("role") == "assistant"
        )
        c["mode"] = "code" if used_tools else "chat"
    if c["mode"] not in MODES:
        c["mode"] = "chat"
    if c["mode"] == "code" and not c.get("folder"):
        c["folder"] = str(DEFAULT_WORKSPACE)
    if c.get("permission") not in PERMISSIONS:
        c["permission"] = "edits"
    c.setdefault("title", "")
    c.setdefault("cost", 0.0)
    c.setdefault("messages", [])
    return c


def new_chat(mode: str, folder: str | None, permission: str) -> dict:
    now = time.time()
    return {"id": uuid.uuid4().hex, "title": "", "mode": mode, "folder": folder, "permission": permission,
            "created": now, "updated": now, "cost": 0.0, "messages": []}


def load_chat(cid: str) -> dict:
    with _chat_lock:
        return normalize_chat(json.loads(chat_file(cid).read_text("utf-8")))


def save_chat(chat: dict) -> None:
    chat["updated"] = time.time()
    with _chat_lock:
        _write_json(chat_file(chat["id"]), chat)


def list_chats() -> list[dict]:
    out = []
    if CHATS_DIR.exists():
        for f in CHATS_DIR.glob("*.json"):
            try:
                c = normalize_chat(json.loads(f.read_text("utf-8")))
                out.append({"id": c["id"], "title": c.get("title") or "（未命名）", "updated": c.get("updated", 0),
                            "cost": c.get("cost", 0), "mode": c["mode"], "folder": c.get("folder")})
            except Exception:
                continue
    out.sort(key=lambda c: c["updated"], reverse=True)
    return out


def make_title(text: str) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "新對話")
    return line[:30] + ("…" if len(line) > 30 else "")


def chat_folder(chat: dict) -> Path:
    return check_folder(chat.get("folder"))


# ---------------------------------------------------------------------------
# 系統提示
# ---------------------------------------------------------------------------
WEB_NOTE = (
    "\n- 你可以用 web_search 上網搜尋、用 web_fetch 讀取網頁。遇到需要最新資料（新聞、價格、天氣、版本資訊）或你不確定的事情時，"
    "主動上網查，並在回答最後列出參考來源的連結。"
)
WEB_OFF_NOTE = "\n- 使用者目前關閉了網路搜尋：不要使用 web_search 或 web_fetch，用你已知的知識回答，必要時說明資訊可能不是最新的。"
NOTE_PREFIX = "【設定變更】"
NOTE_WEB_ON = NOTE_PREFIX + "使用者把網路搜尋打開了。需要最新資訊時可以使用 web_search 和 web_fetch，並附上來源連結。"
NOTE_WEB_OFF = NOTE_PREFIX + "使用者把網路搜尋關掉了。之後不要使用 web_search 或 web_fetch，用你已知的知識回答，必要時說明資訊可能不是最新的。"


def permission_note(perm: str) -> str:
    return f"{NOTE_PREFIX}使用者把權限改成「{PERMISSIONS[perm]['label']}」。{PERMISSION_NOTES[perm]}"


def folder_note(folder: str) -> str:
    return f"{NOTE_PREFIX}使用者把資料夾換成「{folder}」。之後所有工具的路徑都相對於這個新資料夾，原本的資料夾已經不能存取。"


def add_note(chat: dict, text: str) -> None:
    """對話進行中改了設定：不改對話開頭，而是在下一次送出時附上一則系統備註。"""
    if chat.get("messages"):
        notes = chat.setdefault("pending_notes", [])
        # 同一種設定改了好幾次，只留最後一次
        kind = text.split("。")[0][: len(NOTE_PREFIX) + 8]
        chat["pending_notes"] = [n for n in notes if n.split("。")[0][: len(NOTE_PREFIX) + 8] != kind] + [text]


def flush_notes(chat: dict) -> list[str]:
    """把待送的系統備註接在最後一則使用者訊息後面。"""
    notes = chat.get("pending_notes") or []
    messages = chat["messages"]
    if notes and messages and messages[-1]["role"] == "user":
        messages.append({"role": "system", "content": "\n\n".join(notes)})
        chat["pending_notes"] = []
        return notes
    return []


def is_real_user(m: dict) -> bool:
    """使用者自己打的訊息（不是工具結果）。"""
    if m.get("role") != "user":
        return False
    c = m.get("content")
    if isinstance(c, str):
        return True
    return isinstance(c, list) and not any(b.get("type") == "tool_result" for b in c)


def last_real_user_index(messages: list) -> int | None:
    for i in range(len(messages) - 1, -1, -1):
        if is_real_user(messages[i]):
            return i
    return None


def restore_notes(chat: dict, removed: list) -> None:
    """被拿掉的那段對話裡如果有系統備註（例如權限改了），放回待送清單，免得 Claude 不知道。"""
    old = []
    for m in removed:
        if m.get("role") == "system" and isinstance(m.get("content"), str):
            old += [n for n in m["content"].split("\n\n") if n.startswith(NOTE_PREFIX)]
    pending = list(chat.get("pending_notes") or [])
    chat["pending_notes"] = []
    for n in old + pending:
        add_note(chat, n) if chat.get("messages") else chat["pending_notes"].append(n)


def build_system(chat: dict, ws: Path | None, web_on: bool) -> str:
    if chat["mode"] == "code" and ws is not None:
        return code_system_prompt(ws, chat["permission"], web_on)
    return chat_system_prompt(web_on)


def chat_system_prompt(web: bool) -> str:
    return (
        "你是「API大神」，一個友善又聰明的 AI 助理（由 Anthropic 的 Claude 模型驅動），透過聊天介面和使用者對話。\n\n"
        "- 使用者用什麼語言，你就用什麼語言回覆；預設使用繁體中文。\n"
        "- 回覆清楚、精簡，適度使用 Markdown 排版。\n"
        "- 使用者可能會附上照片、PDF 或文字檔，請仔細看過再回答。\n"
        "- 這是「聊天」模式，你不能存取使用者電腦裡的檔案。如果使用者想讓你直接在電腦上建立或修改檔案、寫程式專案，"
        "請建議他切換到左上角的「Claude Code」分頁並選擇資料夾。"
        "\n- 對話中可能會出現以「【設定變更】」開頭的系統備註，代表使用者剛剛改了設定，請以最新的備註為準。"
        + (WEB_NOTE if web else WEB_OFF_NOTE)
    )


PERMISSION_NOTES = {
    "read": "目前權限是「唯讀」：你只能查看和讀取檔案，不能建立、修改、刪除檔案，也不能執行指令。如果使用者要你修改，請告訴他把下方的權限切換成其他模式。",
    "ask": "目前權限是「每次都問我」：建立、修改、刪除檔案或執行指令前，系統都會先請使用者按允許。",
    "edits": "目前權限是「自動改檔」：建立和修改檔案會直接進行；刪除檔案和執行指令前，系統會先請使用者按允許。",
    "auto": "目前權限是「全部自動」：所有動作都會直接執行，不會再詢問使用者，請格外謹慎，不要做使用者沒要求的破壞性動作。",
}


def code_system_prompt(ws: Path, permission: str, web: bool) -> str:
    return f"""你是「API大神」的 Claude Code 模式，一個執行在使用者 Windows 電腦上的程式與檔案助理（由 Anthropic 的 Claude 模型驅動）。使用者把一個資料夾交給你，你可以用工具在裡面查看、建立、修改檔案，並執行指令來測試程式。

# 使用者交給你的資料夾
{ws}
- 工具裡的路徑一律相對於這個資料夾（例如 `src/main.py`、`notes/todo.md`）。你無法存取這個資料夾以外的檔案。
- delete_file 會把檔案移到 `{TRASH_NAME}` 資料夾，使用者之後可以自己復原。
- {PERMISSION_NOTES[permission]}

# 執行環境
- 作業系統是 Windows。run_command 透過 PowerShell 執行，工作目錄就是這個資料夾。
- 需要使用者允許的動作如果被拒絕，就改用別的方法，或告訴使用者可以怎麼自己操作。
- 指令沒有互動輸入（stdin 是空的）：會呼叫 input() 之類等待輸入的程式，測試時請改用參數或測試資料。
- 不要用 run_command 啟動不會自己結束的程式（網頁伺服器、視窗程式、遊戲），否則會一直等到逾時。需要開啟時，可以用 `Start-Process` 讓它在背景開啟，或告訴使用者怎麼自己執行。

# 做事方式
- 使用者用什麼語言，你就用什麼語言回覆；預設使用繁體中文。
- 動手前先用 list_files／read_file 了解資料夾裡現有的內容，不要憑空假設。
- 使用者要你寫程式、文件或資料時，直接用 write_file 把檔案寫進資料夾，不要只把程式碼貼在對話裡。完成後用幾句話說明做了哪些改動、要怎麼使用。
- 修改既有檔案前先 read_file；小修改用 edit_file，大幅改寫才用 write_file 整個覆寫。
- 寫完程式後，如果能安全地測試，就用 run_command 測試，有錯就修正。
- 不要刪除或覆寫使用者沒有要你動的檔案。回覆清楚、精簡，適度使用 Markdown 排版。
- 對話中可能會出現以「【設定變更】」開頭的系統備註（例如權限或資料夾改了），請以最新的備註為準。""" + (WEB_NOTE if web else WEB_OFF_NOTE)


# ---------------------------------------------------------------------------
# 工具定義
# ---------------------------------------------------------------------------
def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        # 大型輸入（例如整個檔案內容）邊產生邊傳送，畫面可以即時顯示進度
        "eager_input_streaming": True,
        "input_schema": {"type": "object", "properties": properties, "required": required},
    }


TOOLS = [
    _tool(
        "list_files",
        "列出資料夾（或其中某個子資料夾）裡的檔案與資料夾，含檔案大小。想了解目前有哪些檔案時使用。",
        {
            "path": {"type": "string", "description": "要列出的資料夾，相對於使用者交給你的資料夾；省略或 \".\" 代表最上層。"},
            "depth": {"type": "integer", "description": "往下列出幾層子資料夾，預設 3，最多 10。"},
        },
        [],
    ),
    _tool(
        "read_file",
        "讀取資料夾裡的文字檔內容。檔案很大時可以用 offset／limit 分段讀取（以行為單位）。",
        {
            "path": {"type": "string", "description": "檔案路徑，相對於資料夾。"},
            "offset": {"type": "integer", "description": "從第幾行開始讀（從 1 開始），預設 1。"},
            "limit": {"type": "integer", "description": "最多讀幾行，預設讀到檔尾。"},
        },
        ["path"],
    ),
    _tool(
        "write_file",
        "建立新檔案，或用新內容整個覆寫既有檔案（UTF-8）。需要的子資料夾會自動建立。用來寫程式、文件、資料檔等。",
        {
            "path": {"type": "string", "description": "檔案路徑，相對於資料夾，例如 \"src/hello.py\"。"},
            "content": {"type": "string", "description": "完整的檔案內容。"},
        },
        ["path", "content"],
    ),
    _tool(
        "edit_file",
        "修改既有文字檔：把 old_text 這段文字換成 new_text。old_text 必須與檔案內容完全一致（含空白與換行），且在檔案中只出現一次；要全部取代請設 replace_all。修改前請先 read_file。",
        {
            "path": {"type": "string", "description": "檔案路徑，相對於資料夾。"},
            "old_text": {"type": "string", "description": "要被取代的原文，必須完全一致。"},
            "new_text": {"type": "string", "description": "取代後的新文字（可以是空字串代表刪除）。"},
            "replace_all": {"type": "boolean", "description": "true 代表取代所有出現的地方，預設 false。"},
        },
        ["path", "old_text", "new_text"],
    ),
    _tool(
        "delete_file",
        f"刪除資料夾裡的檔案或子資料夾（會移到 {TRASH_NAME}，可以復原）。只有在使用者要求時才使用。",
        {"path": {"type": "string", "description": "要刪除的檔案或資料夾路徑，相對於資料夾。"}},
        ["path"],
    ),
    _tool(
        "run_command",
        "在資料夾中用 PowerShell 執行一個指令，回傳輸出與結束代碼。可用來執行或測試程式（例如 python hello.py）、安裝套件、查看系統資訊。不要用它啟動不會自己結束的程式。",
        {
            "command": {"type": "string", "description": "要執行的 PowerShell 指令。"},
            "timeout": {"type": "integer", "description": "最多等幾秒，預設 120，最多 600。"},
        },
        ["command"],
    ),
]
TOOL_SPECS = {t["name"]: t for t in TOOLS}
FILE_CHANGING_TOOLS = {"write_file", "edit_file", "delete_file", "run_command"}
SERVER_TOOL_BLOCKS = {"server_tool_use", "web_search_tool_result", "web_fetch_tool_result"}


def web_tools(model: str) -> list[dict]:
    if MODELS.get(model, {}).get("web") == "basic":
        return [{"type": "web_search_20250305", "name": "web_search", "max_uses": 8},
                {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 8}]
    return [{"type": "web_search_20260209", "name": "web_search", "max_uses": 8},
            {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 8}]


def build_tools(chat: dict, model: str) -> list[dict]:
    """同一個對話的工具清單永遠固定（權限和搜尋開關改用系統備註＋程式端把關），
    這樣 Claude 之前的思考才不會失效，也比較能命中快取。"""
    tools: list[dict] = list(TOOLS) if chat["mode"] == "code" else []
    if chat.get("web_tools", True):
        tools += web_tools(model)
    return tools


def is_web_error(e: Exception) -> bool:
    msg = (getattr(e, "message", "") or str(e)).lower()
    return "web_search" in msg or "web_fetch" in msg or "web search" in msg or "web fetch" in msg


def validate_input(schema: dict, args) -> str | None:
    if not isinstance(args, dict):
        return "工具參數格式錯誤（不是 JSON 物件）"
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return f"缺少必要參數「{key}」"
    checks = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
    }
    for key, value in args.items():
        spec = props.get(key)
        if spec is None:
            return f"不認得的參數「{key}」"
        if not checks[spec["type"]](value):
            return f"參數「{key}」的型別應該是 {spec['type']}"
    return None


def rel_display(ws: Path, p: Path) -> str:
    try:
        r = p.relative_to(ws).as_posix()
        return r if r != "." else "（資料夾最上層）"
    except ValueError:
        return str(p)


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".vscode", TRASH_NAME}


def skip_dir(e: Path) -> bool:
    return e.name in SKIP_DIRS or e.resolve() == DATA_DIR


def decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp950"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def tool_list_files(ws: Path, args: dict, run) -> str:
    root = resolve_path(ws, args.get("path"))
    if not root.exists():
        raise ToolError(f"找不到「{args.get('path')}」")
    if root.is_file():
        return f"{rel_display(ws, root)}（檔案，{human_size(root.stat().st_size)}）"
    depth = max(1, min(int(args.get("depth") or 3), 10))
    lines: list[str] = []
    limit = 500

    def walk(d: Path, level: int, indent: str) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError as e:
            lines.append(f"{indent}（無法讀取：{e}）")
            return
        for e in entries:
            if len(lines) >= limit:
                return
            if e.is_dir():
                if skip_dir(e):
                    lines.append(f"{indent}{e.name}/（略過內容）")
                    continue
                lines.append(f"{indent}{e.name}/")
                if level < depth:
                    walk(e, level + 1, indent + "  ")
            else:
                try:
                    size = human_size(e.stat().st_size)
                except OSError:
                    size = "?"
                lines.append(f"{indent}{e.name}  ({size})")

    walk(root, 1, "")
    header = f"資料夾：{rel_display(ws, root)}\n"
    if not lines:
        return header + "（資料夾是空的）"
    tail = f"\n…（只列出前 {limit} 項）" if len(lines) >= limit else ""
    return header + "\n".join(lines) + tail


def tool_read_file(ws: Path, args: dict, run) -> str:
    p = resolve_path(ws, args["path"])
    if not p.exists():
        raise ToolError(f"找不到檔案「{args['path']}」")
    if p.is_dir():
        raise ToolError(f"「{args['path']}」是資料夾，請用 list_files")
    data = p.read_bytes()
    if b"\x00" in data[:8000]:
        return f"「{args['path']}」是二進位檔案（{human_size(len(data))}），無法以文字讀取。"
    text = decode_bytes(data)
    lines = text.splitlines(keepends=True)
    total = len(lines)
    if total == 0:
        return f"檔案「{args['path']}」是空的。"
    start = max(1, int(args.get("offset") or 1))
    limit = args.get("limit")
    end = total if not limit else min(total, start - 1 + max(1, int(limit)))
    chunk = "".join(lines[start - 1:end])
    note = ""
    if len(chunk) > MAX_READ_CHARS:
        chunk = chunk[:MAX_READ_CHARS]
        note = "\n…（內容太長已截斷，請用 offset／limit 分段讀取）"
    rng = f"第 {start}–{end} 行" if (start > 1 or end < total) else "全部"
    return f"檔案「{args['path']}」共 {total} 行（{rng}）：\n{chunk}{note}"


def tool_write_file(ws: Path, args: dict, run) -> str:
    p = resolve_path(ws, args["path"])
    if p == ws or p.is_dir():
        raise ToolError("請提供檔案路徑，而不是資料夾")
    p.parent.mkdir(parents=True, exist_ok=True)
    existed = p.exists()
    content = args["content"]
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    n_lines = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
    return f"{'已覆寫' if existed else '已建立'}「{rel_display(ws, p)}」（{n_lines} 行，{len(content)} 字元）"


def tool_edit_file(ws: Path, args: dict, run) -> str:
    p = resolve_path(ws, args["path"])
    if not p.is_file():
        raise ToolError(f"找不到檔案「{args['path']}」")
    old, new = args["old_text"], args["new_text"]
    if old == "":
        raise ToolError("old_text 不能是空的；要寫入整個檔案請用 write_file")
    try:
        text = p.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError("這個檔案不是 UTF-8 文字檔，無法用 edit_file 修改；請改用 write_file 重寫")
    count = text.count(old)
    if count == 0 and "\r\n" in text and "\r\n" not in old:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        count = text.count(old)
    if count == 0:
        raise ToolError("在檔案中找不到 old_text（必須完全一致，包含空白與換行）。請先用 read_file 確認內容。")
    if count > 1 and not args.get("replace_all"):
        raise ToolError(f"old_text 在檔案中出現 {count} 次；請多包含一些前後文讓它只出現一次，或設 replace_all 為 true。")
    text = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return f"已修改「{rel_display(ws, p)}」（取代 {count if args.get('replace_all') else 1} 處）"


def tool_delete_file(ws: Path, args: dict, run) -> str:
    p = resolve_path(ws, args["path"])
    if p == ws:
        raise ToolError("不能刪除整個資料夾")
    if not p.exists():
        raise ToolError(f"找不到「{args['path']}」")
    trash = ws / TRASH_NAME / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    trash.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(trash / p.name))
    return f"已把「{rel_display(ws, p)}」移到 {TRASH_NAME}（可以從那裡復原）"


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def tool_run_command(ws: Path, args: dict, run) -> str:
    command = args["command"].strip()
    if not command:
        raise ToolError("指令是空的")
    timeout = max(1, min(int(args.get("timeout") or 120), 600))
    prefix = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "$OutputEncoding=[System.Text.Encoding]::UTF8; $ProgressPreference='SilentlyContinue'; "
    )
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    for k in ("VIRTUAL_ENV", "PYTHONHOME"):
        env.pop(k, None)
    proc = subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", prefix + command],
        cwd=str(ws), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    run.proc = proc
    chunks: list[bytes] = []

    def reader() -> None:
        try:
            for chunk in iter(lambda: proc.stdout.read1(65536), b""):
                chunks.append(chunk)
        except Exception:
            pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.time() + timeout
    status = None
    while proc.poll() is None:
        if run.cancel.is_set():
            kill_tree(proc)
            status = "（使用者按了停止，指令已強制結束）"
            break
        if time.time() > deadline:
            kill_tree(proc)
            status = f"（超過 {timeout} 秒仍未結束，已強制結束）"
            break
        time.sleep(0.1)
    t.join(3)
    run.proc = None
    out = ANSI_RE.sub("", b"".join(chunks).decode("utf-8", errors="replace")).replace("\r\n", "\n")
    if len(out) > MAX_TOOL_OUTPUT:
        out = out[:10_000] + f"\n…（中間省略 {len(out) - MAX_TOOL_OUTPUT} 字元）…\n" + out[-(MAX_TOOL_OUTPUT - 10_000):]
    head = status or f"結束代碼：{proc.returncode}"
    return f"{head}\n{out.strip() or '（沒有輸出）'}"


HANDLERS = {
    "list_files": tool_list_files,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "edit_file": tool_edit_file,
    "delete_file": tool_delete_file,
    "run_command": tool_run_command,
}


# ---------------------------------------------------------------------------
# 附件（檔案、照片）
# ---------------------------------------------------------------------------
ATTACH_NOTE_PREFIX = "【附件說明】"
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
TEXT_EXTS = {
    ".txt", ".md", ".py", ".js", ".ts", ".jsx", ".tsx", ".vue", ".html", ".htm", ".css", ".json", ".csv", ".tsv",
    ".xml", ".yaml", ".yml", ".ini", ".cfg", ".toml", ".log", ".bat", ".cmd", ".ps1", ".sh", ".java", ".kt", ".c",
    ".cpp", ".h", ".hpp", ".cs", ".go", ".rs", ".php", ".rb", ".sql", ".srt", ".lua", ".gd", ".r", ".swift",
}
MAX_ATTACH_BYTES = 100 * 1024 * 1024
MAX_IMAGE_SIDE = 2000
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_INLINE_TEXT = 150_000
MAX_ATTACHMENTS = 20


def attachment_kind(p: Path) -> str:
    ext = p.suffix.lower()
    if ext in IMAGE_TYPES:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in TEXT_EXTS:
        return "text"
    try:
        with open(p, "rb") as f:
            head = f.read(8192)
        if head and b"\x00" not in head:
            head.decode("utf-8")
            return "text"
    except (OSError, UnicodeDecodeError):
        pass
    return "file"


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name).name).strip(" .")
    return name or "檔案"


def unique_dest(folder: Path, name: str) -> Path:
    dest = folder / safe_filename(name)
    stem, suffix, i = dest.stem, dest.suffix, 1
    while dest.exists():
        dest = folder / f"{stem} ({i}){suffix}"
        i += 1
    return dest


def thumb_data_url(p: Path) -> str | None:
    try:
        from PIL import Image, ImageOps

        with Image.open(p) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((320, 320))
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.split()[-1])
                im = bg
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=82)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def save_upload(name: str | None, data: bytes) -> dict:
    uid = uuid.uuid4().hex
    folder = UPLOADS_DIR / uid
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / safe_filename(name or f"貼上的圖片-{datetime.now():%Y%m%d-%H%M%S}.png")
    p.write_bytes(data)
    kind = attachment_kind(p)
    meta = {"id": uid, "name": p.name, "kind": kind, "size": len(data)}
    if kind == "image":
        meta["thumb"] = thumb_data_url(p)
    return meta


def upload_path(uid: str) -> Path:
    if not HEX32_RE.match(uid or ""):
        raise UserFacingError("附件編號不正確")
    d = UPLOADS_DIR / uid
    files = [f for f in d.iterdir() if f.is_file()] if d.is_dir() else []
    if not files:
        raise UserFacingError("找不到附件，可能已經被刪除了，請重新加入。")
    return files[0]


def image_block(p: Path) -> dict | None:
    data = p.read_bytes()
    mime = IMAGE_TYPES[p.suffix.lower()]
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as im:
            rotated = im.getexif().get(0x0112, 1) not in (0, 1)
            if rotated or max(im.size) > MAX_IMAGE_SIDE or getattr(im, "is_animated", False) or len(data) > 3_500_000:
                im.seek(0)
                im = ImageOps.exif_transpose(im)
                im.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
                has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
                buf = io.BytesIO()
                if has_alpha:
                    im.convert("RGBA").save(buf, "PNG", optimize=True)
                    mime = "image/png"
                else:
                    im.convert("RGB").save(buf, "JPEG", quality=88)
                    mime = "image/jpeg"
                data = buf.getvalue()
    except ImportError:
        pass
    except Exception:
        return None
    if len(data) > 5 * 1024 * 1024:
        return None
    return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(data).decode()}}


def build_user_content(ws: Path | None, text: str, ids: list[str]):
    """把文字和附件組成要送給 Claude 的使用者訊息。ws 是 Claude Code 模式的資料夾（聊天模式為 None）。"""
    if not ids:
        return text
    blocks: list[dict] = []
    lines: list[str] = []
    for uid in ids[:MAX_ATTACHMENTS]:
        p = upload_path(uid)
        name, size, kind = p.name, p.stat().st_size, attachment_kind(p)
        if kind == "image":
            b = image_block(p)
            if b:
                blocks.append(b)
                lines.append(f"• {name}（圖片，內容在上方）")
                continue
        elif kind == "pdf" and size <= MAX_PDF_BYTES:
            blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                          "data": base64.b64encode(p.read_bytes()).decode()}})
            lines.append(f"• {name}（PDF，內容在上方）")
            continue
        elif kind == "text":
            t = decode_bytes(p.read_bytes())
            if len(t) <= MAX_INLINE_TEXT:
                lines.append(f"• {name}（文字檔，內容如下）\n<file name=\"{name}\">\n{t}\n</file>")
                continue
        # 無法直接附上內容的檔案（Excel、Word、壓縮檔、太大的檔案…）
        if ws is not None:
            folder = ws / ATTACH_DIR_NAME
            folder.mkdir(parents=True, exist_ok=True)
            dest = unique_dest(folder, name)
            shutil.copy2(p, dest)
            lines.append(f"• {dest.relative_to(ws).as_posix()}（{human_size(size)}，已複製到資料夾；需要時可以用 run_command 寫程式處理）")
        else:
            lines.append(f"• {name}（{human_size(size)}，聊天模式無法讀取這種檔案；如果需要處理，請建議使用者改用 Claude Code 模式）")
    note = ATTACH_NOTE_PREFIX + "使用者附上了以下檔案：\n" + "\n".join(lines)
    blocks.append({"type": "text", "text": note})
    blocks.append({"type": "text", "text": text or "請看我附上的檔案。"})
    return blocks


# ---------------------------------------------------------------------------
# Windows 選擇資料夾視窗（新式介面，會跳到最前面）
# ---------------------------------------------------------------------------
FOLDER_PICKER_CS = r"""
using System;
using System.Runtime.InteropServices;
public static class ApiDashenFolderPicker {
  [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")] class FileOpenDialogRCW {}
  [ComImport, Guid("42f85136-db7e-439c-85f1-e4075d135fc8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IFileDialog {
    [PreserveSig] int Show(IntPtr parent);
    void SetFileTypes(uint cFileTypes, IntPtr rgFilterSpec);
    void SetFileTypeIndex(uint iFileType);
    void GetFileTypeIndex(out uint piFileType);
    void Advise(IntPtr pfde, out uint pdwCookie);
    void Unadvise(uint dwCookie);
    void SetOptions(uint fos);
    void GetOptions(out uint pfos);
    void SetDefaultFolder(IShellItem psi);
    void SetFolder(IShellItem psi);
    void GetFolder(out IShellItem ppsi);
    void GetCurrentSelection(out IShellItem ppsi);
    void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string pszName);
    void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
    void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
    void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string pszText);
    void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
    void GetResult(out IShellItem ppsi);
  }
  [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IShellItem {
    void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
    void GetParent(out IShellItem ppsi);
    void GetDisplayName(uint sigdnName, [MarshalAs(UnmanagedType.LPWStr)] out string ppszName);
    void GetAttributes(uint sfgaoMask, out uint psfgaoAttribs);
    void Compare(IShellItem psi, uint hint, out int piOrder);
  }
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName([MarshalAs(UnmanagedType.LPWStr)] string pszPath, IntPtr pbc,
      [MarshalAs(UnmanagedType.LPStruct)] Guid riid, out IShellItem ppv);
  [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr value);
  [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] static extern IntPtr GetThreadDpiAwarenessContext();
  [DllImport("user32.dll")] static extern int GetAwarenessFromDpiAwarenessContext(IntPtr value);

  // 讓視窗依螢幕實際解析度繪製（不然在高解析度螢幕會被放大而變模糊）
  public static void InitDpi() {
    try { if (SetProcessDpiAwarenessContext(new IntPtr(-4))) return; } catch {}
    try { SetProcessDPIAware(); } catch {}
  }
  public static int DpiAwareness() {
    try { return GetAwarenessFromDpiAwarenessContext(GetThreadDpiAwarenessContext()); } catch { return -1; }
  }

  static IFileDialog Make(string title, string okLabel, string initial) {
    IFileDialog d = (IFileDialog)new FileOpenDialogRCW();
    uint opts; d.GetOptions(out opts);
    d.SetOptions(opts | 0x20u | 0x40u | 0x800u);  // 選資料夾、只要真實路徑、路徑必須存在
    d.SetTitle(title);
    d.SetOkButtonLabel(okLabel);
    if (!string.IsNullOrEmpty(initial) && System.IO.Directory.Exists(initial)) {
      try { IShellItem f; SHCreateItemFromParsingName(initial, IntPtr.Zero, typeof(IShellItem).GUID, out f); d.SetFolder(f); } catch {}
    }
    return d;
  }
  public static string SelfTest(string initial) { Make("t", "ok", initial); return "ok"; }
  public static string Pick(IntPtr owner, string title, string okLabel, string initial) {
    IFileDialog d = Make(title, okLabel, initial);
    if (d.Show(owner) != 0) return null;
    IShellItem r; d.GetResult(out r);
    string path; r.GetDisplayName(0x80058000u, out path);
    return path;
  }
}
"""

PS_FOLDER_PICKER = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$compiled = $true
try { Add-Type -TypeDefinition $env:PICK_CS -ErrorAction Stop; [ApiDashenFolderPicker]::InitDpi() } catch { $compiled = $false }
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
if ($env:PICK_SELFTEST) {
  [ApiDashenFolderPicker]::SelfTest($env:PICK_DIR) | Out-Null
  ConvertTo-Json -Compress -InputObject @{ selftest = 'ok'; dpi = [ApiDashenFolderPicker]::DpiAwareness() }
  exit 0
}
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = 'None'
$owner.Opacity = 0
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Show()
$owner.Activate()
$path = $null
try {
  if (-not $compiled) { throw 'no picker' }
  $path = [ApiDashenFolderPicker]::Pick($owner.Handle, $env:PICK_TITLE, $env:PICK_OK, $env:PICK_DIR)
} catch {
  $fb = New-Object System.Windows.Forms.FolderBrowserDialog
  $fb.Description = $env:PICK_TITLE
  if ($env:PICK_DIR) { $fb.SelectedPath = $env:PICK_DIR }
  if ($fb.ShowDialog($owner) -eq 'OK') { $path = $fb.SelectedPath }
}
$owner.Close()
if ($path) { ConvertTo-Json -Compress -InputObject @{ path = $path } } else { '{}' }
"""
_pick_lock = threading.Lock()


def pick_folder_dialog(initial: str) -> str:
    fake = os.environ.get("API_DASHEN_FAKE_FOLDER")
    if fake is not None:  # 自動測試用
        return fake
    if not _pick_lock.acquire(blocking=False):
        raise UserFacingError("選擇資料夾的視窗已經開著了（可能在其他視窗後面）。")
    try:
        env = dict(os.environ, PICK_CS=FOLDER_PICKER_CS, PICK_DIR=initial or str(Path.home() / "Desktop"),
                   PICK_TITLE="選擇要交給 Claude 的資料夾", PICK_OK="選擇這個資料夾")
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command", PS_FOLDER_PICKER],
            capture_output=True, timeout=3600, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = [ln for ln in (r.stdout or b"").decode("utf-8", errors="replace").splitlines() if ln.strip()]
        if not lines:
            raise UserFacingError("無法開啟選擇資料夾的視窗，可以直接把資料夾路徑貼到輸入框裡。")
        return json.loads(lines[-1]).get("path") or ""
    finally:
        _pick_lock.release()


# ---------------------------------------------------------------------------
# 執行中的任務狀態（同一時間只跑一個）
# ---------------------------------------------------------------------------
class RunState:
    def __init__(self, chat: dict) -> None:
        self.chat = chat
        self.cancel = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.approvals: dict[str, dict] = {}

    def stop(self) -> None:
        self.cancel.set()
        for a in list(self.approvals.values()):
            a["event"].set()
        if self.proc is not None:
            kill_tree(self.proc)


_run_lock = threading.Lock()
CURRENT_RUN: RunState | None = None


def approval_text(name: str, args: dict) -> tuple[str, str]:
    if name == "write_file":
        content = args.get("content", "")
        return f"建立／覆寫檔案「{args.get('path')}」", content[:1500] + ("\n…" if len(content) > 1500 else "")
    if name == "edit_file":
        return f"修改檔案「{args.get('path')}」", f"原本：\n{args.get('old_text', '')[:600]}\n\n改成：\n{args.get('new_text', '')[:600]}"
    if name == "delete_file":
        return f"刪除「{args.get('path')}」（會移到 {TRASH_NAME}，可以復原）", ""
    return "執行指令", args.get("command", "")


def ask_approval(run: RunState, emit, tool_id: str, name: str, args: dict) -> bool:
    aid = uuid.uuid4().hex
    slot = {"event": threading.Event(), "decision": None}
    run.approvals[aid] = slot
    title, detail = approval_text(name, args)
    emit("approval", id=aid, tool_id=tool_id, name=name, title=title, detail=detail)
    deadline = time.time() + 30 * 60
    while not slot["event"].wait(0.5):
        if run.cancel.is_set() or time.time() > deadline:
            break
    run.approvals.pop(aid, None)
    if run.cancel.is_set():
        raise Cancelled()
    decision = slot["decision"]
    if decision == "always":
        run.chat["permission"] = "auto"
        add_note(run.chat, permission_note("auto"))
        save_chat(run.chat)
        emit("permission", value="auto")
    return decision in ("allow", "always")


# ---------------------------------------------------------------------------
# 和 Claude 對話（含工具迴圈）
# ---------------------------------------------------------------------------
def price_for(model_id: str) -> dict:
    if model_id in MODELS:
        return MODELS[model_id]
    for mid, p in MODELS.items():
        if model_id.startswith(mid):
            return p
    return MODELS[DEFAULT_MODEL]


def usage_cost(model_id: str, usage) -> float:
    p = price_for(model_id)
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cr = getattr(usage, "cache_read_input_tokens", 0) or 0
    searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0) or 0
    return (inp * p["in"] + cw * p["in"] * 1.25 + cr * p["cache_read"] + out * p["out"]) / 1_000_000 + searches * WEB_SEARCH_PRICE


def clean_content(final) -> list[dict]:
    """把模型回應轉成可以原樣送回 API 的 dict。

    若回應中途因安全機制改由其他模型接手（出現 fallback 區塊），依官方規則：
    最後一個 fallback 區塊之前，只保留文字和成對的搜尋區塊，其他內部區塊不送回。
    """
    blocks = [b.to_dict(exclude_none=True) for b in final.content]
    last_fb = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=-1)
    if last_fb < 0:
        return blocks
    result_ids = {b.get("tool_use_id") for b in blocks[:last_fb] if b.get("type") in ("web_search_tool_result", "web_fetch_tool_result")}
    kept = []
    for i, b in enumerate(blocks):
        t = b.get("type")
        if i >= last_fb or t in ("text", "fallback", "web_search_tool_result", "web_fetch_tool_result"):
            kept.append(b)
        elif t == "server_tool_use" and b.get("id") in result_ids:
            kept.append(b)
    return kept


def summarize_server_result(d: dict) -> dict:
    c = d.get("content")
    if isinstance(c, list):
        items = [{"title": x.get("title") or x.get("url"), "url": x.get("url")} for x in c if isinstance(x, dict) and x.get("url")]
        return {"ok": True, "items": items[:10]}
    if isinstance(c, dict):
        if "error_code" in c or str(c.get("type", "")).endswith("error"):
            return {"ok": False, "error": c.get("error_code") or "error"}
        if c.get("url"):
            title = ((c.get("content") or {}).get("title") if isinstance(c.get("content"), dict) else None) or c["url"]
            return {"ok": True, "items": [{"title": title, "url": c["url"]}]}
    return {"ok": True, "items": []}


def stream_once(client: anthropic.Anthropic, params: dict, emit, run: RunState):
    tool_chars: dict[int, int] = {}
    server_blocks: dict[int, tuple[str, str]] = {}
    last_progress = 0.0
    with client.beta.messages.stream(**params) as stream:
        for ev in stream:
            if run.cancel.is_set():
                raise Cancelled()
            t = ev.type
            if t == "message_start":
                emit("model", model=ev.message.model)
            elif t == "content_block_start":
                b = ev.content_block
                bt = b.type
                if bt in ("thinking", "redacted_thinking"):
                    emit("block_start", index=ev.index, kind="thinking")
                elif bt == "text":
                    emit("block_start", index=ev.index, kind="text")
                elif bt == "tool_use":
                    tool_chars[ev.index] = 0
                    emit("block_start", index=ev.index, kind="tool_use", id=b.id, name=b.name)
                elif bt == "server_tool_use":
                    server_blocks[ev.index] = (b.id, b.name)
                    emit("block_start", index=ev.index, kind="server_tool", id=b.id, name=b.name)
                elif bt in ("web_search_tool_result", "web_fetch_tool_result"):
                    d = b.to_dict(exclude_none=True)
                    emit("server_result", tool_use_id=d.get("tool_use_id"), **summarize_server_result(d))
                elif bt == "fallback":
                    to = getattr(getattr(b, "to", None), "model", "") or "其他模型"
                    emit("notice", level="info", text=f"安全機制改由 {to} 接手回答。")
            elif t == "content_block_delta":
                d = ev.delta
                if d.type == "thinking_delta" and d.thinking:
                    emit("delta", index=ev.index, kind="thinking", text=d.thinking)
                elif d.type == "text_delta" and d.text:
                    emit("delta", index=ev.index, kind="text", text=d.text)
                elif d.type == "citations_delta":
                    c = getattr(d, "citation", None)
                    url = getattr(c, "url", None)
                    if url:
                        emit("citation", url=url, title=getattr(c, "title", None) or url)
                elif d.type == "input_json_delta" and ev.index in tool_chars:
                    tool_chars[ev.index] += len(d.partial_json or "")
                    now = time.time()
                    if now - last_progress > 0.25:
                        last_progress = now
                        emit("tool_progress", index=ev.index, chars=tool_chars[ev.index])
            elif t == "content_block_stop" and ev.index in server_blocks:
                sid, name = server_blocks.pop(ev.index)
                snap = getattr(stream, "current_message_snapshot", None)
                inp = {}
                try:
                    inp = snap.content[ev.index].input or {}
                except Exception:
                    pass
                emit("server_tool", id=sid, name=name, input=inp if isinstance(inp, dict) else {})
        return stream.get_final_message()


def summarize_input(args) -> dict:
    if not isinstance(args, dict):
        return {}
    out = {}
    for k, v in args.items():
        if isinstance(v, str) and len(v) > 20_000:
            v = v[:20_000] + "\n…（以下省略）"
        out[k] = v
    return out


def execute_tool(block: dict, ws: Path, emit, run: RunState) -> dict:
    tid, name, args = block["id"], block["name"], block.get("input")
    emit("tool_call", id=tid, name=name, input=summarize_input(args))

    def fail(msg: str) -> dict:
        emit("tool_result", id=tid, ok=False, text=msg)
        return {"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": msg}

    perm = run.chat["permission"]
    spec = TOOL_SPECS.get(name)
    if spec is None:
        return fail(f"沒有名為 {name} 的工具")
    if perm == "read" and name not in READ_TOOLS:
        return fail("目前權限是「唯讀」，不能修改檔案或執行指令。請告訴使用者：如果要修改，請在下方把權限切換成其他模式。")
    problem = validate_input(spec["input_schema"], args)
    if problem:
        return fail(f"INVALID_INPUT：{problem}。收到的參數：{json.dumps(args, ensure_ascii=False)[:500]}")
    if name in NEEDS_APPROVAL[perm]:
        if not ask_approval(run, emit, tid, name, args):
            return fail("使用者拒絕了這個動作。")
    try:
        out = HANDLERS[name](ws, args, run)
    except ToolError as e:
        return fail(str(e))
    except Exception as e:
        log_error(f"工具 {name}")
        return fail(f"執行時發生錯誤：{type(e).__name__}: {e}")
    finally:
        if name in FILE_CHANGING_TOOLS:
            emit("files_changed")
    if run.cancel.is_set() and name == "run_command":
        emit("tool_result", id=tid, ok=False, text=out)
        return {"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": out}
    emit("tool_result", id=tid, ok=True, text=out)
    return {"type": "tool_result", "tool_use_id": tid, "content": out}


def friendly_api_error(e: Exception) -> str:
    if isinstance(e, anthropic.AuthenticationError):
        return "API 金鑰無效或已被停用，請到「設定」重新輸入。"
    if isinstance(e, anthropic.PermissionDeniedError):
        return f"這把金鑰沒有使用此功能或模型的權限：{e.message}"
    if isinstance(e, anthropic.NotFoundError):
        return "找不到這個模型（你的帳號可能還不能使用它），請在下方換一個模型再試。"
    if isinstance(e, anthropic.RateLimitError):
        return "請求太頻繁或已達用量上限，請稍等一下再試。"
    if isinstance(e, anthropic.BadRequestError):
        msg = e.message or ""
        low = msg.lower()
        if "credit balance" in low:
            return "API 帳戶餘額不足，請到 Claude Console 儲值後再試。"
        if "prompt is too long" in low or "too many tokens" in low or "context window" in low:
            return "這個對話已經太長了，請開一個新對話（可以先請 Claude 整理重點，再貼到新對話）。"
        if "image" in low and ("size" in low or "dimension" in low or "large" in low):
            return "有張圖片太大或格式不支援，請換一張圖片再試。"
        if is_web_error(e):
            return f"網路搜尋無法使用（可能要先到 Claude Console 的設定開啟網路搜尋），可以先把下方的「搜尋」關掉。原始訊息：{msg}"
        return f"請求被 API 拒絕：{msg}"
    if isinstance(e, anthropic.APIStatusError) and e.status_code == 413:
        return "這次送出的內容太大了（通常是附件太多或太大），請少放一些檔案再試。"
    if isinstance(e, anthropic.APIStatusError):
        if e.status_code in (500, 502, 503, 504, 529) or e.status_code == 200:
            return "Claude 伺服器目前忙碌或暫時出錯，請稍後再試一次。"
        return f"API 錯誤（{e.status_code}）：{e.message}"
    if isinstance(e, anthropic.APIConnectionError):
        return "連不上 Claude API，請檢查網路連線。"
    if isinstance(e, UserFacingError):
        return str(e)
    return f"發生錯誤：{type(e).__name__}: {e}"


def run_turn(chat: dict, text: str, attachments: list[str], emit, run: RunState, regenerate: bool = False) -> None:
    cfg = load_config()
    model = cfg["model"]
    messages: list = chat["messages"]
    added_reply = False  # 這一輪是否已經把 Claude 的回覆存進紀錄
    streaming = False  # 是否正在接收回覆（中途停止時要把半截的畫面拿掉）
    removed_tail: list = []  # 「重新回答」時先拿掉的舊回答（失敗會放回去）
    pending_snapshot = list(chat.get("pending_notes") or [])

    def persist() -> None:
        if messages:
            save_chat(chat)

    flushed: list[str] = []  # 這一輪送出的系統備註（失敗時要放回去）

    def rollback(reason_text: str | None = None) -> None:
        """這一輪還沒有任何回覆時，把狀態恢復原狀（新訊息放回輸入框／舊回答放回去）。"""
        if added_reply:
            return
        if regenerate:
            del messages[start_len:]
            messages.extend(removed_tail)
            chat["pending_notes"] = pending_snapshot
            persist()
            emit("reload_chat")
            return
        if len(messages) <= start_len:
            return
        del messages[start_len:]
        if flushed:
            chat["pending_notes"] = flushed + (chat.get("pending_notes") or [])
        if messages:
            save_chat(chat)
        else:
            chat["title"] = ""
            try:
                chat_file(chat["id"]).unlink(missing_ok=True)
            except OSError:
                pass
        emit("restore_input", text=text, reason=reason_text or "", chat_removed=not messages)

    try:
        ws = chat_folder(chat) if chat["mode"] == "code" else None
        content = None if regenerate else build_user_content(ws, text, attachments)
    except (UserFacingError, ToolError, OSError) as e:
        emit("error", text=str(e))
        if not regenerate:
            emit("restore_input", text=text, reason="無法送出", chat_removed=not messages)
        return

    if regenerate:
        idx = last_real_user_index(messages)
        if idx is None:
            emit("error", text="沒有可以重新回答的訊息。")
            return
        keep = idx + 1
        while keep < len(messages) and messages[keep]["role"] == "system":
            keep += 1
        removed_tail = messages[keep:]
        del messages[keep:]
        restore_notes(chat, removed_tail)
        start_len = len(messages)
    else:
        start_len = len(messages)
    # 對話開頭（系統提示）在第一則訊息時就固定下來，之後的設定變更改用系統備註
    if not messages:
        chat["web_tools"] = chat.get("web_tools", True)
        chat["web_on"] = cfg["web_search"]
        chat["system"] = build_system(chat, ws, chat["web_on"])
    else:
        if not chat.get("system"):  # 舊版對話
            chat.setdefault("web_tools", True)
            chat.setdefault("web_on", cfg["web_search"])
            chat["system"] = build_system(chat, ws, chat["web_on"])
        if chat.get("web_tools") and bool(chat.get("web_on")) != cfg["web_search"]:
            add_note(chat, NOTE_WEB_ON if cfg["web_search"] else NOTE_WEB_OFF)
            chat["web_on"] = cfg["web_search"]
    if not regenerate:
        messages.append({"role": "user", "content": content})
    flushed += flush_notes(chat)
    if not chat.get("title"):
        first_name = ""
        if attachments:
            try:
                first_name = upload_path(attachments[0]).name
            except UserFacingError:
                pass
        chat["title"] = make_title(text or first_name or "新對話")
    if not regenerate:
        save_chat(chat)
    if ws is not None:
        remember_folder(str(ws))
    emit("chat", id=chat["id"], title=chat["title"], mode=chat["mode"], folder=chat.get("folder"), permission=chat["permission"])

    try:
        client = make_client(cfg)
        rounds = 0
        json_retries = 0
        net_retries = 0
        while True:
            if run.cancel.is_set():
                raise Cancelled()
            flushed += flush_notes(chat)  # 執行途中改了權限
            params = {
                "model": model,
                "max_tokens": MAX_TOKENS,
                "system": chat["system"],
                "messages": messages,
                "thinking": {"type": "adaptive", "display": "summarized",
                             "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
                "output_config": {"effort": cfg["effort"]},
                "cache_control": {"type": "ephemeral"},
                "betas": [BINDING_BETA],
            }
            tools = build_tools(chat, model)
            if tools:
                params["tools"] = tools
            if MODELS[model]["fallbacks"]:
                # 安全機制誤擋時，伺服器端自動改派建議的模型接手
                params["betas"].append(FALLBACK_BETA)
                params["fallbacks"] = "default"

            emit("turn_start")
            streaming = True
            try:
                final = stream_once(client, params, emit, run)
                streaming = False
            except ValueError:
                streaming = False
                # 工具參數 JSON 完全無法解析：這一輪作廢重來（最多 2 次）
                emit("turn_discard")
                json_retries += 1
                if json_retries > 2:
                    raise UserFacingError("Claude 產生的工具參數格式錯誤，請再試一次。")
                continue
            except anthropic.BadRequestError as e:
                streaming = False
                first_request = not any(m["role"] == "assistant" for m in messages)
                if is_web_error(e) and chat.get("web_tools") and first_request:
                    # 帳號不能用網路搜尋：這個對話改成不帶搜尋工具，並關掉搜尋開關
                    emit("turn_discard")
                    chat["web_tools"] = False
                    chat["web_on"] = False
                    chat["system"] = build_system(chat, ws, False)
                    c2 = load_config()
                    c2["web_search"] = False
                    save_config(c2)
                    emit("config", web_search=False)
                    emit("notice", level="warn", text="你的 API 帳號目前不能使用網路搜尋（可以到 Claude Console 的設定開啟），已自動關閉搜尋，這次先不上網回答。")
                    continue
                raise
            except (anthropic.APIConnectionError, anthropic.APIStatusError) as e:
                streaming = False
                code = getattr(e, "status_code", None)
                retryable = isinstance(e, anthropic.APIConnectionError) or code in (200, 429, 500, 502, 503, 504, 529)
                if retryable and net_retries < 3:
                    net_retries += 1
                    wait = 20 if code == 429 else 4 * net_retries
                    why = "用量暫時達到上限" if code == 429 else "連線不穩或 Claude 伺服器忙碌"
                    emit("turn_discard")
                    emit("notice", level="info", text=f"{why}，{wait} 秒後自動重試（第 {net_retries}/3 次）…")
                    if run.cancel.wait(wait):
                        raise Cancelled()
                    continue
                raise
            json_retries = 0
            net_retries = 0

            cost = usage_cost(final.model, final.usage)
            chat["cost"] = chat.get("cost", 0.0) + cost
            u = final.usage
            emit(
                "usage",
                model=final.model,
                input=(u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0),
                output=u.output_tokens or 0,
                cost=cost,
                total=chat["cost"],
            )

            stop = final.stop_reason
            content_out = clean_content(final)
            tool_uses = [b for b in content_out if b.get("type") == "tool_use"]

            if stop == "refusal":
                emit("turn_discard")
                emit("notice", level="warn", text="這個請求被 Claude 的安全機制拒絕了。可以換個說法，或在下方換一個模型再試。")
                rollback("被安全機制拒絕")
                persist()
                break
            if stop == "max_tokens" and tool_uses:
                emit("turn_discard")
                emit("notice", level="warn", text="回應太長被截斷，請要求 Claude 把內容分成幾個較小的檔案或分段完成。")
                rollback("回應太長被截斷")
                persist()
                break
            if not content_out:
                emit("turn_discard")
                emit("notice", level="warn", text="Claude 沒有回應任何內容，請再試一次。")
                rollback()
                persist()
                break
            if stop == "pause_turn":
                # 搜尋等伺服器端工具還沒做完：把目前內容接上去，再請它繼續
                messages.append({"role": "assistant", "content": content_out})
                added_reply = True
                persist()
                continue
            if not tool_uses or ws is None:
                messages.append({"role": "assistant", "content": content_out})
                added_reply = True
                persist()
                if stop == "max_tokens":
                    emit("notice", level="warn", text="回應達到長度上限而中斷，可以說「繼續」讓它接著寫。")
                elif stop == "model_context_window_exceeded":
                    emit("notice", level="warn", text="這個對話已經太長了，建議開一個新對話。")
                break

            # 執行工具
            rounds += 1
            results = []
            for block in tool_uses:
                if run.cancel.is_set():
                    results.append({"type": "tool_result", "tool_use_id": block["id"], "is_error": True, "content": "使用者已停止，這個工具沒有執行。"})
                    emit("tool_result", id=block["id"], ok=False, text="已停止，未執行")
                    continue
                try:
                    results.append(execute_tool(block, ws, emit, run))
                except Cancelled:
                    results.append({"type": "tool_result", "tool_use_id": block["id"], "is_error": True, "content": "使用者已停止，這個工具沒有執行。"})
                    emit("tool_result", id=block["id"], ok=False, text="已停止，未執行")
            messages.append({"role": "assistant", "content": content_out})
            messages.append({"role": "user", "content": results})
            added_reply = True
            persist()
            if run.cancel.is_set():
                raise Cancelled()
            if rounds >= MAX_TOOL_ROUNDS:
                emit("notice", level="warn", text=f"已連續使用工具 {MAX_TOOL_ROUNDS} 次，先暫停。要繼續請說「繼續」。")
                break
    except Cancelled:
        if streaming:
            emit("turn_discard")
        emit("notice", level="info", text="已停止。")
        rollback("已停止")
    except Exception as e:  # noqa: BLE001 - 顯示給使用者看
        if not isinstance(e, (anthropic.APIError, UserFacingError)):
            log_error("回覆時")
        if streaming:
            emit("turn_discard")
        emit("error", text=friendly_api_error(e))
        rollback("發生錯誤")
    finally:
        persist()


# ---------------------------------------------------------------------------
# 網頁伺服器
# ---------------------------------------------------------------------------
def folder_tree(ws: Path, limit: int = 800) -> list[dict]:
    items: list[dict] = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return
        for e in entries:
            if len(items) >= limit:
                return
            is_dir = e.is_dir()
            if is_dir and skip_dir(e):
                continue
            try:
                size = 0 if is_dir else e.stat().st_size
            except OSError:
                size = 0
            items.append({"path": e.relative_to(ws).as_posix(), "name": e.name, "dir": is_dir, "depth": depth, "size": size})
            if is_dir and depth < 6:
                walk(e, depth + 1)

    walk(ws, 0)
    return items


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # 瀏覽器關閉連線是正常的，不要在黑色視窗印出一堆錯誤
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "APIDashen/2.0"

    def log_message(self, fmt, *args):  # 安靜一點
        pass

    # --- 小工具 ---
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        port = self.server.server_address[1]
        return host in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 160 * 1024 * 1024:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _authed(self) -> bool:
        global LAST_SEEN
        ok = secrets.compare_digest(self.headers.get("X-Token") or "", TOKEN)
        if ok:
            LAST_SEEN = time.time()
        return ok

    def do_GET(self):
        try:
            self._do_GET()
        except (ConnectionError, TimeoutError):
            pass
        except Exception:
            log_error(f"GET {self.path[:80]}")
            try:
                self._json({"error": "程式內部發生錯誤，已記錄到 .data/錯誤紀錄.log"}, 500)
            except Exception:
                pass

    def do_POST(self):
        try:
            self._do_POST()
        except (ConnectionError, TimeoutError):
            pass
        except Exception:
            log_error(f"POST {self.path[:80]}")
            try:
                self._json({"error": "程式內部發生錯誤，已記錄到 .data/錯誤紀錄.log"}, 500)
            except Exception:
                pass

    # --- GET ---
    def _do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        url = urlparse(self.path)
        if url.path == "/ping":
            return self._send(200, INSTANCE.encode(), "text/plain")
        if url.path in STATIC_FILES:
            f = STATIC_DIR / url.path.lstrip("/")
            if f.is_file():
                return self._send(200, f.read_bytes(), STATIC_FILES[url.path])
            return self._send(404, b"not found", "text/plain")
        if url.path in ("/", "/index.html"):
            global LAST_SEEN
            LAST_SEEN = time.time()
            html = (STATIC_DIR / "index.html").read_text("utf-8").replace("__TOKEN__", TOKEN)
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if not url.path.startswith("/api/"):
            return self._send(404, b"not found", "text/plain")
        if not self._authed():
            return self._json({"error": "unauthorized"}, 401)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/api/state":
                cfg = load_config()
                recent = []
                for f in cfg["recent_folders"]:
                    try:
                        recent.append(str(check_folder(f)))
                    except UserFacingError:
                        continue
                return self._json({
                    "has_key": bool(cfg.get("api_key")),
                    "env_credentials": env_has_credentials(),
                    "key_hint": key_hint(cfg.get("api_key", "")),
                    "model": cfg["model"],
                    "effort": cfg["effort"],
                    "web_search": cfg["web_search"],
                    "default_permission": cfg["default_permission"],
                    "recent_folders": recent,
                    "default_folder": str(DEFAULT_WORKSPACE),
                    "models": [{"id": k, "label": v["label"], "desc": v["desc"]} for k, v in MODELS.items() if v["pick"]],
                    "permissions": [{"id": k, **v} for k, v in PERMISSIONS.items()],
                    "chats": list_chats(),
                    "running": CURRENT_RUN is not None,
                })
            if url.path == "/api/chats":
                return self._json({"chats": list_chats()})
            if url.path == "/api/chat":
                return self._json(load_chat(q.get("id", "")))
            if url.path == "/api/files":
                ws = check_folder(q.get("folder"))
                return self._json({"folder": str(ws), "items": folder_tree(ws)})
            if url.path == "/api/file":
                ws = check_folder(q.get("folder"))
                p = resolve_path(ws, q.get("path", ""))
                if not p.is_file():
                    return self._json({"error": "找不到檔案"}, 404)
                data = p.read_bytes()
                if b"\x00" in data[:8000]:
                    return self._json({"path": q.get("path"), "binary": True, "size": len(data)})
                text = decode_bytes(data[:400_000])
                return self._json({"path": q.get("path"), "binary": False, "size": len(data), "content": text, "truncated": len(data) > 400_000})
        except (ToolError, UserFacingError) as e:
            return self._json({"error": str(e)}, 400)
        except FileNotFoundError:
            return self._json({"error": "找不到資料"}, 404)
        return self._json({"error": "not found"}, 404)

    # --- POST ---
    def _do_POST(self):
        if not self._host_ok() or not self._authed():
            return self._json({"error": "unauthorized"}, 401)
        path = urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/config":
                return self._json(self.update_config(body))
            if path == "/api/chat/delete":
                if CURRENT_RUN is not None and CURRENT_RUN.chat.get("id") == body.get("id"):
                    return self._json({"error": "請等目前的回覆結束再刪除"}, 409)
                chat_file(body.get("id", "")).unlink(missing_ok=True)
                return self._json({"ok": True})
            if path == "/api/chat/settings":
                return self._json(self.update_chat_settings(body))
            if path == "/api/stop":
                run = CURRENT_RUN
                if run:
                    run.stop()
                return self._json({"ok": True})
            if path == "/api/heartbeat":
                return self._json({"ok": True, "running": CURRENT_RUN is not None})
            if path == "/api/shutdown":
                run = CURRENT_RUN
                if run:
                    run.stop()
                self._json({"ok": True})
                print("使用者按了「結束程式」。")
                threading.Timer(0.3, self.server.shutdown).start()
                return None
            if path == "/api/rewind":
                return self._json(self.rewind_last(body))
            if path == "/api/approve":
                run = CURRENT_RUN
                slot = run.approvals.get(body.get("id", "")) if run else None
                if not slot:
                    return self._json({"error": "這個確認已經失效"}, 404)
                slot["decision"] = body.get("decision")
                slot["event"].set()
                return self._json({"ok": True})
            if path == "/api/open_folder":
                os.startfile(str(check_folder(body.get("folder"))))  # 用檔案總管開啟
                return self._json({"ok": True})
            if path == "/api/reveal":
                ws = check_folder(body.get("folder"))
                p = resolve_path(ws, body.get("path", ""))
                if p.exists():
                    subprocess.Popen(["explorer", "/select,", str(p)])
                return self._json({"ok": True})
            if path == "/api/pick_folder":
                picked = pick_folder_dialog(body.get("initial") or "")
                if not picked:
                    return self._json({"folder": ""})
                return self._json({"folder": str(check_folder(picked))})
            if path == "/api/check_folder":
                return self._json({"folder": str(check_folder(body.get("folder")))})
            if path == "/api/upload":
                try:
                    data = base64.b64decode(body.get("data") or "", validate=True)
                except ValueError:
                    raise UserFacingError("檔案資料不正確")
                if not data:
                    raise UserFacingError("檔案是空的")
                if len(data) > MAX_ATTACH_BYTES:
                    raise UserFacingError("檔案超過 100 MB，太大了")
                return self._json({"attachment": save_upload(body.get("name"), data)})
            if path == "/api/send":
                return self.handle_send(body)
        except (ToolError, UserFacingError) as e:
            return self._json({"error": str(e)}, 400)
        return self._json({"error": "not found"}, 404)

    def update_config(self, body: dict) -> dict:
        cfg = load_config()
        result: dict = {"ok": True}
        if "api_key" in body:
            key = (body.get("api_key") or "").strip()
            if key:
                if not key.isascii() or any(c.isspace() for c in key):
                    raise UserFacingError("金鑰格式不對（不能有中文或空白），請重新複製貼上。")
                try:
                    anthropic.Anthropic(api_key=key, max_retries=1, timeout=20).models.retrieve(cfg["model"])
                except anthropic.AuthenticationError:
                    raise UserFacingError("這把 API 金鑰無效，請確認有完整複製（通常以 sk-ant- 開頭）。")
                except anthropic.NotFoundError:
                    result["warning"] = "金鑰有效，但目前選的模型你的帳號可能不能用，可以換一個模型。"
                except anthropic.APIConnectionError:
                    result["warning"] = "暫時無法連線驗證金鑰，已先儲存。"
                except anthropic.APIError as e:
                    result["warning"] = f"已儲存，但驗證時出現訊息：{getattr(e, 'message', e)}"
            cfg["api_key"] = key
        if body.get("model") in MODELS and MODELS[body["model"]]["pick"]:
            cfg["model"] = body["model"]
        if body.get("effort") in EFFORTS:
            cfg["effort"] = body["effort"]
        if "web_search" in body:
            cfg["web_search"] = bool(body["web_search"])
        if body.get("default_permission") in PERMISSIONS:
            cfg["default_permission"] = body["default_permission"]
        save_config(cfg)
        return result

    def update_chat_settings(self, body: dict) -> dict:
        cid = body.get("id", "")
        run = CURRENT_RUN
        live = run is not None and run.chat.get("id") == cid
        chat = run.chat if live else load_chat(cid)
        if body.get("permission") in PERMISSIONS and body["permission"] != chat["permission"]:
            chat["permission"] = body["permission"]
            add_note(chat, permission_note(body["permission"]))
        if body.get("folder") and chat["mode"] == "code":
            if live:
                raise UserFacingError("回覆進行中不能換資料夾，請先等它完成。")
            new = str(check_folder(body["folder"]))
            if new != chat.get("folder"):
                chat["folder"] = new
                add_note(chat, folder_note(new))
            remember_folder(new)
        if isinstance(body.get("title"), str) and body["title"].strip():
            chat["title"] = body["title"].strip()[:60]
        save_chat(chat)
        return {"ok": True, "permission": chat["permission"], "folder": chat.get("folder"), "title": chat.get("title")}

    def rewind_last(self, body: dict) -> dict:
        """「編輯上一則」：拿掉最後一則使用者訊息和它之後的回覆，把文字還給輸入框。"""
        if CURRENT_RUN is not None:
            raise UserFacingError("回覆進行中，請先等它完成或按停止。")
        chat = load_chat(body.get("id", ""))
        messages = chat["messages"]
        idx = last_real_user_index(messages)
        if idx is None:
            raise UserFacingError("沒有可以編輯的訊息。")
        content = messages[idx]["content"]
        if isinstance(content, list) and any(b.get("type") in ("image", "document") for b in content):
            raise UserFacingError("這則訊息有附件，不能直接編輯；可以用「重新回答」，或重新傳一次。")
        if isinstance(content, str):
            text = content
        else:
            text = next((b.get("text", "") for b in reversed(content) if b.get("type") == "text" and not b.get("text", "").startswith(ATTACH_NOTE_PREFIX)), "")
        restore_notes(chat, messages[idx:])
        del messages[idx:]
        if messages:
            save_chat(chat)
        else:
            chat_file(chat["id"]).unlink(missing_ok=True)
        return {"ok": True, "text": text, "empty": not messages}

    def handle_send(self, body: dict):
        global CURRENT_RUN
        text = (body.get("text") or "").strip()
        attachments = [a for a in (body.get("attachments") or []) if isinstance(a, str)][:MAX_ATTACHMENTS]
        regenerate = bool(body.get("regenerate"))
        if regenerate and not body.get("chat_id"):
            return self._json({"error": "找不到要重新回答的對話"}, 400)
        if not text and not attachments and not regenerate:
            return self._json({"error": "訊息是空的"}, 400)
        chat = None
        cid = body.get("chat_id") or ""
        if cid:
            try:
                chat = load_chat(cid)
            except FileNotFoundError:
                chat = None
        if chat is None:
            mode = body.get("mode") if body.get("mode") in MODES else "chat"
            perm = body.get("permission") if body.get("permission") in PERMISSIONS else load_config()["default_permission"]
            folder = str(check_folder(body.get("folder"))) if mode == "code" else None
            chat = new_chat(mode, folder, perm)
        with _run_lock:
            if CURRENT_RUN is not None:
                return self._json({"error": "還有一個回覆正在進行，請先等它完成或按停止。"}, 409)
            run = RunState(chat)
            CURRENT_RUN = run

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        wlock = threading.Lock()

        def emit(event_type: str, /, **data) -> None:
            payload = json.dumps({**data, "type": event_type}, ensure_ascii=False)
            try:
                with wlock:
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except OSError:
                run.stop()  # 瀏覽器關掉或重新整理了

        try:
            run_turn(chat, text, attachments, emit, run, regenerate=regenerate)
        finally:
            with _run_lock:
                CURRENT_RUN = None
            emit("done", chat_id=chat["id"], total=chat.get("cost", 0.0))


# ---------------------------------------------------------------------------
# 啟動
# ---------------------------------------------------------------------------
def find_edge() -> str | None:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if p.exists():
                return str(p)
    return None


def open_window(url: str) -> None:
    if os.environ.get("API_DASHEN_NO_BROWSER"):
        return
    edge = find_edge()
    if edge:
        try:
            # 用 Edge 的「應用程式模式」開啟，看起來像獨立的桌面程式
            subprocess.Popen([edge, f"--app={url}", "--window-size=1280,860"])
            return
        except OSError:
            pass
    webbrowser.open(url)


def keep_window_icon() -> None:
    """讓聊天視窗在工作列上顯示清晰的圖示。

    Edge 的「應用程式模式」會把網頁 16 像素的小圖示放大當工作列圖示，在高解析度螢幕上很模糊。
    這裡直接把我們的高解析度圖示（依視窗所在螢幕的 DPI 挑尺寸）設定給視窗；
    Edge 之後換回去（例如標題改變時），就再設一次。
    """
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    ico = APP_DIR / "app-icon.ico"
    if not ico.exists():
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                               wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        user32.SendMessageTimeoutW.restype = wintypes.LPARAM
        user32.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        user32.GetPropW.restype = wintypes.HANDLE
        user32.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]

        class ICONINFO(ctypes.Structure):
            _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD), ("yHotspot", wintypes.DWORD),
                        ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]

        user32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(ICONINFO)]
        gdi32 = ctypes.WinDLL("gdi32")
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        get_dpi = getattr(user32, "GetDpiForWindow", None)
        if get_dpi:
            get_dpi.argtypes = [wintypes.HWND]
            get_dpi.restype = wintypes.UINT
        metrics = getattr(user32, "GetSystemMetricsForDpi", None)
        if metrics:
            metrics.argtypes = [ctypes.c_int, wintypes.UINT]
    except (AttributeError, OSError):
        return

    WM_GETICON, WM_SETICON, ICON_SMALL, ICON_BIG = 0x7F, 0x80, 0, 1
    PROP = "ApiDashenIcon"
    cache: dict[int, tuple[int, int]] = {}

    def icons_for(dpi: int) -> tuple[int, int]:
        if dpi not in cache:
            big = metrics(11, dpi) if metrics else 32 * dpi // 96      # SM_CXICON
            small = metrics(49, dpi) if metrics else 16 * dpi // 96    # SM_CXSMICON
            load = lambda n: user32.LoadImageW(None, str(ico), 1, n, n, 0x10) or 0  # IMAGE_ICON, LR_LOADFROMFILE
            cache[dpi] = (load(big), load(small))
        return cache[dpi]

    def icon_alive(h: int) -> bool:
        """圖示是否還有效（建立它的程式結束後就會失效）。"""
        info = ICONINFO()
        if not user32.GetIconInfo(h, ctypes.byref(info)):
            return False
        for bm in (info.hbmMask, info.hbmColor):
            if bm:
                gdi32.DeleteObject(bm)
        return True

    def send(hwnd, msg, wparam, lparam) -> int:
        out = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(hwnd, msg, wparam, lparam, 0x0002, 500, ctypes.byref(out))  # SMTO_ABORTIFHUNG
        return out.value if ok else -1

    def find_windows() -> list:
        found = []
        cls = ctypes.create_unicode_buffer(64)
        title = ctypes.create_unicode_buffer(512)

        def cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                user32.GetClassNameW(hwnd, cls, 64)
                if cls.value == "Chrome_WidgetWin_1":
                    user32.GetWindowTextW(hwnd, title, 512)
                    if title.value.endswith("API大神"):
                        found.append(hwnd)
            return True

        user32.EnumWindows(enum_proc(cb), 0)
        return found

    announced = False
    while True:
        try:
            for hwnd in find_windows():
                dpi = get_dpi(hwnd) if get_dpi else 96
                big, small = icons_for(dpi or 96)
                if not big:
                    continue
                current = send(hwnd, WM_GETICON, ICON_BIG, 0)
                if current and current == (user32.GetPropW(hwnd, PROP) or 0) and icon_alive(current):
                    continue  # 已經是我們（或另一份 API大神）設定的、而且還有效的圖示
                send(hwnd, WM_SETICON, ICON_BIG, big)
                send(hwnd, WM_SETICON, ICON_SMALL, small or big)
                user32.SetPropW(hwnd, PROP, big)
                if not announced:
                    announced = True
                    print(f"已套用清晰的工作列圖示（螢幕 DPI {dpi}）。")
        except Exception:
            log_error("設定視窗圖示")
            return
        time.sleep(0.8)


def ping_text(port: int) -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=1.5) as r:
            return r.read().decode(errors="replace")
    except Exception:
        return None


def idle_watchdog(server: ThreadingHTTPServer) -> None:
    """沒有黑色視窗時：聊天視窗關掉一段時間、也沒有工作在跑，就自動結束程式。"""
    while True:
        time.sleep(min(15, max(1, IDLE_EXIT_SECONDS // 4)))
        if CURRENT_RUN is None and time.time() - LAST_SEEN > IDLE_EXIT_SECONDS:
            print(f"{datetime.now():%H:%M:%S} 聊天視窗已關閉一段時間，自動結束。")
            server.shutdown()
            return


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if HIDDEN:
        # 沒有黑色視窗：訊息寫到 .data/app.log
        log = open(DATA_DIR / "app.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 啟動（背景模式）=====")
    elif hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    DEFAULT_WORKSPACE.mkdir(parents=True, exist_ok=True)

    server = None
    for port in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        try:
            server = QuietServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            # 連接埠被占用：如果是這一份已經開著的 API大神，就直接打開視窗
            for _ in range(6):
                text = ping_text(port)
                if text == INSTANCE:
                    print("API大神已經在執行中，直接開啟視窗。")
                    open_window(f"http://127.0.0.1:{port}/")
                    time.sleep(1)
                    return
                if text:  # 是別的程式或另一份 API大神，換下一個連接埠
                    break
                time.sleep(0.5)
    if server is None:
        print("找不到可用的連接埠，無法啟動。")
        sys.exit(1)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print("=" * 56)
    print("  API大神 已啟動")
    print(f"  資料夾：{BASE_DIR}")
    print(f"  網址：{url}")
    print("  ※ 關閉這個黑色視窗，程式就會結束。" if not HIDDEN else "  ※ 背景模式：關閉聊天視窗 10 分鐘後自動結束，或按「結束程式」。")
    print("=" * 56)
    if HIDDEN:
        threading.Thread(target=idle_watchdog, args=(server,), daemon=True).start()
    threading.Thread(target=keep_window_icon, daemon=True).start()
    threading.Timer(0.6, open_window, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        run = CURRENT_RUN
        if run:
            run.stop()
        server.server_close()


if __name__ == "__main__":
    main()
