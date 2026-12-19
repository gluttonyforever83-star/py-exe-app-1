#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Локальный ИИ-ассистент для ПК, Android, ADB и Fastboot.

Установка:  pip install customtkinter openai
Запуск:     python app.py
"""

import json
import math
import os
import platform
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import filedialog

try:
    import customtkinter as ctk
    from openai import OpenAI
except ImportError as _e:
    print("Не хватает библиотек: %s\nУстановите:  pip install customtkinter openai" % _e)
    sys.exit(1)

# ───────────────────────────── Константы ─────────────────────────────
if getattr(sys, "frozen", False):  # собранный EXE: данные в профиле пользователя, а не в Program Files
    _base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    APP_DIR = Path(_base) / "AIAssistant"
else:
    APP_DIR = Path(__file__).resolve().parent
try:
    APP_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "actions.log"
TOOLS_DIR = APP_DIR / "platform-tools"
DRIVER_DIR = APP_DIR / "usb_driver"
IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
MAX_STEPS = 15
MAX_OUT = 6000

BG = "#0b0d12"
PANEL = "#12151c"
PANEL2 = "#181c25"
BORDER = "#242a36"
TXT = "#e6e9f0"
MUTE = "#7d8596"
ACC = "#7c8cff"
ACC_D = "#4f5bd5"
GRN = "#4ade80"
YEL = "#fbbf24"
RED = "#f87171"

PROVIDERS = {
    "DeepSeek": ("https://api.deepseek.com", "deepseek-chat"),
    "OpenAI": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "OpenRouter": ("https://openrouter.ai/api/v1", "deepseek/deepseek-chat"),
    "Gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "gemini-2.0-flash"),
    "Локальная (Ollama)": ("http://localhost:11434/v1", "llama3.1"),
    "Другое": (None, None),
}

DEFAULT_CFG = {"api_key": "", "base_url": "https://api.deepseek.com", "model": "", "verified": False, "no_ai": False}

WARNING_SHORT = "Вы действуете на свой риск: возможна потеря данных и «кирпич». Не прошивайте основной телефон."
DNG = "#7f1d1d"

WARNING_TEXT = (
    "ВНИМАНИЕ! Вы должны подтвердить согласие на то, чтобы ИИ управлял вашим ПК и файлами, "
    "но вы соглашаетесь на то, что ни разработчик, ни искусственный интеллект не будет отвечать "
    "за потерю файлов или риск окирпичить ваш телефон при прошивке "
    "(также не советуется прошивать основной телефон)."
)

DANGEROUS = re.compile(
    r"\bfastboot\b.*\b(flash|erase|format|flashing|oem|set_active|boot\s+\S+\.img)\b"
    r"|\badb\b.*\b(uninstall|wipe|sideload|rm)\b"
    r"|\brm\s+-[a-z]*r|\bdel\b\s+/[sfq]|\brmdir\b\s+/s|\bformat\b|\bdiskpart\b|\bmkfs"
    r"|\bdd\s+if=|\bshutdown\b|Remove-Item.*-Recurse|\breg\s+delete",
    re.I | re.S,
)


# ───────────────────────────── Утилиты ─────────────────────────────
def load_cfg():
    cfg = dict(DEFAULT_CFG)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text("utf-8")))
    except Exception:
        pass
    return cfg


def save_cfg(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass


def log_action(text):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


def decode(b):
    if not b:
        return ""
    for enc in ("utf-8", "cp866" if IS_WIN else "latin-1"):
        try:
            return b.decode(enc)
        except Exception:
            pass
    return b.decode("utf-8", "replace")


def clip(s, n=MAX_OUT):
    s = s.strip()
    if len(s) <= n:
        return s
    return s[: n // 2] + "\n…[вывод обрезан]…\n" + s[-n // 2:]


def add_tools_to_path():
    if TOOLS_DIR.exists():
        p = os.environ.get("PATH", "")
        if str(TOOLS_DIR) not in p.split(os.pathsep):
            os.environ["PATH"] = str(TOOLS_DIR) + os.pathsep + p


def find_tool(name):
    exe = name + (".exe" if IS_WIN else "")
    local = TOOLS_DIR / exe
    if local.exists():
        return str(local)
    return shutil.which(name)


def run_cmd(cmd, timeout=60, cwd=None):
    """cmd: str (через shell) или list. Возвращает (код, вывод)."""
    try:
        p = subprocess.run(
            cmd, shell=isinstance(cmd, str), capture_output=True, timeout=timeout, cwd=cwd,
            stdin=subprocess.DEVNULL, creationflags=NOWIN, env=os.environ.copy(),
        )
        return p.returncode, clip(decode(p.stdout) + decode(p.stderr))
    except subprocess.TimeoutExpired as e:
        out = decode(e.stdout or b"") + decode(e.stderr or b"")
        return -1, clip(out) + "\n[таймаут %s c]" % timeout
    except FileNotFoundError:
        return 127, "Команда или программа не найдена."
    except Exception as e:
        return -1, "Ошибка запуска: %s" % e


def run_admin(cmd, timeout=300):
    """Запуск команды с правами администратора (UAC / pkexec / osascript)."""
    system = platform.system()
    if system == "Windows":
        tmp = Path(tempfile.mkdtemp(prefix="adm_"))
        bat, out, code = tmp / "run.bat", tmp / "out.txt", tmp / "code.txt"
        bat.write_text(
            '@echo off\r\nchcp 65001 >nul\r\n(\r\n%s\r\n) > "%s" 2>&1\r\necho %%errorlevel%% > "%s"\r\n'
            % (cmd, out, code), "utf-8")
        ps = "Start-Process -FilePath '%s' -Verb RunAs -Wait -WindowStyle Hidden" % str(bat).replace("'", "''")
        rc, o = run_cmd(["powershell", "-NoProfile", "-Command", ps], timeout)
        try:
            if rc != 0 or not code.exists():
                return -1, "Запуск с правами администратора отменён или не удался.\n" + o
            res = decode(out.read_bytes()) if out.exists() else ""
            c = int((decode(code.read_bytes()).strip() or "-1"))
            return c, clip(res)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if system == "Darwin":
        esc = cmd.replace("\\", "\\\\").replace('"', '\\"')
        return run_cmd(["osascript", "-e", 'do shell script "%s" with administrator privileges' % esc], timeout)
    return run_cmd(["pkexec", "sh", "-c", cmd], timeout)


def download(url, dest, log):
    if not url.startswith("https://dl.google.com/"):
        raise ValueError("Разрешены загрузки только с официального dl.google.com")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, -1
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                pct = int(done * 100 / total) // 20 * 20
                if pct != last:
                    last = pct
                    log("Скачано %d%% (%.1f МБ)" % (int(done * 100 / total), done / 1048576))


def safe_extract(zf, target):
    base = Path(target).resolve()
    for n in zf.namelist():
        if not str((base / n).resolve()).startswith(str(base)):
            raise ValueError("Небезопасный путь в архиве: %s" % n)
    zf.extractall(base)


def install_platform_tools(log):
    key = {"Windows": "windows", "Linux": "linux", "Darwin": "darwin"}.get(platform.system())
    if not key:
        return False, "Эта ОС не поддерживается."
    url = "https://dl.google.com/android/repository/platform-tools-latest-%s.zip" % key
    tmp = Path(tempfile.mkdtemp(prefix="pt_"))
    zp = tmp / "pt.zip"
    try:
        log("Скачиваю platform-tools с dl.google.com…")
        download(url, zp, log)
        if not zipfile.is_zipfile(zp):
            return False, "Скачанный файл не является ZIP-архивом (возможно, сбой сети)."
        with zipfile.ZipFile(zp) as z:
            if z.testzip():
                return False, "Архив повреждён, попробуйте ещё раз."
            old = find_tool("adb")
            if old and TOOLS_DIR.exists():
                run_cmd([old, "kill-server"], 10)
            if TOOLS_DIR.exists():
                shutil.rmtree(TOOLS_DIR, ignore_errors=True)
            log("Распаковываю…")
            safe_extract(z, APP_DIR)
        if not IS_WIN:
            for p in TOOLS_DIR.iterdir():
                try:
                    p.chmod(0o755)
                except Exception:
                    pass
        add_tools_to_path()
        adb = find_tool("adb")
        _, o = run_cmd([adb, "version"], 15) if adb else (0, "")
        return True, "platform-tools установлены в %s\n%s" % (TOOLS_DIR, o)
    except urllib.error.URLError as e:
        return False, "Ошибка сети при скачивании: %s" % e
    except Exception as e:
        return False, "Ошибка установки: %s" % e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def get_usb_driver(log):
    """Скачивает официальный Google USB Driver, возвращает (ok, путь_к_inf | сообщение)."""
    url = "https://dl.google.com/android/repository/latest_usb_driver_windows.zip"
    tmp = Path(tempfile.mkdtemp(prefix="drv_"))
    zp = tmp / "drv.zip"
    try:
        log("Скачиваю Google USB Driver…")
        download(url, zp, log)
        if not zipfile.is_zipfile(zp):
            return False, "Скачанный файл не является ZIP-архивом."
        if DRIVER_DIR.exists():
            shutil.rmtree(DRIVER_DIR, ignore_errors=True)
        with zipfile.ZipFile(zp) as z:
            safe_extract(z, DRIVER_DIR)
        inf = next(DRIVER_DIR.rglob("android_winusb.inf"), None)
        if not inf:
            return False, "В архиве не найден android_winusb.inf."
        return True, str(inf)
    except urllib.error.URLError as e:
        return False, "Ошибка сети при скачивании: %s" % e
    except Exception as e:
        return False, "Ошибка: %s" % e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


ADB_STATES = {"device", "unauthorized", "offline", "recovery", "sideload", "bootloader", "no", "authorizing"}


def get_state():
    adb, fb = find_tool("adb"), find_tool("fastboot")
    st = {"adb": bool(adb), "fastboot": bool(fb), "mode": None, "detail": "Устройств нет", "level": "none"}
    if adb:
        _, o = run_cmd([adb, "devices"], 8)
        for line in o.splitlines():
            p = line.split()
            if len(p) >= 2 and p[1] in ADB_STATES:
                st["mode"] = "ADB"
                if p[1] == "device":
                    st["detail"], st["level"] = "%s · на связи" % p[0], "ok"
                elif p[1] == "unauthorized":
                    st["detail"], st["level"] = "%s · разрешите отладку на телефоне" % p[0], "warn"
                else:
                    st["detail"], st["level"] = "%s · %s" % (p[0], p[1]), "warn"
                return st
    if fb:
        _, o = run_cmd([fb, "devices"], 8)
        for line in o.splitlines():
            p = line.split()
            if len(p) >= 2 and p[-1].startswith("fastboot"):
                st.update(mode="Fastboot", detail="%s · fastboot" % p[0], level="ok")
                return st
    return st


def diagnose():
    out, problems = [], []
    adb, fb = find_tool("adb"), find_tool("fastboot")
    out.append("ОС: %s" % platform.platform())
    out.append("adb: %s" % (adb or "НЕ НАЙДЕН"))
    out.append("fastboot: %s" % (fb or "НЕ НАЙДЕН"))
    if not adb or not fb:
        problems.append("Не установлены platform-tools (adb/fastboot).")
    if adb:
        _, o = run_cmd([adb, "version"], 10)
        out.append("\n$ adb version\n" + o)
        _, o = run_cmd([adb, "devices", "-l"], 15)
        out.append("\n$ adb devices -l\n" + o)
        if "unauthorized" in o:
            problems.append("Телефон виден как unauthorized: подтвердите RSA-ключ на экране телефона.")
        if "offline" in o:
            problems.append("Телефон offline: переподключите кабель, перезапустите adb (adb kill-server).")
        if not any(len(l.split()) >= 2 and l.split()[1] in ADB_STATES for l in o.splitlines()):
            problems.append("ADB не видит устройств: включите «Отладку по USB», проверьте кабель/порт и драйвер.")
    if fb:
        _, o = run_cmd([fb, "devices"], 15)
        out.append("\n$ fastboot devices\n" + (o or "(пусто)"))
    if IS_WIN:
        ps = ("Get-PnpDevice -PresentOnly | Where-Object { $_.FriendlyName -match "
              "'ADB|Android|Fastboot|Bootloader|Composite|MTP|Qualcomm|MediaTek|Samsung|Xiaomi|Google|Preloader|QDLoader' "
              "-or $_.Status -eq 'Error' } | Select-Object Status,Class,FriendlyName | "
              "Format-Table -AutoSize | Out-String -Width 200")
        _, o = run_cmd(["powershell", "-NoProfile", "-Command", ps], 40)
        out.append("\n$ Get-PnpDevice (USB / Android / устройства с ошибками)\n" + (o or "(ничего не найдено)"))
        if re.search(r"\bError\b", o):
            problems.append("Есть устройства со статусом Error в диспетчере устройств — вероятно, нет драйвера.")
    elif platform.system() == "Linux":
        _, o = run_cmd("lsusb", 10)
        out.append("\n$ lsusb\n" + o)
    out.append("\nВЫВОДЫ:\n" + ("\n".join("• " + p for p in problems) if problems else "• Явных проблем не обнаружено."))
    return "\n".join(out)


def explain(e):
    n, s = type(e).__name__, str(e)
    human = {
        "AuthenticationError": "Неверный API-ключ или нет доступа (401).",
        "PermissionDeniedError": "Доступ запрещён (403): проверьте права ключа и регион.",
        "NotFoundError": "Модель или адрес не найдены (404). Проверьте Model Name и Base URL.",
        "RateLimitError": "Превышен лимит запросов или недостаточно средств на счёте (429).",
        "APIConnectionError": "Не удалось подключиться к серверу. Проверьте Base URL и интернет.",
        "APITimeoutError": "Сервер не ответил вовремя. Попробуйте ещё раз.",
        "BadRequestError": "Сервер отклонил запрос (400). Возможно, неверное имя модели.",
        "InternalServerError": "Ошибка на стороне провайдера (5xx). Попробуйте позже.",
    }.get(n, "Ошибка: %s" % n)
    return "%s\n\nДетали: %s" % (human, s[:400])


def find_working_model(client, url, saved, messages, max_tokens=300, skip=()):
    """Подбирает рабочую модель автоматически. Возвращает (модель, ответ, ошибка)."""
    ids = []
    try:
        ids = [m.id for m in client.models.list().data]
    except Exception:
        pass
    ids = [i.split("/", 1)[1] if i.startswith("models/") else i for i in ids]
    u = url.lower()
    hints = [v for k, v in (("deepseek", "deepseek-chat"), ("openai.com", "gpt-4o-mini"),
                            ("openrouter", "deepseek/deepseek-chat"),
                            ("generativelanguage", "gemini-2.0-flash")) if k in u]
    hints = [h for h in hints if not ids or h in ids]
    bad = re.compile(r"embed|whisper|tts|dall|image|moderation|audio|realtime|rerank|transcribe|guard", re.I)
    cands = []
    for m in [saved] + hints + [i for i in ids if not bad.search(i)][:8]:
        if m and m not in cands and m not in skip:
            cands.append(m)
    last = None
    for m in cands[:8]:
        try:
            r = client.chat.completions.create(model=m, messages=messages, max_tokens=max_tokens)
            return m, (r.choices[0].message.content or "").strip(), None
        except Exception as e:
            last = e
            if type(e).__name__ not in ("BadRequestError", "NotFoundError", "UnprocessableEntityError"):
                return None, "", e
    return None, "", last or RuntimeError("Не удалось подобрать модель: сервер не вернул список моделей.")



BOOTLOADER_BRANDS = {
    "Xiaomi / Redmi / POCO": {
        "url": "https://www.miui.com/unlock/",
        "wait": "После подачи заявки обычно нужно ждать от нескольких часов до нескольких дней — срок показывает сайт/приложение Mi Unlock Status.",
        "steps": [
            "Зайдите на miui.com/unlock, войдите в Mi Account, привяжите его к телефону (Настройки → Доп. настройки → Для разработчиков → Разблокировка OEM, затем Mi Unlock Status → привязать аккаунт).",
            "Скачайте официальное приложение Mi Unlock Tool на ПК с miui.com/unlock.",
            "Подайте заявку на разблокировку через приложение. Если дадут срок ожидания — программа поставит напоминание на момент, когда можно будет нажать «Разблокировать» ещё раз.",
            "В указанное время подключите телефон (режим Fastboot) и нажмите «Unlock» в Mi Unlock Tool.",
        ],
        "midnight_beijing": True,
    },
    "Samsung": {
        "url": "https://developer.samsung.com/mobile/unlock-bootloader.html",
        "wait": "Обычно ожидания нет, но разблокировка через OEM unlock недоступна в некоторых регионах/операторских версиях.",
        "steps": [
            "Настройки → Для разработчиков → включите OEM unlock и USB-отладку.",
            "Перезагрузите в Download Mode (обычно Vol- + Vol+ при подключении к ПК).",
            "Разблокировка стирает данные и может отключить Knox навсегда — сохраните резервную копию.",
            "Подтвердите разблокировку на экране телефона клавишей громкости.",
        ],
        "midnight_beijing": False,
    },
    "Google Pixel": {
        "url": "https://developers.google.com/android/images",
        "wait": "Ожидания нет.",
        "steps": [
            "Настройки → Для разработчиков → включите OEM unlock и USB-отладку.",
            "adb reboot bootloader, затем fastboot flashing unlock.",
            "Подтвердите на экране телефона кнопками громкости и питания.",
        ],
        "midnight_beijing": False,
    },
    "Другой / не знаю бренд": {
        "url": "https://www.google.com/search?q=как+разблокировать+загрузчик+bootloader+unlock+official",
        "wait": "Срок ожидания зависит от производителя — уточните на его официальном сайте поддержки.",
        "steps": [
            "Найдите официальный сайт поддержки/разработчика вашего производителя.",
            "Включите в разработческих настройках «OEM unlock» и USB-отладку.",
            "Следуйте официальной инструкции производителя для разблокировки через fastboot.",
        ],
        "midnight_beijing": False,
    },
}


def next_beijing_midnight():
    """Следующая полночь по Пекину (UTC+8) в локальном времени этого ПК."""
    beijing = timezone(timedelta(hours=8))
    now_b = datetime.now(beijing)
    target_b = (now_b + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if now_b.hour == 0 and now_b.minute == 0:
        target_b = now_b.replace(second=0, microsecond=0)
    return target_b.astimezone()


def _tool(name, desc, props=None, req=None):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props or {}, "required": req or []}}}


TOOLS = [
    _tool("run_command", "Выполнить консольную команду на ПК пользователя (cmd/PowerShell на Windows, sh на Linux/macOS). "
          "Возвращает код возврата и вывод. admin=true — только если реально нужны права администратора.",
          {"command": {"type": "string"}, "timeout": {"type": "integer", "description": "секунды, по умолчанию 60"},
           "admin": {"type": "boolean"}, "cwd": {"type": "string"}}, ["command"]),
    _tool("read_file", "Прочитать текстовый файл.", {"path": {"type": "string"}, "max_chars": {"type": "integer"}}, ["path"]),
    _tool("write_file", "Записать текстовый файл (перезапись или добавление).",
          {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, ["path", "content"]),
    _tool("list_dir", "Показать содержимое папки.", {"path": {"type": "string"}}, ["path"]),
    _tool("diagnose_phone", "Диагностика окружения: наличие adb/fastboot, adb devices, fastboot devices, драйверы USB."),
    _tool("install_platform_tools", "Скачать официальные Android platform-tools (adb/fastboot) с dl.google.com и подключить их."),
    _tool("install_usb_driver", "Windows: скачать официальный Google USB Driver и установить через pnputil (нужны права администратора). "
          "Подходит для Google/Pixel и многих устройств; для Xiaomi/Samsung/MTK/Qualcomm EDL нужны драйверы производителя."),
]


# ───────────────────────────── Модальное окно ─────────────────────────────
class Modal(ctk.CTkToplevel):
    def __init__(self, parent, title, text, ok_text="Подтверждаю", cancel_text="Отмена", danger=False):
        super().__init__(parent)
        self.result = False
        self.title(title)
        self.configure(fg_color=PANEL)
        self.resizable(False, False)
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        head = ctk.CTkLabel(self, text="⚠  " + title, font=ctk.CTkFont(size=16, weight="bold"),
                            text_color=RED if danger else YEL, anchor="w")
        head.pack(fill="x", padx=24, pady=(22, 8))
        ctk.CTkLabel(self, text=text, wraplength=480, justify="left", anchor="w", text_color=TXT,
                     font=ctk.CTkFont(size=13)).pack(fill="x", padx=24, pady=(0, 18))
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=(0, 22))
        ctk.CTkButton(row, text=cancel_text, width=130, fg_color=PANEL2, hover_color=BORDER,
                      command=self._cancel).pack(side="right", padx=(10, 0))
        ctk.CTkButton(row, text=ok_text, width=150, fg_color="#c0392b" if danger else ACC_D,
                      hover_color="#e74c3c" if danger else ACC, command=self._ok).pack(side="right")
        self.update_idletasks()
        w, h = max(self.winfo_reqwidth(), 540), self.winfo_reqheight()
        try:
            x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
            y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
        except Exception:
            x, y = 200, 200
        self.geometry("%dx%d+%d+%d" % (w, h, max(x, 0), max(y, 0)))
        self.after(80, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            pass

    def _ok(self):
        self.result = True
        self.destroy()

    def _cancel(self):
        self.result = False
        self.destroy()

    def show(self):
        self.wait_window(self)
        return self.result


# ───────────────────────────── Приложение ─────────────────────────────

class BootloaderWizard(ctk.CTkToplevel):
    """Пошаговое окно разблокировки загрузчика: бренд → шаги → чеклист → напоминание."""
    def __init__(self, parent):
        super().__init__(parent)
        self.parent = parent
        self.title("Разблокировка загрузчика")
        self.configure(fg_color=PANEL)
        self.geometry("560x620")
        self.minsize(520, 560)
        self.transient(parent)
        self.reminder_dt = None
        self.reminder_url = None
        self._build_brand_screen()
        self.after(80, lambda: (self.grab_set(), self.focus_force()))

    def _clear(self):
        for w in self.winfo_children():
            w.destroy()

    def _header(self, title):
        ctk.CTkLabel(self, text=title, font=ctk.CTkFont(size=17, weight="bold"), text_color=TXT,
                     anchor="w").pack(fill="x", padx=22, pady=(20, 10))

    def _build_brand_screen(self):
        self._clear()
        self._header("Какой у вас телефон?")
        for brand in BOOTLOADER_BRANDS:
            ctk.CTkButton(self, text=brand, height=40, corner_radius=10, fg_color=PANEL2, hover_color=BORDER,
                          font=self.master.f_ui, text_color=TXT, anchor="w",
                          command=lambda b=brand: self._build_steps_screen(b)).pack(fill="x", padx=22, pady=5)
        ctk.CTkButton(self, text="Отмена", height=32, fg_color="transparent", hover_color=PANEL2, text_color=MUTE,
                      command=self.destroy).pack(pady=(14, 18))

    def _build_steps_screen(self, brand):
        self._clear()
        info = BOOTLOADER_BRANDS[brand]
        self._header(brand)
        box = ctk.CTkScrollableFrame(self, fg_color=PANEL2, corner_radius=12)
        box.pack(fill="both", expand=True, padx=22, pady=(0, 10))
        ctk.CTkLabel(box, text="⏱ Срок ожидания", font=self.master.f_bold, text_color=YEL, anchor="w").pack(fill="x", padx=12, pady=(10, 2))
        ctk.CTkLabel(box, text=info["wait"], wraplength=460, justify="left", text_color=TXT, anchor="w",
                     font=self.master.f_ui).pack(fill="x", padx=12, pady=(0, 10))
        ctk.CTkLabel(box, text="📋 Шаги (официальный способ)", font=self.master.f_bold, text_color=ACC, anchor="w").pack(fill="x", padx=12, pady=(4, 2))
        for i, step in enumerate(info["steps"], 1):
            ctk.CTkLabel(box, text="%d. %s" % (i, step), wraplength=460, justify="left", text_color=TXT, anchor="w",
                         font=self.master.f_ui).pack(fill="x", padx=12, pady=4)
        ctk.CTkLabel(box, text="⚠ Перед разблокировкой", font=self.master.f_bold, text_color=RED, anchor="w").pack(fill="x", padx=12, pady=(10, 2))
        for chk in ("Сделайте резервную копию — разблокировка СОТРЁТ все данные на телефоне.",
                   "Зарядите телефон минимум до 50%.",
                   "Основной телефон разблокировать не советуется."):
            ctk.CTkLabel(box, text="• " + chk, wraplength=460, justify="left", text_color=TXT, anchor="w",
                         font=self.master.f_small).pack(fill="x", padx=12, pady=2)
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(0, 10))
        ctk.CTkButton(row, text="🌐 Открыть официальный сайт", height=36, corner_radius=10, fg_color=ACC_D,
                      hover_color=ACC, font=self.master.f_bold,
                      command=lambda: webbrowser.open(info["url"])).pack(fill="x")
        if info.get("midnight_beijing"):
            when = next_beijing_midnight()
            ctk.CTkButton(self, text="⏰ Поставить напоминание на 00:00 по Пекину (%s по вашему времени)" %
                         when.strftime("%d.%m %H:%M"), height=40, corner_radius=10, fg_color=PANEL2,
                         hover_color=BORDER, font=self.master.f_ui, text_color=TXT, wraplength=500,
                         command=lambda: self._set_reminder(when, info["url"])).pack(fill="x", padx=22, pady=(0, 6))
        btnrow = ctk.CTkFrame(self, fg_color="transparent")
        btnrow.pack(fill="x", padx=22, pady=(0, 18))
        ctk.CTkButton(btnrow, text="Назад", width=90, height=32, fg_color=PANEL2, hover_color=BORDER,
                      command=self._build_brand_screen).pack(side="left")
        ctk.CTkButton(btnrow, text="Закрыть", width=90, height=32, fg_color="transparent", hover_color=PANEL2,
                      text_color=MUTE, command=self.destroy).pack(side="right")

    def _set_reminder(self, when, url):
        self.reminder_dt, self.reminder_url = when, url
        delay_ms = max(1000, int((when - datetime.now().astimezone()).total_seconds() * 1000))
        self.parent.after(delay_ms, lambda: self._fire(url))
        self.parent.add_msg("sys", "Напоминание поставлено на %s — в этот момент сам открою нужный сайт." %
                            when.strftime("%d.%m.%Y %H:%M"))
        log_action("Напоминание о разблокировке загрузчика на %s" % when.isoformat())
        self.destroy()

    def _fire(self, url):
        try:
            self.parent.deiconify()
            self.parent.lift()
        except Exception:
            pass
        Modal(self.parent, "Пора!", "Наступило время, когда можно подавать заявку/нажимать разблокировку. "
             "Сейчас открою официальный сайт — дальше действуйте по шагам.", "Ок", "Закрыть").show()
        webbrowser.open(url)
        self.parent.add_msg("sys", "⏰ Время пришло — открыл официальный сайт для разблокировки.")


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title("AI Assistant · PC / Android / ADB / Fastboot")
        self.geometry("1120x740")
        self.minsize(980, 620)
        self.configure(fg_color=BG)
        ui_font = "Segoe UI" if IS_WIN else ("SF Pro Text" if sys.platform == "darwin" else "DejaVu Sans")
        mono = "Consolas" if IS_WIN else ("Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono")
        self.f_ui = ctk.CTkFont(family=ui_font, size=13)
        self.f_bold = ctk.CTkFont(family=ui_font, size=13, weight="bold")
        self.f_small = ctk.CTkFont(family=ui_font, size=11)
        self.f_title = ctk.CTkFont(family=ui_font, size=22, weight="bold")
        self.f_mono = ctk.CTkFont(family=mono, size=12)
        self.f_mono_b = ctk.CTkFont(family=mono, size=12, weight="bold")

        self.cfg = load_cfg()
        self.client = None
        self.history = []
        self.control = False
        self.use_tools = True
        self.busy = False
        self.stop = False
        self._redetected = False
        self.fl_busy = False
        self.fl_proc = None
        self.q = queue.Queue()
        self.st = {}

        add_tools_to_path()
        self._build_setup()
        self._build_main()
        if self.cfg.get("api_key") and self.cfg.get("verified"):
            self.client = self._make_client(self.cfg)
            self._show_main()
            self.add_msg("sys", "Готов к работе · %s" % self.cfg["base_url"])
        elif self.cfg.get("no_ai"):
            self._show_main()
            self.add_msg("sys", "Режим без ИИ. Откройте вкладку «Прошивка» или подключите API в «Настройках API».")
        else:
            self._show_setup()

        self.after(60, self._pump)
        threading.Thread(target=self._status_loop, daemon=True).start()

    # ── общие хелперы ──
    def ui(self, *a):
        self.q.put(a)

    def _make_client(self, cfg):
        return OpenAI(api_key=cfg["api_key"], base_url=cfg["base_url"], timeout=90)

    def confirm(self, title, text, danger=False):
        ev, box = threading.Event(), {"ok": False}
        self.q.put(("confirm", title, text, danger, box, ev))
        ev.wait()
        return box["ok"]

    # ── экран настройки ──
    def _build_setup(self):
        self.setup = ctk.CTkFrame(self, fg_color=BG)
        card = ctk.CTkFrame(self.setup, fg_color=PANEL, corner_radius=18, border_width=1, border_color=BORDER, width=480)
        card.place(relx=0.5, rely=0.5, anchor="center")
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(padx=34, pady=30)
        ctk.CTkLabel(inner, text="◆ AI Assistant", font=self.f_title, text_color=TXT, anchor="w").pack(fill="x")
        ctk.CTkLabel(inner, text="Подключите любую OpenAI-совместимую модель", font=self.f_ui,
                     text_color=MUTE, anchor="w").pack(fill="x", pady=(2, 18))

        ctk.CTkLabel(inner, text="Провайдер (быстрый выбор)", font=self.f_small, text_color=MUTE, anchor="w").pack(fill="x")
        self.prov = ctk.CTkOptionMenu(inner, values=list(PROVIDERS), command=self._on_provider, width=400,
                                      fg_color=PANEL2, button_color=BORDER, button_hover_color=ACC_D, corner_radius=10)
        self.prov.pack(fill="x", pady=(3, 12))

        ctk.CTkLabel(inner, text="API Key *", font=self.f_small, text_color=MUTE, anchor="w").pack(fill="x")
        self.e_key = ctk.CTkEntry(inner, show="•", width=400, height=38, corner_radius=10, fg_color=PANEL2, border_color=BORDER)
        self.e_key.pack(fill="x", pady=(3, 12))
        ctk.CTkLabel(inner, text="Base URL", font=self.f_small, text_color=MUTE, anchor="w").pack(fill="x")
        self.e_url = ctk.CTkEntry(inner, width=400, height=38, corner_radius=10, fg_color=PANEL2, border_color=BORDER)
        self.e_url.pack(fill="x", pady=(3, 12))
        ctk.CTkLabel(inner, text="Модель подбирается автоматически.", font=self.f_small, text_color=MUTE,
                     anchor="w").pack(fill="x", pady=(0, 4))

        self.setup_err = ctk.CTkLabel(inner, text="", text_color=RED, wraplength=400, justify="left", anchor="w", font=self.f_small)
        self.setup_err.pack(fill="x", pady=(4, 4))
        self.btn_save = ctk.CTkButton(inner, text="Сохранить и проверить", height=40, corner_radius=10,
                                      fg_color=ACC_D, hover_color=ACC, font=self.f_bold, command=self._on_save)
        self.btn_save.pack(fill="x", pady=(4, 0))
        self.btn_skip = ctk.CTkButton(inner, text="Продолжить без ИИ (ручная прошивка)", height=36, corner_radius=10,
                                      fg_color=PANEL2, hover_color=BORDER, font=self.f_ui, command=self._on_skip)
        self.btn_skip.pack(fill="x", pady=(8, 0))
        self.btn_back = ctk.CTkButton(inner, text="Назад", height=32, fg_color="transparent", hover_color=PANEL2,
                                      text_color=MUTE, command=self._show_main)
        self.btn_back_visible = False

    def _on_provider(self, name):
        url = PROVIDERS[name][0]
        if url:
            self.e_url.delete(0, "end"); self.e_url.insert(0, url)

    def _show_setup(self):
        self.main.pack_forget()
        self.setup.pack(fill="both", expand=True)
        for e, v in ((self.e_key, self.cfg.get("api_key", "")), (self.e_url, self.cfg.get("base_url", ""))):
            e.delete(0, "end"); e.insert(0, v)
        self.setup_err.configure(text="")
        if (self.cfg.get("verified") or self.cfg.get("no_ai")) and not self.btn_back_visible:
            self.btn_back.pack(fill="x", pady=(8, 0)); self.btn_back_visible = True

    def _on_save(self):
        key, url = self.e_key.get().strip(), self.e_url.get().strip()
        if not key:
            self.setup_err.configure(text="Введите API Key."); return
        if not url.startswith(("http://", "https://")):
            self.setup_err.configure(text="Base URL должен начинаться с http:// или https://"); return
        self.cfg.update(api_key=key, base_url=url.rstrip("/") if "generativelanguage" not in url else url,
                        verified=False)
        save_cfg(self.cfg)
        self.setup_err.configure(text="", text_color=MUTE)
        self.setup_err.configure(text="Проверяю подключение…")
        self.btn_save.configure(state="disabled", text="Проверка…")
        threading.Thread(target=self._test_api, args=(dict(self.cfg),), daemon=True).start()

    def _test_api(self, cfg):
        try:
            client = self._make_client(cfg)
            msgs = [{"role": "system", "content": "Ты — локальный ИИ-ассистент по ПК, Android, ADB и Fastboot."},
                    {"role": "user", "content": "Это тестовый запрос. Ответь коротким приветствием (1–2 предложения): "
                                                "API подключён корректно и ты готов к работе."}]
            model, text, err = find_working_model(client, cfg["base_url"], cfg.get("model", ""), msgs, 300)
            if err or not model:
                self.ui("setup_err", explain(err))
                return
            self.ui("setup_ok", client, text or "API подключён корректно. Я готов к работе!", model)
        except Exception as e:
            self.ui("setup_err", explain(e))

    def _on_skip(self):
        self.cfg.update(no_ai=True, verified=False)
        save_cfg(self.cfg)
        self.client = None
        self._show_main()
        self.add_msg("sys", "Режим без ИИ: используйте вкладку «Прошивка». Подключить ИИ можно позже в «Настройках API».")

    # ── главный экран ──
    def _build_main(self):
        self.main = ctk.CTkFrame(self, fg_color=BG)
        self.main.grid_columnconfigure(1, weight=1)
        self.main.grid_rowconfigure(0, weight=1)

        side = ctk.CTkFrame(self.main, fg_color=PANEL, corner_radius=0, width=270)
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_propagate(False)
        ctk.CTkLabel(side, text="◆ AI Assistant", font=ctk.CTkFont(size=18, weight="bold"), text_color=TXT,
                     anchor="w").pack(fill="x", padx=20, pady=(22, 2))
        ctk.CTkLabel(side, text="PC · Android · ADB · Fastboot", font=self.f_small, text_color=MUTE,
                     anchor="w").pack(fill="x", padx=20, pady=(0, 16))

        card = ctk.CTkFrame(side, fg_color=PANEL2, corner_radius=14, border_width=1, border_color=BORDER)
        card.pack(fill="x", padx=14)
        self.rows = {}
        for key, title in (("agent", "Агент"), ("phone", "Телефон"), ("mode", "Режим"),
                           ("adb", "ADB"), ("fastboot", "Fastboot"), ("control", "Управление ПК")):
            r = ctk.CTkFrame(card, fg_color="transparent")
            r.pack(fill="x", padx=12, pady=(8 if key == "agent" else 3, 8 if key == "control" else 3))
            dot = ctk.CTkLabel(r, text="●", width=14, text_color=MUTE, font=self.f_small)
            dot.pack(side="left")
            ctk.CTkLabel(r, text=title, width=88, anchor="w", text_color=MUTE, font=self.f_small).pack(side="left", padx=(4, 0))
            val = ctk.CTkLabel(r, text="—", anchor="w", text_color=TXT, font=self.f_small, wraplength=100, justify="left")
            val.pack(side="left", fill="x", expand=True)
            self.rows[key] = (dot, val)
        self.set_row("agent", "Ожидает", GRN)
        self.set_row("control", "выключено", MUTE)

        self.sw = ctk.CTkSwitch(side, text="Дать ИИ управление ПК", font=self.f_bold, progress_color=ACC_D,
                                command=self._toggle_control)
        self.sw.pack(anchor="w", padx=20, pady=(18, 8))

        def sbtn(text, cmd, color=PANEL2):
            b = ctk.CTkButton(side, text=text, command=cmd, height=36, corner_radius=10, fg_color=color,
                              hover_color=BORDER, anchor="w", font=self.f_ui, text_color=TXT)
            b.pack(fill="x", padx=14, pady=3)
            return b
        sbtn("🔍  Диагностика телефона", self.do_diag)
        sbtn("🔓  Разблокировать загрузчик", self.open_bootloader_wizard)
        sbtn("⬇  Скачать platform-tools", lambda: self._install_worker_start("pt"))
        self.btn_drv = sbtn("🧩  Драйвер USB (Windows)", lambda: self._install_worker_start("drv"))
        if not IS_WIN:
            self.btn_drv.configure(state="disabled")
        ctk.CTkFrame(side, fg_color="transparent").pack(fill="both", expand=True)
        sbtn("⚙  Настройки API", self._show_setup)
        sbtn("🧹  Очистить чат", self.clear_chat)
        ctk.CTkLabel(side, text="Журнал действий: actions.log", font=self.f_small, text_color=MUTE).pack(pady=(6, 14))

        right = ctk.CTkFrame(self.main, fg_color=BG)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(0, weight=1)
        right.grid_columnconfigure(0, weight=1)
        tabs = ctk.CTkTabview(right, fg_color=BG, corner_radius=14, segmented_button_fg_color=PANEL,
                              segmented_button_selected_color=ACC_D, segmented_button_selected_hover_color=ACC,
                              segmented_button_unselected_color=PANEL, segmented_button_unselected_hover_color=PANEL2)
        tabs.grid(row=0, column=0, sticky="nsew", padx=12, pady=(10, 4))
        self.tabs = tabs
        chat_tab = tabs.add("💬  Чат ИИ")
        flash_tab = tabs.add("🛠  Прошивка")
        chat_tab.grid_rowconfigure(1, weight=1)
        chat_tab.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(chat_tab, fg_color="transparent", height=24)
        top.grid(row=0, column=0, sticky="ew", padx=10, pady=(4, 0))
        self.top_status = ctk.CTkLabel(top, text="", font=self.f_small, text_color=MUTE)
        self.top_status.pack(side="right")

        self.chat = ctk.CTkScrollableFrame(chat_tab, fg_color=BG, corner_radius=0)
        self.chat.grid(row=1, column=0, sticky="nsew", padx=(2, 2), pady=4)

        bar = ctk.CTkFrame(chat_tab, fg_color=PANEL, corner_radius=16, border_width=1, border_color=BORDER)
        bar.grid(row=2, column=0, sticky="ew", padx=10, pady=(4, 8))
        bar.grid_columnconfigure(0, weight=1)
        self.entry = ctk.CTkTextbox(bar, height=64, fg_color="transparent", font=self.f_ui, text_color=TXT, wrap="word")
        self.entry.grid(row=0, column=0, sticky="ew", padx=(12, 4), pady=8)
        self.entry.bind("<Return>", self.on_send)
        self.entry.bind("<Shift-Return>", lambda e: None)
        btns = ctk.CTkFrame(bar, fg_color="transparent")
        btns.grid(row=0, column=1, padx=(0, 10), pady=8)
        self.btn_send = ctk.CTkButton(btns, text="Отправить", width=100, height=34, corner_radius=10,
                                      fg_color=ACC_D, hover_color=ACC, font=self.f_bold, command=self.on_send)
        self.btn_send.pack()
        self.btn_stop = ctk.CTkButton(btns, text="Стоп", width=100, height=28, corner_radius=10, fg_color="#7f1d1d",
                                      hover_color="#b91c1c", command=self._on_stop)
        self._build_flash(flash_tab)

    def _show_main(self):
        self.setup.pack_forget()
        self.main.pack(fill="both", expand=True)

    def set_row(self, key, text, color):
        dot, val = self.rows[key]
        dot.configure(text_color=color)
        val.configure(text=text)

    def _toggle_control(self):
        if self.sw.get():
            ok = Modal(self, "Подтверждение", WARNING_TEXT, "Подтверждаю", "Отмена", danger=True).show()
            if ok:
                self.control = True
                self.set_row("control", "ВКЛЮЧЕНО", RED)
                self.add_msg("sys", "ИИ получил доступ к командам и файлам. Опасные действия дополнительно требуют подтверждения.")
                log_action("Управление ПК: включено пользователем")
            else:
                self.sw.deselect()
        else:
            self.control = False
            self.set_row("control", "выключено", MUTE)
            self.add_msg("sys", "Управление ПК выключено — ИИ может только отвечать в чате.")
            log_action("Управление ПК: выключено")

    def _on_stop(self):
        self.stop = True
        self.add_msg("sys", "Останавливаю после текущего шага…")

    def clear_chat(self):
        for w in self.chat.winfo_children():
            w.destroy()
        self.history.clear()

    # ── сообщения ──
    def _wrap(self):
        w = self.chat.winfo_width()
        return max(320, (w if w > 200 else 760) - 170)

    def _scroll_end(self):
        self.after(60, lambda: self.chat._parent_canvas.yview_moveto(1.0))

    def add_msg(self, role, text):
        wrap = self._wrap()
        row = ctk.CTkFrame(self.chat, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=5)
        if role == "user":
            b = ctk.CTkFrame(row, fg_color=ACC_D, corner_radius=16)
            b.pack(side="right")
            ctk.CTkLabel(b, text=text, wraplength=wrap, justify="left", font=self.f_ui, text_color="#fff").pack(padx=14, pady=9)
        elif role in ("ai", "err"):
            tag = ctk.CTkLabel(row, text="ИИ", width=30, height=30, corner_radius=15, fg_color=PANEL2,
                               text_color=ACC if role == "ai" else RED, font=self.f_small)
            tag.pack(side="left", anchor="n", padx=(0, 8))
            b = ctk.CTkFrame(row, fg_color=PANEL, corner_radius=16, border_width=1, border_color=BORDER if role == "ai" else RED)
            b.pack(side="left")
            ctk.CTkLabel(b, text=text, wraplength=wrap, justify="left", font=self.f_ui,
                         text_color=TXT if role == "ai" else RED).pack(padx=14, pady=9)
        else:
            ctk.CTkLabel(row, text=text, wraplength=wrap + 100, justify="center", font=self.f_small,
                         text_color=MUTE).pack()
        self._scroll_end()

    def add_term(self, title, out):
        wrap = self._wrap()
        row = ctk.CTkFrame(self.chat, fg_color="transparent")
        row.pack(fill="x", padx=(46, 8), pady=5)
        box = ctk.CTkFrame(row, fg_color="#07090d", corner_radius=12, border_width=1, border_color=BORDER)
        box.pack(fill="x")
        t = title if len(title) < 240 else title[:240] + "…"
        ctk.CTkLabel(box, text="$ " + t, font=self.f_mono_b, text_color=GRN, anchor="w", justify="left",
                     wraplength=wrap + 60).pack(fill="x", padx=12, pady=(8, 2))
        out = out.strip() or "(нет вывода)"
        lines = min(out.count("\n") + 1, 18)
        tb = ctk.CTkTextbox(box, height=lines * 18 + 16, font=self.f_mono, fg_color="transparent",
                            text_color="#c9d1d9", wrap="none")
        tb.pack(fill="x", padx=6, pady=(0, 8))
        tb.insert("1.0", out)
        tb.configure(state="disabled")
        self._scroll_end()

    def on_send(self, _e=None):
        text = self.entry.get("1.0", "end").strip()
        if not text or self.busy:
            return "break"
        if not self.client:
            self.add_msg("sys", "ИИ не подключён. Работайте во вкладке «Прошивка» или добавьте API в «Настройках API».")
            return "break"
        self.entry.delete("1.0", "end")
        self.add_msg("user", text)
        threading.Thread(target=self.agent_run, args=(text,), daemon=True).start()
        return "break"

    # ── очередь UI ──
    def _pump(self):
        try:
            while True:
                item = self.q.get_nowait()
                try:
                    self._handle(item)
                except Exception as e:
                    print("UI error:", e)
        except queue.Empty:
            pass
        self.after(60, self._pump)

    def _handle(self, it):
        k = it[0]
        if k == "msg":
            self.add_msg(it[1], it[2])
        elif k == "sys":
            self.add_msg("sys", it[1])
        elif k == "term":
            self.add_term(it[1], it[2])
        elif k == "agent":
            txt = it[1]
            col = GRN if txt == "Ожидает" else (ACC if "Думает" in txt else YEL)
            self.set_row("agent", txt, col)
            self.top_status.configure(text="" if txt == "Ожидает" else "⏳ " + txt)
        elif k == "busy":
            if it[1]:
                self.btn_send.configure(state="disabled")
                self.btn_stop.pack(pady=(6, 0))
            else:
                self.btn_send.configure(state="normal")
                self.btn_stop.pack_forget()
        elif k == "phone":
            st = it[1]
            self.set_row("adb", "найден" if st["adb"] else "не найден", GRN if st["adb"] else RED)
            self.set_row("fastboot", "найден" if st["fastboot"] else "не найден", GRN if st["fastboot"] else RED)
            self.set_row("mode", st["mode"] or "—", ACC if st["mode"] else MUTE)
            self.set_row("phone", st["detail"], {"ok": GRN, "warn": YEL}.get(st["level"], MUTE))
        elif k == "confirm":
            _, title, text, danger, box, ev = it
            box["ok"] = Modal(self, title, text, "Выполнить" if danger else "Да", "Отклонить", danger).show()
            ev.set()
        elif k == "flog":
            self.fl_log.configure(state="normal")
            self.fl_log.insert("end", it[1] + "\n")
            if int(self.fl_log.index("end-1c").split(".")[0]) > 3000:
                self.fl_log.delete("1.0", "1000.0")
            self.fl_log.see("end")
            self.fl_log.configure(state="disabled")
        elif k == "fbusy":
            if it[1]:
                self.fl_bar.pack(fill="x", padx=12, before=self.fl_log)
                self.fl_bar.start()
                self.fl_stop_btn.pack(side="right", padx=(0, 8))
                self.fl_state.configure(text="Выполняется…")
            else:
                self.fl_bar.stop()
                self.fl_bar.pack_forget()
                self.fl_stop_btn.pack_forget()
                self.fl_state.configure(text="")
        elif k == "ask_bootloader":
            if self.confirm("Разблокировать загрузчик?", "ИИ упомянул разблокировку загрузчика. Открыть пошаговый "
                            "мастер (официальный способ, с напоминанием на нужное время)?", danger=False):
                BootloaderWizard(self)
        elif k == "setup_ok":
            self.client = it[1]
            self.cfg["model"] = it[3]
            self.cfg["no_ai"] = False
            self.cfg["verified"] = True
            save_cfg(self.cfg)
            self.btn_save.configure(state="normal", text="Сохранить и проверить")
            self._show_main()
            self.add_msg("ai", it[2])
        elif k == "setup_err":
            self.btn_save.configure(state="normal", text="Сохранить и проверить")
            self.setup_err.configure(text="❌ " + it[1], text_color=RED)

    def _status_loop(self):
        while True:
            try:
                self.q.put(("phone", get_state()))
            except Exception:
                pass
            time.sleep(4)

    # ── кнопки сайдбара ──
    def open_bootloader_wizard(self):
        BootloaderWizard(self)

    def do_diag(self):
        if self.busy:
            return
        threading.Thread(target=self._diag_worker, daemon=True).start()

    def _diag_worker(self):
        self.ui("agent", "Диагностика…")
        rep = diagnose()
        log_action("Диагностика выполнена")
        self.ui("term", "Диагностика ADB / Fastboot", rep)
        if self.client:
            self.ui("sys", "Отчёт отправлен ИИ на анализ.")
            self.agent_run("Автодиагностика окружения дала отчёт ниже. Одной-двумя строками объясни, в чём проблема "
                           "(если она есть), и предложи следующий шаг.\n\n" + rep)
        else:
            self.ui("agent", "Ожидает")

    def _install_worker_start(self, kind):
        if self.busy:
            return
        threading.Thread(target=self._install_worker, args=(kind,), daemon=True).start()

    def _install_worker(self, kind):
        self.busy = True
        self.ui("busy", True)
        try:
            if kind == "pt":
                ok, msg = self.do_install_pt()
            else:
                ok, msg = self.do_install_driver()
            self.ui("term", "install_platform_tools" if kind == "pt" else "install_usb_driver",
                    ("✅ " if ok else "❌ ") + msg)
        finally:
            self.busy = False
            self.ui("busy", False)
            self.ui("agent", "Ожидает")

    def do_install_pt(self):
        log_action("Установка platform-tools")
        return install_platform_tools(lambda s: self.ui("agent", s))

    def do_install_driver(self):
        if not IS_WIN:
            return False, "Установка драйвера через pnputil доступна только на Windows."
        ok, res = get_usb_driver(lambda s: self.ui("agent", s))
        if not ok:
            return False, res
        if not self.confirm("Установка драйвера",
                            "Будет установлен официальный Google USB Driver через pnputil.\n"
                            "Потребуются права администратора (появится окно UAC).\n\n%s" % res, danger=False):
            return False, "Установка отменена пользователем."
        log_action("Установка USB-драйвера: " + res)
        self.ui("agent", "Устанавливаю драйвер…")
        code, out = run_admin('pnputil /add-driver "%s" /install' % res)
        return code == 0, "pnputil код %s\n%s" % (code, out)

    # ── вкладка «Прошивка» (работает без ИИ) ──
    def _build_flash(self, parent):
        parent.grid_rowconfigure(0, weight=1)
        parent.grid_columnconfigure(0, weight=1)
        sc = ctk.CTkScrollableFrame(parent, fg_color=BG, corner_radius=0)
        sc.grid(row=0, column=0, sticky="nsew", padx=2, pady=(4, 2))

        def section(title, hint=""):
            f = ctk.CTkFrame(sc, fg_color=PANEL, corner_radius=14, border_width=1, border_color=BORDER)
            f.pack(fill="x", padx=4, pady=5)
            ctk.CTkLabel(f, text=title, font=self.f_bold, text_color=TXT, anchor="w").pack(fill="x", padx=14, pady=(10, 0))
            if hint:
                ctk.CTkLabel(f, text=hint, font=self.f_small, text_color=MUTE, anchor="w", justify="left",
                             wraplength=640).pack(fill="x", padx=14)
            body = ctk.CTkFrame(f, fg_color="transparent")
            body.pack(fill="x", padx=10, pady=(6, 10))
            return body

        def btns(body, items, cols=3):
            for i, (t, c, col) in enumerate(items):
                ctk.CTkButton(body, text=t, command=c, height=32, corner_radius=9, fg_color=col, font=self.f_small,
                              hover_color="#b91c1c" if col == DNG else BORDER, text_color=TXT
                              ).grid(row=i // cols, column=i % cols, padx=4, pady=4, sticky="ew")
            for c in range(cols):
                body.grid_columnconfigure(c, weight=1)

        def entry_row(body, row, label, browse_types=None):
            ctk.CTkLabel(body, text=label, font=self.f_small, text_color=MUTE, anchor="w", width=90).grid(row=row, column=0, padx=4, pady=4, sticky="w")
            e = ctk.CTkEntry(body, height=32, corner_radius=9, fg_color=PANEL2, border_color=BORDER)
            e.grid(row=row, column=1, padx=4, pady=4, sticky="ew")
            if browse_types:
                ctk.CTkButton(body, text="Выбрать…", width=90, height=32, corner_radius=9, fg_color=PANEL2, hover_color=BORDER,
                              font=self.f_small, command=lambda: self.fl_browse(e, browse_types)).grid(row=row, column=2, padx=4, pady=4)
            body.grid_columnconfigure(1, weight=1)
            return e

        IMG = [("Образы и архивы", "*.img *.bin *.mbn *.elf *.zip"), ("Все файлы", "*.*")]
        APK = [("APK", "*.apk"), ("Все файлы", "*.*")]
        ZIP = [("ZIP", "*.zip"), ("Все файлы", "*.*")]
        ANY = [("Все файлы", "*.*")]

        hint = ctk.CTkLabel(sc, text="Эта вкладка работает без ИИ и без API — это ручной режим прошивки через adb/fastboot. "
                                     "Samsung в режиме Download использует протокол Odin (не fastboot) — для него нужен Odin/Heimdall.",
                            font=self.f_small, text_color=YEL, anchor="w", justify="left", wraplength=700)
        hint.pack(fill="x", padx=10, pady=(4, 2))

        b = section("Перезагрузка")
        btns(b, [("В систему (ADB)", lambda: self.fl_run([["adb", "reboot"]]), PANEL2),
                 ("В Recovery", lambda: self.fl_run([["adb", "reboot", "recovery"]]), PANEL2),
                 ("В Bootloader", lambda: self.fl_run([["adb", "reboot", "bootloader"]]), PANEL2),
                 ("В fastbootd", lambda: self.fl_run([["adb", "reboot", "fastboot"]]), PANEL2),
                 ("Fastboot → система", lambda: self.fl_run([["fastboot", "reboot"]]), PANEL2),
                 ("Fastboot → Recovery", lambda: self.fl_run([["fastboot", "reboot", "recovery"]]), PANEL2)])

        b = section("Информация об устройстве")
        props = ["ro.product.model", "ro.product.device", "ro.build.version.release", "ro.boot.slot_suffix",
                 "ro.boot.verifiedbootstate", "ro.boot.flash.locked"]
        btns(b, [("Инфо через ADB", lambda: self.fl_run([["adb", "shell", "getprop", p] for p in props]), PANEL2),
                 ("fastboot getvar all", lambda: self.fl_run([["fastboot", "getvar", "all"]]), PANEL2),
                 ("Список устройств", lambda: self.fl_run([["adb", "devices", "-l"], ["fastboot", "devices"]]), PANEL2)])

        b = section("Прошивка раздела (fastboot flash)",
                    "Укажите раздел и образ. Перед прошивкой сверьте кодовое имя устройства и совместимость образа.")
        ctk.CTkLabel(b, text="Раздел", font=self.f_small, text_color=MUTE, anchor="w", width=90).grid(row=0, column=0, padx=4, pady=4, sticky="w")
        self.fl_part = ctk.CTkComboBox(b, values=["boot", "init_boot", "vendor_boot", "recovery", "dtbo", "vbmeta",
                                                  "system", "vendor", "product", "super", "userdata"],
                                       height=32, corner_radius=9, fg_color=PANEL2, border_color=BORDER, button_color=BORDER)
        self.fl_part.set("boot")
        self.fl_part.grid(row=0, column=1, padx=4, pady=4, sticky="ew")
        self.fl_file = entry_row(b, 1, "Файл образа", IMG)
        ctk.CTkLabel(b, text="Слот A/B", font=self.f_small, text_color=MUTE, anchor="w", width=90).grid(row=2, column=0, padx=4, pady=4, sticky="w")
        self.fl_slot = ctk.CTkOptionMenu(b, values=["по умолчанию", "a", "b", "all"], height=32, corner_radius=9,
                                         fg_color=PANEL2, button_color=BORDER, button_hover_color=ACC_D)
        self.fl_slot.grid(row=2, column=1, padx=4, pady=4, sticky="w")
        self.fl_vb = ctk.CTkCheckBox(b, text="Отключить verity/verification (для vbmeta)", font=self.f_small,
                                     fg_color=ACC_D, hover_color=ACC)
        self.fl_vb.grid(row=3, column=1, padx=4, pady=4, sticky="w")
        row = ctk.CTkFrame(b, fg_color="transparent")
        row.grid(row=4, column=0, columnspan=3, sticky="ew")
        btns(row, [("⚡ Прошить раздел", self.fl_flash, DNG), ("Загрузить образ без записи (fastboot boot)", self.fl_boot, PANEL2)], 2)

        b = section("Bootloader", "Разблокировка/блокировка СТИРАЕТ все данные. Метод зависит от производителя.")
        ctk.CTkLabel(b, text="Метод", font=self.f_small, text_color=MUTE, anchor="w", width=90).grid(row=0, column=0, padx=4, pady=4, sticky="w")
        self.fl_unl = ctk.CTkOptionMenu(b, values=["flashing unlock", "oem unlock"], height=32, corner_radius=9,
                                        fg_color=PANEL2, button_color=BORDER, button_hover_color=ACC_D)
        self.fl_unl.grid(row=0, column=1, padx=4, pady=4, sticky="w")
        row = ctk.CTkFrame(b, fg_color="transparent")
        row.grid(row=1, column=0, columnspan=3, sticky="ew")
        btns(row, [("🔓 Разблокировать", lambda: self.fl_run([["fastboot"] + self.fl_unl.get().split()],
                    "Разблокировка загрузчика сотрёт ВСЕ данные на устройстве."), DNG),
                   ("🔒 Заблокировать", lambda: self.fl_run([["fastboot"] + self.fl_unl.get().replace("unlock", "lock").split()],
                    "Блокировка загрузчика с модифицированной прошивкой может «окирпичить» устройство и сотрёт данные."), DNG)], 2)

        b = section("Очистка (ОПАСНО)")
        btns(b, [("Стереть данные (fastboot -w)", lambda: self.fl_run([["fastboot", "-w"]], "Будут стёрты userdata и cache."), DNG),
                 ("fastboot erase userdata", lambda: self.fl_run([["fastboot", "erase", "userdata"]], "Будет стёрт раздел userdata."), DNG)], 2)

        b = section("ADB: установка и файлы")
        self.fl_file2 = entry_row(b, 0, "Файл", ANY)
        row = ctk.CTkFrame(b, fg_color="transparent")
        row.grid(row=1, column=0, columnspan=3, sticky="ew")
        btns(row, [("Установить APK", lambda: self.fl_with_file(lambda p: [["adb", "install", "-r", p]]), PANEL2),
                   ("Sideload ZIP (recovery)", lambda: self.fl_with_file(lambda p: [["adb", "sideload", p]],
                    "Sideload ставит ZIP из режима Recovery → Apply update from ADB."), DNG),
                   ("Скопировать в /sdcard/Download", lambda: self.fl_with_file(lambda p: [["adb", "push", p, "/sdcard/Download/"]]), PANEL2)])

        b = section("Своя команда", "Начните с adb или fastboot, например:  fastboot getvar current-slot")
        self.fl_cmd = entry_row(b, 0, "Команда")
        self.fl_cmd.bind("<Return>", lambda e: self.fl_custom())
        ctk.CTkButton(b, text="Выполнить", width=90, height=32, corner_radius=9, fg_color=ACC_D, hover_color=ACC,
                      font=self.f_small, command=self.fl_custom).grid(row=0, column=2, padx=4, pady=4)

        logf = ctk.CTkFrame(parent, fg_color=PANEL, corner_radius=14, border_width=1, border_color=BORDER)
        logf.grid(row=1, column=0, sticky="ew", padx=6, pady=(4, 6))
        hdr = ctk.CTkFrame(logf, fg_color="transparent")
        hdr.pack(fill="x", padx=12, pady=(8, 0))
        ctk.CTkLabel(hdr, text="Журнал", font=self.f_bold, text_color=TXT).pack(side="left")
        self.fl_state = ctk.CTkLabel(hdr, text="", font=self.f_small, text_color=MUTE)
        self.fl_state.pack(side="left", padx=10)
        ctk.CTkButton(hdr, text="Очистить", width=80, height=24, fg_color=PANEL2, hover_color=BORDER, font=self.f_small,
                      command=self.fl_clear).pack(side="right")
        self.fl_stop_btn = ctk.CTkButton(hdr, text="Стоп", width=70, height=24, fg_color="#7f1d1d", hover_color="#b91c1c",
                                         font=self.f_small, command=self.fl_stop)
        self.fl_bar = ctk.CTkProgressBar(logf, mode="indeterminate", height=4, progress_color=ACC)
        self.fl_log = ctk.CTkTextbox(logf, height=170, font=self.f_mono, fg_color="#07090d", text_color="#c9d1d9", wrap="word")
        self.fl_log.pack(fill="x", padx=10, pady=(6, 10))
        self.fl_log.configure(state="disabled")

    def flog(self, text):
        self.q.put(("flog", text))

    def fl_clear(self):
        self.fl_log.configure(state="normal")
        self.fl_log.delete("1.0", "end")
        self.fl_log.configure(state="disabled")

    def fl_stop(self):
        p = self.fl_proc
        if p and p.poll() is None:
            try:
                p.terminate()
                self.flog("⛔ Остановлено пользователем.")
            except Exception:
                pass

    def fl_browse(self, entry, types):
        p = filedialog.askopenfilename(filetypes=types)
        if p:
            entry.delete(0, "end")
            entry.insert(0, p)

    def fl_with_file(self, make, danger=None):
        p = self.fl_file2.get().strip().strip('"')
        if not os.path.isfile(p):
            self.flog("❌ Файл не найден: %s" % (p or "(не выбран)"))
            return
        self.fl_run(make(p), danger)

    def fl_flash(self):
        part = self.fl_part.get().strip()
        path = self.fl_file.get().strip().strip('"')
        if not re.fullmatch(r"[A-Za-z0-9_\-]+", part):
            self.flog("❌ Неверное имя раздела.")
            return
        if not os.path.isfile(path):
            self.flog("❌ Файл образа не найден: %s" % (path or "(не выбран)"))
            return
        args = ["fastboot"]
        slot = self.fl_slot.get()
        if slot in ("a", "b", "all"):
            args += ["--slot", slot]
        if self.fl_vb.get():
            args += ["--disable-verity", "--disable-verification"]
        args += ["flash", part, path]
        self.fl_run([args], "Раздел: %s\nФайл: %s\nСлот: %s" % (part, path, slot))

    def fl_boot(self):
        path = self.fl_file.get().strip().strip('"')
        if not os.path.isfile(path):
            self.flog("❌ Файл образа не найден: %s" % (path or "(не выбран)"))
            return
        self.fl_run([["fastboot", "boot", path]])

    def fl_custom(self):
        raw = self.fl_cmd.get().strip()
        if not raw:
            return
        try:
            parts = shlex.split(raw, posix=not IS_WIN)
            parts = [x[1:-1] if len(x) > 1 and x[0] == x[-1] and x[0] in "\"'" else x for x in parts]
        except Exception as e:
            self.flog("❌ Не удалось разобрать команду: %s" % e)
            return
        if not parts or parts[0].lower() not in ("adb", "fastboot"):
            self.flog("❌ Команда должна начинаться с adb или fastboot.")
            return
        parts[0] = parts[0].lower()
        self.fl_run([parts], ("Команда: " + raw) if DANGEROUS.search(raw) else None)

    def fl_run(self, cmds, danger=None):
        if self.fl_busy:
            self.flog("⏳ Дождитесь завершения текущей операции.")
            return
        if danger and not Modal(self, "Подтвердите действие", danger + "\n\n" + WARNING_SHORT,
                                "Выполнить", "Отмена", danger=True).show():
            self.flog("Отменено пользователем.")
            return
        self.fl_busy = True
        self.q.put(("fbusy", True))
        threading.Thread(target=self._fl_worker, args=(cmds,), daemon=True).start()

    def _fl_worker(self, cmds):
        try:
            for c in cmds:
                tool = find_tool(c[0])
                if not tool:
                    self.flog("❌ %s не найден. Нажмите «Скачать platform-tools» в боковой панели." % c[0])
                    break
                shown = " ".join('"%s"' % a if " " in a else a for a in c)
                self.flog("$ " + shown)
                log_action("FLASH-TAB: " + shown)
                try:
                    p = subprocess.Popen([tool] + c[1:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, creationflags=NOWIN, env=os.environ.copy())
                except Exception as e:
                    self.flog("❌ Ошибка запуска: %s" % e)
                    break
                self.fl_proc = p
                for raw in iter(p.stdout.readline, b""):
                    self.flog(decode(raw).rstrip())
                p.wait()
                self.flog("[код возврата: %s]" % p.returncode)
        finally:
            self.fl_proc = None
            self.fl_busy = False
            self.q.put(("fbusy", False))

    # ── ИИ-агент ──
    def system_prompt(self, text_mode):
        s = (
            "Ты — локальный ИИ-ассистент для работы с ПК, Android, ADB и Fastboot внутри десктопного приложения. "
            "Отвечай по-русски, коротко и по делу.\n"
            "ОС: %s. Папка приложения: %s. Папка platform-tools: %s.\n"
            "Управление ПК: %s.\n\n"
            "Правила:\n"
            "1. Если управление ПК ВЫКЛЮЧЕНО — ничего не запускай и не меняй, только советуй. Для установки platform-tools "
            "и драйверов подскажи кнопки в боковой панели или предложи включить переключатель «Дать ИИ управление ПК».\n"
            "2. При проблемах с подключением телефона: сначала diagnose_phone, затем объясни проблему в 1–2 строках и "
            "предложи install_platform_tools / install_usb_driver. Скачивай только с официальных источников.\n"
            "3. Права администратора (admin=true) запрашивай только когда без них не обойтись.\n"
            "4. Перед опасными действиями (fastboot flash/erase/format, разблокировка загрузчика, удаление файлов) кратко "
            "объясни риск, проверь модель/кодовое имя устройства и совместимость образа и получи явное согласие в чате. "
            "Напоминай, что основной телефон прошивать не советуется.\n"
            "5. Не выдумывай результаты команд — опирайся на реальный вывод."
            % (platform.platform(), APP_DIR, TOOLS_DIR, "ВКЛЮЧЕНО" if self.control else "ВЫКЛЮЧЕНО")
        )
        if text_mode:
            s += ("\n\nВызов функций недоступен. Чтобы выполнить команду, напиши ровно один блок:\n```run\nкоманда\n```\n"
                  "и дождись результата. Не более одной команды за ответ.")
        return s

    @staticmethod
    def _window(msgs, n=60):
        w = msgs[-n:]
        while w and w[0]["role"] != "user":
            w = w[1:]
        return w

    def agent_run(self, text):
        self.busy = True
        self.stop = False
        self.ui("busy", True)
        try:
            self.history.append({"role": "user", "content": text})
            for _ in range(MAX_STEPS):
                if self.stop:
                    self.ui("sys", "Остановлено пользователем.")
                    break
                self.ui("agent", "Думает…")
                use_tools = self.control and self.use_tools
                text_mode = self.control and not self.use_tools
                kwargs = dict(model=self.cfg["model"],
                              messages=[{"role": "system", "content": self.system_prompt(text_mode)}] + self._window(self.history))
                if use_tools:
                    kwargs["tools"] = TOOLS
                    kwargs["tool_choice"] = "auto"
                try:
                    resp = self.client.chat.completions.create(**kwargs)
                except Exception as e:
                    en = type(e).__name__
                    if en in ("BadRequestError", "NotFoundError") and not self._redetected:
                        self._redetected = True
                        self.ui("agent", "Подбираю модель…")
                        m, _t, _err = find_working_model(self.client, self.cfg["base_url"], self.cfg.get("model", ""),
                                                         [{"role": "user", "content": "ping"}], 20)
                        if m and m != self.cfg.get("model"):
                            self.cfg["model"] = m
                            save_cfg(self.cfg)
                            self.ui("sys", "Модель подобрана автоматически: " + m)
                            continue
                    if use_tools and (en == "BadRequestError" or any(w in str(e).lower() for w in ("tool", "function"))):
                        self.use_tools = False
                        self.ui("sys", "Модель не поддерживает tool-calling — перехожу на текстовый режим команд.")
                        continue
                    raise
                msg = resp.choices[0].message
                content = (msg.content or "").strip()
                calls = getattr(msg, "tool_calls", None) if use_tools else None
                entry = {"role": "assistant", "content": content}
                if calls:
                    entry["tool_calls"] = [{"id": c.id, "type": "function",
                                            "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
                                           for c in calls]
                self.history.append(entry)
                if content:
                    self.ui("msg", "ai", content)
                    if re.search(r"загрузчик|bootloader", content, re.I) and not getattr(self, "_boot_offered", False):
                        self._boot_offered = True
                        self.ui("ask_bootloader")
                if calls:
                    for c in calls:
                        if self.stop:
                            result = "Остановлено пользователем."
                        else:
                            try:
                                args = json.loads(c.function.arguments or "{}")
                            except Exception:
                                args = {}
                            result = self.exec_tool(c.function.name, args)
                        self.history.append({"role": "tool", "tool_call_id": c.id, "content": result[:12000]})
                    continue
                if text_mode:
                    blocks = re.findall(r"```run\s*\n(.*?)```", content, re.S)
                    if blocks:
                        res = self.exec_tool("run_command", {"command": blocks[0].strip()})
                        self.history.append({"role": "user", "content": "Результат команды:\n" + res})
                        continue
                if not content:
                    self.ui("msg", "ai", "(пустой ответ модели)")
                break
            else:
                self.ui("sys", "Достигнут лимит шагов (%d). Напишите «продолжай», если нужно." % MAX_STEPS)
        except Exception as e:
            self.ui("msg", "err", explain(e))
        finally:
            self.busy = False
            self.ui("busy", False)
            self.ui("agent", "Ожидает")

    # ── инструменты ──
    def exec_tool(self, name, a):
        if not self.control:
            return "ОТКАЗ: пользователь не дал разрешение на управление ПК. Только отвечай в чате."
        try:
            log_action("TOOL %s %s" % (name, json.dumps(a, ensure_ascii=False)[:500]))
            if name == "run_command":
                return self.t_run(a)
            if name == "read_file":
                return self.t_read(a)
            if name == "write_file":
                return self.t_write(a)
            if name == "list_dir":
                return self.t_list(a)
            if name == "diagnose_phone":
                self.ui("agent", "Диагностика…")
                rep = diagnose()
                self.ui("term", "diagnose_phone", rep)
                return rep
            if name == "install_platform_tools":
                ok, msg = self.do_install_pt()
                self.ui("term", "install_platform_tools", ("✅ " if ok else "❌ ") + msg)
                return ("OK: " if ok else "ОШИБКА: ") + msg
            if name == "install_usb_driver":
                ok, msg = self.do_install_driver()
                self.ui("term", "install_usb_driver", ("✅ " if ok else "❌ ") + msg)
                return ("OK: " if ok else "ОШИБКА: ") + msg
            return "Неизвестный инструмент: %s" % name
        except Exception as e:
            return "Ошибка инструмента: %s" % e

    def t_run(self, a):
        cmd = str(a.get("command", "")).strip()
        if not cmd:
            return "Пустая команда."
        admin = bool(a.get("admin"))
        try:
            timeout = max(1, min(int(a.get("timeout") or 60), 900))
        except Exception:
            timeout = 60
        cwd = a.get("cwd") or None
        if cwd and not os.path.isdir(os.path.expanduser(cwd)):
            return "Папка cwd не существует: %s" % cwd
        if cwd:
            cwd = os.path.expanduser(cwd)
        if admin or DANGEROUS.search(cmd):
            why = "с ПРАВАМИ АДМИНИСТРАТОРА " if admin else ""
            if not self.confirm("ИИ хочет выполнить команду", "Команда %s(потенциально опасная):\n\n%s" % (why, cmd), danger=True):
                self.ui("term", cmd, "[отклонено пользователем]")
                log_action("ОТКЛОНЕНО: " + cmd)
                return "Пользователь ОТКЛОНИЛ выполнение этой команды."
        self.ui("agent", "Выполняю: " + (cmd if len(cmd) < 40 else cmd[:40] + "…"))
        code, out = run_admin(cmd, timeout) if admin else run_cmd(cmd, timeout, cwd)
        log_action("RUN%s [%s]: %s" % (" (admin)" if admin else "", code, cmd))
        self.ui("term", ("[admin] " if admin else "") + cmd, "%s\n[код возврата: %s]" % (out, code))
        return "код возврата: %s\n%s" % (code, out)

    def t_read(self, a):
        p = Path(os.path.expanduser(str(a.get("path", ""))))
        try:
            lim = max(100, min(int(a.get("max_chars") or 20000), 60000))
        except Exception:
            lim = 20000
        if not p.is_file():
            self.ui("term", "read_file " + str(p), "Файл не найден.")
            return "Файл не найден: %s" % p
        txt = p.read_text("utf-8", errors="replace")
        self.ui("term", "read_file " + str(p), "\n".join(txt.splitlines()[:30]) + ("\n…" if txt.count("\n") > 30 else ""))
        return txt[:lim] + ("\n…[обрезано]" if len(txt) > lim else "")

    def t_write(self, a):
        p = Path(os.path.expanduser(str(a.get("path", ""))))
        content = str(a.get("content", ""))
        append = bool(a.get("append"))
        if p.exists() and not append:
            if not self.confirm("Перезапись файла", "ИИ хочет ПЕРЕЗАПИСАТЬ существующий файл:\n\n%s" % p, danger=True):
                self.ui("term", "write_file " + str(p), "[отклонено пользователем]")
                return "Пользователь ОТКЛОНИЛ перезапись файла."
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a" if append else "w", encoding="utf-8", newline="") as f:
            f.write(content)
        self.ui("term", "write_file %s%s" % (p, " (append)" if append else ""), "Записано %d симв." % len(content))
        return "Файл записан: %s (%d симв.)" % (p, len(content))

    def t_list(self, a):
        p = Path(os.path.expanduser(str(a.get("path", "."))))
        if not p.is_dir():
            self.ui("term", "list_dir " + str(p), "Папка не найдена.")
            return "Папка не найдена: %s" % p
        lines = []
        for i, e in enumerate(sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))):
            if i >= 200:
                lines.append("…")
                break
            try:
                lines.append("[DIR] " + e.name if e.is_dir() else "%s  (%d Б)" % (e.name, e.stat().st_size))
            except Exception:
                lines.append(e.name)
        out = "\n".join(lines) or "(пусто)"
        self.ui("term", "list_dir " + str(p), out)
        return out


if __name__ == "__main__":
    App().mainloop()
