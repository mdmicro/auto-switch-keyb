# -*- coding: utf-8 -*-
"""Auto Switch Keyb: глобальный клавиатурный хук + распознавание слов.

WH_KEYBOARD_LL слушает весь ввод клавиатуры в системе. Символы копятся в
«буфер текущего слова». На границе слова (пробел, Enter, Tab) слово
анализируется: если набранное слово бессмысленно, а его «зеркало» в другой
раскладке — настоящее слово, то слово заменяется и раскладка переключается
на язык результата.

Правила, на которых держится корректность замены:
1. Исправление исполняется СИНХРОННО в колбэке хука и ОДНОЙ атомарной
   пачкой SendInput («стирание + слово + терминатор»): так пачка
   гарантированно попадает в поток ввода раньше следующих клавиш
   пользователя, и каретка не разъезжается.
2. Стирать нужно «слово + ХВОСТ»: всё, что лежит на экране сразу за
   словом — автозакрытые скобки/кавычки, автокоррект, пробел/Enter,
   которыми слово закончили (для ручной смены раскладки). Пачка стирает
   их вместе со словом и печатает хвост обратно. Стирать только
   len(слово) — баг: первый Backspace съедает терминатор, слово
   стирается с конца, и на экране остается половина в старой раскладке.
3. Клавиша-терминатор (пробел/Enter/Tab), на которой слово ушло в
   исправление, «съедается» хуком (и её keyup тоже), а терминатор
   дописывает сама пачка — на экране слово занимает ровно своё место.
4. Собственные события SendInput помечаются magic-значением dwExtraInfo
   и игнорируются хуком, чтобы не исправлять собственный вывод.
   Файловый лог из колбэка не пишется (I/O замедляет хук) — строки
   лога складываются в очередь, их пишет рабочий поток.
5. Ctrl+Z — ручная отмена последнего исправления: откат стирает
   исправленное слово, печатает исходное и возвращает раскладку.
   Откатывается ровно одно последнее исправление; исправления,
   законченные Enter/Tab, хоткеем не откатываются (передача
   «отменить» приложению).
6. Ctrl+Shift+F — ручная смена раскладки ПОСЛЕДНЕГО набранного слова:
   слово перепечатывается «зеркалом» (по физическим клавишам) и
   раскладка переключается. Работает для любого слова, даже словарного;
   после слова не должно быть новых символов.
"""

import ctypes
import queue
import threading
import time
from ctypes import wintypes

from corrector import MIN_WORD_LEN, WordDicts, apply_case, decide
from fixer import INJECTED_MAGIC, release_modifiers, replace_last_word, switch_layout
from hotkey_config import parse_hotkey
from layout_map import LAYOUT_EN, LAYOUT_RU, convert, lang_of_chars
from password_guard import (
    CONSOLE_WINDOW_CLASSES,
    EDIT_CLASSES,
    focused_is_password,
    focused_text_before_caret,
    focused_window_classes,
)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

HC_ACTION = 0
WH_KEYBOARD_LL = 13
LLKHF_INJECTED = 0x10
WM_KEYDOWN = 0x100
WM_KEYUP = 0x101
WM_SYSKEYDOWN = 0x104
WM_SYSKEYUP = 0x105

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_CAPITAL = 0x14
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_LSHIFT = 0xA0
VK_LCONTROL = 0xA2
VK_LMENU = 0xA4
VK_PACKET = 0xE7

# базовая клавиша хоткея -> VK-код (для распознавания в хуке)
def _base_to_vk(base):
    """'z'->0x5A, '5'->0x35, 'f7'->0x76."""
    b = base.lower()
    if len(b) == 1:
        return ord(b.upper())
    if b.startswith("f") and b[1:].isdigit():
        n = int(b[1:])
        if 1 <= n <= 12:
            return 0x70 + (n - 1)
    return None

# символы, которыми слово может заканчиваться (само слово анализируется до них)
WORD_TERMINATORS = set(" ,;:!?)]}~\t\r\n")
# символы, которые могут стоять внутри слова
WORD_INNER = set("-'’")

PROCESS_NAME_MAX = 260

# минимум между двумя исправлениями подряд (сек)
FIX_DEBOUNCE = 0.25
# как часто перечитывать настройки из config.json (callable-источник)
CONFIG_TTL = 2.0
# насколько символов после слова смотрим в текст у каретки, считая «хвост»
MAX_EXTRA_TAIL = 6

# Процессы консольных приложений: cmd, conhost, PowerShell, Windows
# Terminal, Far, bash/Git-Bash, WSL. В консоли текст у каретки через UIA
# не читается (TextPattern там нет), поэтому слово стирают точно по длине
# «слово + хвост» и всегда оставляют съеденный терминатор пачке.
# Список расширяется через config["console_apps"].
CONSOLE_APPS = {
    "cmd.exe", "conhost.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "wt.exe", "terminal.exe",
    "winpty-agent.exe", "clink.exe",
    "bash.exe", "sh.exe", "zsh.exe", "wsl.exe", "far.exe",
}
# Ctrl+Backspace (стереть «слово до границы») понимают браузеры, офис,
# мессенджеры, редакторы; нативный edit (Notepad, Delphi TEdit, RichEdit —
# EDIT_CLASSES в password_guard.py) — нет, там только обычные Backspace'ы.

EXCLUDED_APPS = {
    "logonui.exe",        # экран входа / поле пароля
    "credentialui.exe",
}


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


HOOKPROC = ctypes.CFUNCTYPE(
    ctypes.c_long, ctypes.c_int, ctypes.c_int, ctypes.POINTER(KBDLLHOOKSTRUCT)
)

user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.SetWindowsHookExW.argtypes = (
    ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD,
)
user32.CallNextHookEx.restype = ctypes.c_long
user32.CallNextHookEx.argtypes = (
    ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(KBDLLHOOKSTRUCT),
)
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.UnhookWindowsHookEx.argtypes = (ctypes.c_void_p,)
user32.ToUnicodeEx.restype = ctypes.c_int
user32.ToUnicodeEx.argtypes = (
    wintypes.UINT, wintypes.UINT,
    ctypes.POINTER(ctypes.c_ubyte * 256),
    ctypes.POINTER(wintypes.WCHAR),
    ctypes.c_int, wintypes.UINT, wintypes.HANDLE,
)
user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.GetKeyboardLayout.argtypes = (wintypes.DWORD,)
user32.GetWindowThreadProcessId.restype = wintypes.UINT
user32.GetWindowThreadProcessId.argtypes = (
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
)
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetForegroundWindow.argtypes = ()
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
)
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)


class SwitchEngine:
    """Состояние и логика распознавания «набрано не в той раскладке»."""

    def __init__(self, config, logger):
        # config -- dict ИЛИ callable, возвращающий актуальный dict
        # (callable позволяет подхватывать изменения config.json на лету)
        self._config_source = config
        self.config = config() if callable(config) else (config or {})
        self._config_at = 0.0
        self.log = logger
        self.dicts = WordDicts()
        self.enabled = True
        # символы текущего слова в ТОМ регистре, как их набрал пользователь.
        # Регистр нужен ручной смене раскладки по хоткею: она перепечатывает
        # слово через apply_case() и должна сохранить заглавную первую букву.
        # Словари сами делают .lower(), поэтому на решение это не влияет.
        self.word = []
        self.layout = self._layout_code()
        self.intent = self.layout           # эту раскладку выбрал сам пользователь
        self._hkl = None                    # HKL фокусного окна (для ToUnicodeEx)
        self._last_fix = 0.0
        # последнее исправление для ручной отмены (Ctrl+Z по умолчанию):
        # (набранное, исправленное, раскладка_набора, раскладка_результата,
        #  терминатор_vk, терминатор_char, хвост)
        self._last_applied = None
        # было ли отменяемое действие сменой раскладки НЕзаконченного слова
        # (после отката надо вернуть его символы в активный буфер хука)
        self._applied_active_word = False
        # слово в буфере уже переведено хоткеем: его НЕЛЬЗЯ автоисправить
        # на терминаторе (зеркало "зкште" иначе тут же станет "print")
        self._manual_word = False
        # последнее набранное слово (для ручной смены раскладки слова):
        # текст слова, каким он ушёл на экран, и что на экране сразу за ним
        # (пробел/пунктуация, которыми слово закончили: эти клавиши не
        # съедаются и остаются в тексте — при замене их тоже стираем)
        self._last_word = None
        self._last_word_tail = None
        # сколько символов пользователь набрал после последнего исправления
        self._typed_since_fix = 0
        # сколько символов набрано ПОСЛЕ последнего слова (ручная смена
        # раскладки слова разрешена, только если слово — последнее на экране)
        self._typed_after_word = 0
        self._app_cache = {}
        self._name_buf = ctypes.create_unicode_buffer(PROCESS_NAME_MAX)
        self.hook = None
        self._hook_cb = None                # держать callback живым обязательно
        self._fix_logs = queue.Queue()       # строки лога из хука: пишет рабочий поток
        self._worker = None
        self._running = False
        # клавиша-терминатор, съеденная на keydown (её keyup тоже надо съесть)
        self._swallow_vk = None
        # горячая клавиша отмены исправления: модификаторы + базовая клавиша
        self._undo_mods = frozenset()
        self._undo_vk = None
        self._apply_hotkey()
        # диагностика: сколько событий дошло до колбэка / слов проверено
        self.stats = {"keys": 0, "words": 0, "fixes": 0}

    # ---------- утилиты ----------

    def _layout_code(self):
        """Код раскладки фокусного окна: 'ru' | 'en' | None.

        Заодно сохраняет HKL фокусного окна в self._hkl: им конвертируем
        клавиши в символы (у потока-установщика хука своя раскладка,
        она может не поспевать за фокусом — пользоваться ToUnicode
        с ней нельзя, иначе буквы «зеркалятся» уже в буфере слова).
        """
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        hkl = user32.GetKeyboardLayout(tid)
        if not hkl:
            # в терминалах GetKeyboardLayout чужого потока иногда возвращает
            # NULL -> берём раскладку текущего потока (она синхронизирована
            # с фокусом через WM_INPUTLANGCHANGEREQUEST)
            hkl = user32.GetKeyboardLayout(0)
        if not hkl:
            return None
        self._hkl = hkl
        lcid = hkl & 0xFFFF
        if lcid == 0x0419:
            return LAYOUT_RU
        if lcid == 0x0409:
            return LAYOUT_EN
        return None

    def _foreground_app(self):
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        cached = self._app_cache.get(pid.value)
        if cached is not None:
            return cached
        name = ""
        hproc = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value
        )
        if hproc:
            size = wintypes.DWORD(PROCESS_NAME_MAX)
            if kernel32.QueryFullProcessImageNameW(
                hproc, 0, self._name_buf, ctypes.byref(size)
            ):
                name = self._name_buf.value.rsplit("\\", 1)[-1].lower()
            kernel32.CloseHandle(hproc)
        self._app_cache[pid.value] = name
        return name

    def _is_console(self):
        """Фокус в консольном/терминальном окне (cmd, conhost, PowerShell,
        Windows Terminal, Far, WSL)? Имя процесса + классы окон."""
        app = self._foreground_app()
        if app in CONSOLE_APPS or app in set(self.config.get("console_apps", ())):
            return True
        win_cls, focus_cls = focused_window_classes()
        return win_cls in CONSOLE_WINDOW_CLASSES or focus_cls in CONSOLE_WINDOW_CLASSES

    def _erase_mode(self):
        """Чем стирать слово, когда хвост экрана прочитать нельзя.

        count -- ровно len(слово + хвост) Backspace'ами: консоли (cmd,
               conhost, PowerShell, Windows Terminal: DosKey и PSReadLine
               печатают посимвольно, автосимволов нет) и нативные
               edit-контролы (Notepad, Delphi TEdit, RichEdit), где
               Ctrl+Backspace не понимают.
        word  -- Backspace'ами стирается хвост, затем Ctrl+Backspace
               стирает «слово до границы» средствами приложения: браузер,
               офис, мессенджер, редактор убирают и автозакрытые скобки /
               автокоррект, которых движок не видел.
        """
        if self._is_console():
            return "count"
        win_cls, focus_cls = focused_window_classes()
        if focus_cls:
            return "count" if focus_cls in EDIT_CLASSES else "word"
        if win_cls:
            return "count" if win_cls in EDIT_CLASSES else "word"
        return "count"

    def _screen_tail(self, word):
        """Что лежит на экране СРАЗУ ПОСЛЕ слова (текст у каретки, UIA).

        Это «хвост», который нужно стереть вместе со словом и вернуть на
        место: автозакрытые скобки/кавычки, автокоррект, автодополнение.

        Возвращает хвост ('' — каретка сразу за словом), None — прочитать
        нельзя (консоль: TextPattern там нет; решаем по режиму _erase_mode),
        False — у каретки нет нашего слова (каретку переставили, поле с
        автодополнением «уехало»): стирать нельзя, съедим чужой текст.
        """
        tail = focused_text_before_caret(len(word) + MAX_EXTRA_TAIL)
        if tail is None:
            return None
        idx = tail.lower().rfind(word.lower())
        if idx < 0:
            return False
        rest = tail[idx + len(word):]
        if len(rest) > MAX_EXTRA_TAIL:
            return False
        return rest

    def _word_at_caret(self):
        """Слово ПЕРЕД кареткой и его хвост по UIA-тексту: (word, tail) | None.

        Нужно для ручной смены раскладки слова, которое не закончено
        пробелом (пользователь нажал хоткей, печатая слово в редакторе).
        Слово строим из символов перед кареткой до границы. Перевод строки
        в хвосте — отказ: в нативных edit перевод строки занимает 2
        символа, число Backspace'ов для него неоднозначно.
        """
        text = focused_text_before_caret(64)
        if not text:
            return None
        chars = []
        for ch in reversed(text):
            if ch in WORD_TERMINATORS:
                break
            if lang_of_chars(ch) is not None:
                chars.append(ch)
            elif ch in WORD_INNER and chars:
                chars.append(ch)
            else:
                break
        word = "".join(reversed(chars))
        if len(word) < MIN_WORD_LEN:
            return None
        return word, ""

    def _in_excluded_app(self):
        excluded = set(self.config.get("excluded_apps", EXCLUDED_APPS))
        app = self._foreground_app()
        if app in excluded:
            self.word = []
            self._manual_word = False
            # в исключаемом приложении ручная смена раскладки тоже не нужна:
            # слова, набранные до входа в него, уже не «последние на экране»
            self._last_word = None
            self._last_word_tail = None
            return True
        return False

    def _to_unicode(self, kb):
        """Символ от клавиши kb в раскладке ФОКУСНОГО окна (self._hkl).

        GetKeyboardState тут нельзя: он отражает состояние потока-угонщика
        хука (наш поток), а не реального ввода. Состояние Shift/Caps/Ctrl/Alt
        читаем GetAsyncKeyState, раскладку берём у окна в фокусе: в
        low-level хуке это единственно надёжная пара (иначе при активной
        русской раскладке буквы конвертируются в англ. и RU->EN направление
        молча не работает).
        """
        hkl = self._hkl
        if not hkl:
            return None
        state = (ctypes.c_ubyte * 256)()
        if user32.GetAsyncKeyState(VK_SHIFT) & 0x8000:
            state[VK_SHIFT] = 0x80
            state[VK_LSHIFT] = 0x80
        if user32.GetAsyncKeyState(VK_CONTROL) & 0x8000:
            state[VK_CONTROL] = 0x80
            state[VK_LCONTROL] = 0x80
        if user32.GetAsyncKeyState(VK_MENU) & 0x8000:
            state[VK_MENU] = 0x80
            state[VK_LMENU] = 0x80
        if state[VK_CONTROL] & 0x80:
            return None                     # Ctrl+буква — хоткеи, не текст
        if state[VK_MENU] & 0x80:
            return None                     # Alt-комбинации — не обычный текст
        if user32.GetAsyncKeyState(VK_CAPITAL) & 0x0001:
            state[VK_CAPITAL] |= 0x01       # Caps Lock в состоянии «вкл»
        buf = (wintypes.WCHAR * 4)()
        res = user32.ToUnicodeEx(
            kb.vkCode, kb.scanCode, ctypes.byref(state), buf, 1, 0, hkl
        )
        if res <= 0:
            return None
        return buf[0]

    # ---------- разбор слов ----------

    def _record_last_word(self, word, terminator_vk, terminator_char):
        """Запомнить слово как «последнее на экране» для ручной смены раскладки.

        Хвост на экране после слова:
          печатный терминатор (пробел, запятая...) — он НЕ съедается и
          уходит в приложение, то есть реально лежит за словом;
          Enter/Tab — граница строки: дальше Backspace'ами лезть нельзя
          (в консоли Enter исполняет команду, в редакторе перевод строки
          занимает 2 символа), такое слово для ручной смены не помечаем.
        """
        if lang_of_chars(word) is None:
            self._last_word = None
            self._last_word_tail = None
            return
        self._last_word = word
        self._typed_after_word = 0
        if terminator_vk is not None:
            self._last_word = None
            self._last_word_tail = None
        else:
            self._last_word_tail = terminator_char or ""

    def _finish_word(self, terminator_vk=None, terminator_char=None):
        """Проверить накопленное слово.

        Возвращает действие (tuple) для немедленного исполнения ИЛИ None.
        Исправление исполняется СИНХРОННО внутри колбэка хука: пачка
        «стирание + слово + терминатор» уходит в очередь ввода раньше
        следующих клавиш пользователя, поэтому каретка не разъезжается.
        Слово на исправлении означает, что хук обязан «съесть»
        клавишу-терминатор (клавиатура не должна отдать её приложению).
        """
        if not self.word:
            return None
        word = "".join(self.word)
        self.word = []
        manual = self._manual_word
        self._manual_word = False
        # слово ушло на экран: оно и есть «последнее набранное» для ручной
        # смены раскладки
        self._record_last_word(word, terminator_vk, terminator_char)
        if manual:
            # пользователь сам перепечатал это слово хоткеем; автофикс не
            # должен тут же откатить его (зкште -> print)
            if self.config.get("debug"):
                self._fix_logs.put(f"слово {word!r} переведено вручную: автофикс пропущен")
            return None
        if len(word) < MIN_WORD_LEN:
            return None
        if lang_of_chars(word) is None:
            return None                      # смешанное слово не трогаем
        self.stats["words"] += 1
        if not self.enabled:
            return None
        result = decide(word, self.layout, self.intent, self.dicts)
        if self.config.get("debug"):
            # диагностика: тоже пишем нераспознанные слова, чтобы
            # разбираться в проблемах от имени пользователя
            self._fix_logs.put(
                f"слово {word!r}: layout={self.layout} intent={self.intent} "
                f"реш={result['fixed']!r}/{result['layout']!r}"
            )
        fixed = result["fixed"]
        if not fixed:
            return None
        now = time.time()
        if now - self._last_fix < FIX_DEBOUNCE:
            return None
        # в поле пароля/авторизации ничего не исправляем: пользователь
        # печатает скрытый ввод, и перепечатка «не той раскладкой» испортила
        # бы пароль или показала его на экране. Проверка дорогая (UIA) —
        # только здесь, в момент реально найденного исправления
        if focused_is_password():
            self._fix_logs.put(
                f"поле пароля/авторизации: исправление пропущено ({word!r})"
            )
            return None
        # хвост на экране (автозакрытая скобка, автокоррект): печатный
        # терминатор, на котором слово ушло в фикс, хук СЪЕДАЕТ — его на
        # экране нет, в стирание он не входит
        tail = self._screen_tail(word)
        if tail is False:
            self._fix_logs.put(
                f"у каретки нет слова {word!r}: исправление пропущено"
            )
            return None
        self._last_fix = now
        typed_layout = self.layout   # раскладка, в которой слово было набрано
        return (word, fixed, typed_layout, result["layout"],
                terminator_vk, terminator_char, tail)

    def _set_layout(self, layout):
        """Сменить раскладку, только если она реально меняется (ru <-> en).

        WM_INPUTLANGCHANGEREQUEST без смены языка перемыкает ввод в
        приложениях-исключениях (терминал) и хук там больше не срабатывает.
        """
        if layout and layout != self.layout:
            switch_layout(layout)
            self.layout = layout
            self.intent = layout

    def _replace_word(self, old_word, new_word, tail, term_vk=None, term_char=None):
        """Стереть «слово + хвост» и напечатать новое слово с хвостом.

        tail -- хвост, который РЕАЛЬНО лежит на экране после слова
                (строка; None = прочитать нельзя -> стирать вслепую по
                режиму _erase_mode).
        """
        if tail is None:
            mode = self._erase_mode()
            erase_count = None           # len(old_word), хвост неизвестен
            tail_out = ""
        else:
            mode = "count"
            erase_count = len(old_word) + len(tail)
            tail_out = tail
        if self.config.get("debug"):
            self._fix_logs.put(
                f"замена: {old_word!r}->{new_word!r} erase={mode} "
                f"count={erase_count} tail={tail_out!r}"
            )
        replace_last_word(old_word, new_word, term_vk, term_char,
                          mode, erase_count, tail_out)

    def _apply_fix(self, action):
        word, fixed, typed_layout, layout, term_vk, term_char, tail = action
        self.stats["fixes"] += 1
        self._replace_word(word, fixed, tail, term_vk, term_char)
        self._set_layout(layout)
        # запоминаем исправление для ручной отмены горячей клавишей.
        # Хвост для отката = то, что РЕАЛЬНО лежит на экране после слова:
        # считанный хвост + печатный терминатор, который пачка напечатала
        # сама (hook его съел). Без терминатора откат стирает на символ
        # меньше и оставляет голову исправленного слова ("пghbdtn").
        visible_tail = (tail if tail is not None else "") + (term_char or "")
        self._last_applied = (word, fixed, typed_layout, layout,
                              term_vk, term_char, visible_tail)
        self._applied_active_word = False
        self._manual_word = False
        self._typed_since_fix = 0
        # на экране теперь лежит исправленное слово: оно и есть «последнее»,
        # за ним хвост и печатный терминатор (Enter/Tab — граница строки,
        # ручная смена после неё не делается)
        self._last_word = fixed
        if term_vk is not None:
            self._last_word = None
            self._last_word_tail = None
        else:
            self._last_word_tail = (tail if tail is not None else "") + (term_char or "")
        # писать лог из колбэка хука нельзя (файловый I/O замедляет хук) —
        # строку в очередь, печатает рабочий поток
        self._fix_logs.put(f"исправлено: {word!r} -> {fixed!r} ({layout})")

    def _switch_last_word_layout(self):
        """Ручная смена раскладки ПОСЛЕДНЕГО набранного слова (Punto-style).

        Слово перепечатывается «зеркалом» по физическим клавишам, раскладка
        переключается на язык результата. В отличие от автоисправления,
        словарей не касаемся: пользователь просит руками, слово может быть
        и словарным (он сам решает, что набрал).

        Слово может быть КАК УГОДНО закончено: пробелом/пунктуацией,
        без пробела (каретка прямо после слова) или вообще наполовину
        набрано — пользователь в любой момент видит, что раскладка не та,
        и жмёт хоткей. Источник в таком порядке:
          1) активный буфер хука `self.word` (печатаемое сейчас слово,
             в том числе часть слова и слово без пробела);
          2) последнее ЗАКОНЧЕНное слово `_last_word`, если после него
             ничего не печатали;
          3) слово из текста перед кареткой (UIA), когда буфер пуст.

        СТИРАТЬ НУЖНО «слово + ХВОСТ» — то, что лежит на экране сразу за
        словом: пробел/запятая, которой слово закончили (эти клавиши не
        съедаются, они ушли в приложение), автозакрытые скобки,
        автокоррект. Раньше пачка слала ровно len(слово) Backspace'ов:
        первый из них съедал пробел, слово стиралось с конца, и на экране
        оставалась начальная буква старой раскладки + зеркало
        («pзкште» вместо «зкште») — тот самый баг.

        Если слово не закончено пробелом (пользователь жмёт хоткей, печатая
        слово в редакторе/браузере), слово берём из текста ПЕРЕД кареткой.

        Отмена — той же Ctrl+Z: смена раскладки запоминается как
        «последнее применённое действие».
        """
        active_word = False
        if self.word:
            # слово ещё печатается: хотим перевести именно его,
            # а не предыдущее законченное слово из _last_word
            word = "".join(self.word)
            tail = ""                   # каретка прямо за словом, хвоста нет
            active_word = True
        else:
            word = self._last_word
            tail = self._last_word_tail
            if word is None:
                got = self._word_at_caret()
                if got:
                    word, tail = got
                    active_word = True
        if not word:
            if self.config.get("debug"):
                self._fix_logs.put("смена раскладки: нет последнего слова")
            return False
        # «после слова печатали» — запрет только для ЗАКОНЧЕНного слова:
        # набираемое сейчас слово меняем в любой момент (и после 1 буквы)
        if not active_word and self._typed_after_word:
            if self.config.get("debug"):
                self._fix_logs.put("смена раскладки: после слова печатали")
            return False
        lang = lang_of_chars(word)
        if lang is None:
            return False
        # convert() сам приводит слово к нижнему регистру, а apply_case()
        # переносит на зеркало исходный регистр: заглавная первая буква
        # остаётся заглавной ("Print" -> "Зкште", "PRINT" -> "ЗКШТЕ").
        mirror = apply_case(word, convert(word, lang))
        if not mirror:
            return False
        now = time.time()
        if now - self._last_fix < FIX_DEBOUNCE:
            return False
        # в поле пароля слова не перепечатываем (тот же guard, что и для
        # автоисправления)
        if focused_is_password():
            self._fix_logs.put(
                f"поле пароля/авторизации: смена раскладки пропущена ({word!r})"
            )
            return False
        # экран — источник истины: перечитываем хвост, когда текст читается
        # (у каретки нет нашего слова -> отказ; прочитали хвост -> он точный)
        fresh = self._screen_tail(word)
        if fresh is False:
            self._fix_logs.put(
                f"у каретки нет слова {word!r}: смена раскладки пропущена"
            )
            return False
        if fresh is not None:
            tail = fresh
        self._last_fix = now
        mirror_lang = LAYOUT_EN if lang == LAYOUT_RU else LAYOUT_RU
        # хоткей ещё удерживает Ctrl+Shift: без сброса модификаторов пачка
        # Backspace'ов превратится в Ctrl+Backspace и нативный EDIT не сотрёт
        # слово (см. fixer.release_modifiers)
        release_modifiers()
        self._replace_word(word, mirror, tail)
        self._set_layout(mirror_lang)
        self._last_word = mirror
        self._last_word_tail = tail
        if active_word:
            # на экране лежит перепечатанное слово, каретка за ним; дальше
            # пользователь может продолжить набирать — буфер должен вести
            # уже новое слово, иначе следующий хоткей возьмёт старое
            self.word = list(mirror)
            # и это слово больше не должно попасть под автоисправление
            self._manual_word = True
        self._typed_after_word = 0
        # результат доступен для отмены горячей клавишей (Ctrl+Z)
        self._last_applied = (word, mirror, lang, mirror_lang, None, None, tail)
        self._applied_active_word = active_word
        self._typed_since_fix = 0
        self.stats["fixes"] += 1
        self._fix_logs.put(f"раскладка слова: {word!r} -> {mirror!r} ({mirror_lang})")
        return True

    # ---------- настройки и горячая клавиша отмены ----------

    def _apply_hotkey(self):
        spec = parse_hotkey(self.config.get("undo_hotkey", "ctrl+z"))
        if spec is None:
            self._undo_mods = frozenset()
            self._undo_vk = None
        else:
            self._undo_mods, base = spec
            self._undo_vk = _base_to_vk(base)
        spec = parse_hotkey(self.config.get("switch_hotkey", "ctrl+shift+f"))
        if spec is None:
            self._switch_mods = frozenset()
            self._switch_vk = None
        else:
            self._switch_mods, base = spec
            self._switch_vk = _base_to_vk(base)

    def _refresh_config(self):
        """Перечитать config.json (только из рабочего потока, не из хука)."""
        if not callable(self._config_source):
            return
        now = time.time()
        if now - self._config_at < CONFIG_TTL:
            return
        self._config_at = now
        try:
            cfg = self._config_source()
        except Exception:
            return
        if isinstance(cfg, dict):
            self.config = cfg
            self._apply_hotkey()

    def refresh_now(self):
        """Немедленно перечитать настройки (окно «Настройки» жмёт «Применить»)."""
        self._config_at = 0.0
        self._refresh_config()

    def _sync_layout(self):
        """Перечитать раскладку фокусного окна; обновить intent при смене.

        Вызывается: на keyup модификатора (пользователь переключил раскладку
        комбинацией Alt+Shift / Ctrl+Shift), на обычной клавише (обычный путь),
        и из потока иконки (опрос: переключение горячими клавишами, смена
        раскладки средствами Windows). Намерение пользователя важнее
        автоматического языка последнего фикса.
        """
        lay = self._layout_code()
        if lay and lay != self.layout:
            self.layout = lay
            self.intent = lay

    def _mods_match(self, mods):
        """Нажаты ли ровно те модификаторы, что заданы для хоткея."""
        ctrl = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
        shift = bool(user32.GetAsyncKeyState(VK_SHIFT) & 0x8000)
        alt = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
        return (ctrl == ("Ctrl" in mods)
                and shift == ("Shift" in mods)
                and alt == ("Alt" in mods))

    def _undo_last_fix(self):
        """Ручная отмена последнего исправления (как Ctrl+Z в Punto Switcher).

        Откатываем, только если пользователь после исправления ничего не
        набрал (слово не изменилось). Иначе хоткей проходит приложению как
        обычная «отменить». Откат после Enter/Tab — штатному Ctrl+Z
        приложения: посимвольно стереть перевод строки надёжно нельзя
        (в нативных edit он занимает 2 символа).
        """
        act = self._last_applied
        if not act or self._typed_since_fix:
            return False
        word, fixed, typed_layout, _fixed_layout, term_vk, term_char, tail = act
        active_word = self._applied_active_word
        if term_vk is not None:
            return False
        # отмена тоже вызывается хоткеем с зажатыми модификаторами.
        # tail уже включает печатный терминатор, который напечатала пачка
        # при исправлении, -- отдельно его больше не дописываем.
        release_modifiers()
        self._replace_word(fixed, word, tail, None, None)
        if typed_layout and typed_layout != self.layout:
            switch_layout(typed_layout)
            self.layout = typed_layout
            self.intent = typed_layout
        self._last_applied = None
        self._applied_active_word = False
        self._typed_since_fix = 0
        # на экране снова набранное слово: оно и есть «последнее»
        self._last_word = word
        self._last_word_tail = tail
        if active_word:
            # откат смены раскладки НЕзаконченного слова: вернуть его в буфер,
            # иначе продолжение набора попадёт в старое (переведённое) слово
            self.word = list(word)
            self._manual_word = True
        self._typed_after_word = 0
        self._fix_logs.put(f"отменено исправление: {fixed!r} -> {word!r}")
        return True

    # ---------- обработчик хука ----------

    def _on_key(self, ncode, msg, lparam):
        try:
            if ncode == HC_ACTION and msg in (WM_KEYUP, WM_SYSKEYUP):
                # keyup терминатора, который мы съели на keydown, тоже съедаем
                if (self._swallow_vk is not None
                        and lparam.contents.vkCode == self._swallow_vk):
                    self._swallow_vk = None
                    return 1
                if lparam.contents.vkCode in (VK_SHIFT, VK_CONTROL, VK_MENU,
                                              VK_CAPITAL, VK_LWIN, VK_RWIN):
                    # отпустили модификатор / Caps Lock: Alt+Shift, Ctrl+Shift,
                    # Win+Space (переключатель раскладки Windows) или Caps
                    # (на некоторых машинах он и есть переключатель раскладки,
                    # см. HKCU\Keyboard Layout\Toggle) уже успели сменить
                    # раскладку - перечитываем её, чтобы иконка-флаг поменялась
                    # СРАЗУ, а не на следующей напечатанной клавише
                    self._sync_layout()
                return self._pass(ncode, msg, lparam)
            if ncode == HC_ACTION and msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
                kb = lparam.contents
                self.stats["keys"] += 1
                if kb.flags & LLKHF_INJECTED:
                    extra = ctypes.cast(kb.dwExtraInfo, ctypes.c_void_p).value or 0
                    if extra == INJECTED_MAGIC:
                        return self._pass(ncode, msg, lparam)
                if kb.vkCode in (VK_SHIFT, VK_CONTROL, VK_MENU, VK_ESCAPE):
                    return self._pass(ncode, msg, lparam)
                # горячая клавиша отмены последнего исправления
                if self._undo_vk is not None and kb.vkCode == self._undo_vk:
                    ok_mods = self._mods_match(self._undo_mods)
                    ok_undo = ok_mods and self._undo_last_fix()
                    if not ok_undo and self.config.get("debug"):
                        self._fix_logs.put(
                            f"hotkey: mods={ok_mods} typed_since_fix={self._typed_since_fix} "
                            f"applied={bool(self._last_applied)}"
                        )
                    if ok_undo:
                        return 1              # съели: откатили своё исправление
                # горячая клавиша ручной смены раскладки последнего слова
                if self._switch_vk is not None and kb.vkCode == self._switch_vk:
                    # раскладку перечитываем ДО перепечатки: hotkey мог прийти
                    # после Alt+Shift, а слово на экране — из прошлой раскладки
                    self._sync_layout()
                    ok_mods = self._mods_match(self._switch_mods)
                    ok_switch = ok_mods and self._switch_last_word_layout()
                    if not ok_switch and self.config.get("debug"):
                        self._fix_logs.put(
                            f"hotkey switch: mods={ok_mods} last_word={self._last_word!r} "
                            f"tail={self._last_word_tail!r} typed_after={self._typed_after_word}"
                        )
                    if ok_switch:
                        return 1              # съели: перепечатали слово зеркалом
                lay = self._layout_code()
                if lay and lay != self.layout:
                    self.layout = lay
                    self.intent = lay
                if kb.vkCode == VK_BACK:
                    if self.word:
                        self.word.pop()
                    self._typed_since_fix += 1
                    self._typed_after_word += 1
                    return self._pass(ncode, msg, lparam)
                if kb.vkCode in (VK_RETURN, VK_TAB):
                    self._typed_since_fix += 1
                    self._typed_after_word += 1
                    action = self._finish_word(terminator_vk=kb.vkCode)
                    if action:
                        self._swallow_vk = kb.vkCode
                        self._apply_fix(action)
                        return 1
                    return self._pass(ncode, msg, lparam)
                if self._in_excluded_app():
                    return self._pass(ncode, msg, lparam)
                if kb.vkCode == VK_PACKET:
                    # KEYEVENTF_UNICODE: символ лежит в scanCode (VK_PACKET)
                    ch = chr(kb.scanCode & 0xFFFF)
                else:
                    ch = self._to_unicode(kb)
                if ch is None:
                    return self._pass(ncode, msg, lparam)
                self._typed_since_fix += 1
                self._typed_after_word += 1
                if ch in WORD_TERMINATORS:
                    action = self._finish_word(terminator_char=ch)
                    if action:
                        self._swallow_vk = kb.vkCode
                        self._apply_fix(action)
                        return 1
                elif lang_of_chars(ch) is not None:
                    # НЕ приводим к нижнему регистру: при принудительной
                    # транслитерации хоткеем apply_case() переносит регистр
                    # исходного слова на зеркало ("Print" -> "Зкште",
                    # "PRINT" -> "ЗКШТЕ"). Decide/словари сами делают lower().
                    self.word.append(ch)
                elif ch in WORD_INNER:
                    self.word.append(ch)
                else:
                    self._finish_word()
        except Exception:                   # хук не должен ронять приложение
            import traceback

            self._fix_logs.put(
                "ошибка в хуке:\n" + traceback.format_exc()
            )
            self.word = []
            self._manual_word = False
        return self._pass(ncode, msg, lparam)

    @staticmethod
    def _pass(ncode, msg, lparam):
        return user32.CallNextHookEx(None, ncode, msg, lparam)

    # ---------- жизненный цикл ----------

    def _log_worker(self):
        """Пишет строки лога, накопленные хуком (в колбэке I/O быть не должно),
        и перечитывает настройки из config.json."""
        while self._running:
            self._refresh_config()
            try:
                line = self._fix_logs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.log(line)
            except Exception:
                pass

    def start(self):
        self._running = True
        self._worker = threading.Thread(target=self._log_worker, daemon=True)
        self._worker.start()
        self._hook_cb = HOOKPROC(self._on_key)
        self.hook = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, self._hook_cb, kernel32.GetModuleHandleW(None), 0
        )
        if not self.hook:
            raise RuntimeError("не удалось установить WH_KEYBOARD_LL")
        self.log("хук клавиатуры установлен")

    def stop(self):
        if self.hook:
            user32.UnhookWindowsHookEx(self.hook)
            self.hook = None
            self.log("хук снят")
        self._running = False
