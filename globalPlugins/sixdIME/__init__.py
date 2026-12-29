# -*- coding: UTF-8 -*-
# 6d-IME — 六點點字輸入 NVDA globalPlugin  v10l
# 完全重寫，以 v6b 為基礎，整合所有修正
#
# 架構說明：
#   注音模式：Phn.tbl 查表 → SendInput 送大千鍵
#   標點模式：buf空時累積格序列，空白鍵確認送出（雙格序列按第二格立即送）
#   comp8/UEB-G2：brailleInput.handler.input(dots) 直接呼叫
#
# 標點設計（完全採用 BrlIMEHelper bopomofo.json 的格序列）：
#   雙格→立即送出：：「」『』《》—
#   單格+空白：，、。；（）！？【】〈〉…
#
# 標點衝突解法：
#   標點路徑只在「_brl_buf 空白」時啟動
#   若格序列中途出現注音格（有 Phn.tbl 命中）→ 轉注音邏輯
#   調號格遇到時：先清標點序列，再處理調號

from __future__ import unicode_literals

import ctypes
import ctypes.wintypes
import json
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request
import winsound

import addonHandler
import brailleInput
import config
import globalPluginHandler
import gui
import louis
import queueHandler
import speech
import ui
import inputCore
import keyboardHandler
import winInputHook
import wx

from brailleTables import getTable as getBRLtable
from logHandler import log

from . import tsf


# ═══════════════════════════════════════════════════════════
# 模式常數
# ═══════════════════════════════════════════════════════════
MODE_BOPOMOFO   = 0
MODE_BRL_UNICODE= 1   # 直接輸出 Unicode 點字字元 ⠀-⠿
MODE_COMP8      = 2
MODE_UEB_G1     = 3
MODE_UEB_G2     = 4
MODE_SUODIAN    = 5   # 縮點：聲調用點7、點8、空白加在最後一方
# 縮點：完整的字後面還可能接（進階打法 138 是「各」，接韻母就是輕聲字的聲母；138＋空白是輕聲「個」）時，
# 最多等這麼久看下一個動作，逾時照現在的寫法送出
SD_HOLD_SECONDS = 0.5

_NO_PENDING = object()   # _pending_mode：沒有排定中的模式切換

_MODE_NAMES = {
    None:             '一般輸入法',
    MODE_BOPOMOFO:    '注音點字',
    MODE_BRL_UNICODE: '黑點點字',
    MODE_COMP8:       '電腦點字',
    MODE_UEB_G1:      'UEB一級',
    MODE_UEB_G2:      'UEB二級',
    MODE_SUODIAN:     '縮點',
}
_MODE_TABLES = {
    MODE_COMP8:  'en-us-comp8-ext.utb',
    MODE_UEB_G1: 'en-ueb-g1.ctb',
    MODE_UEB_G2: 'en-ueb-g2.ctb',
}
# toggle 循環的完整順序（含 None = 一般輸入法，放最前面）
_ALL_MODES_WITH_OFF = [None, MODE_BOPOMOFO, MODE_SUODIAN, MODE_BRL_UNICODE, MODE_COMP8, MODE_UEB_G1, MODE_UEB_G2]
# 需要 IME 切換和 table 切換的模式
_ENG_MODES = frozenset({MODE_COMP8, MODE_UEB_G1, MODE_UEB_G2})
# 送大千鍵給微軟注音的模式
_ZH_MODES = frozenset({MODE_BOPOMOFO, MODE_SUODIAN})


# ═══════════════════════════════════════════════════════════
# Nemeth 查表（comp8 子模式用）
# 啟動時從 nemethdefs.cti parse，邊界 0 剝除
# ═══════════════════════════════════════════════════════════
_NEMETH: dict = {}
_NEMETH_MAX_LEN: int = 1

def _build_nemeth_table(cti_path: str) -> None:
    global _NEMETH, _NEMETH_MAX_LEN
    import re as _re

    def _dotstr_to_bits(s):
        bits = 0
        for ch in s:
            if ch.isdigit():
                d = int(ch)
                if d == 0 or d > 6:
                    return None
                bits |= (1 << (d - 1))
        return bits

    def _strip_zeros(key):
        lst = list(key)
        while lst and lst[0] == 0: lst.pop(0)
        while lst and lst[-1] == 0: lst.pop()
        return tuple(lst)

    table = {}
    try:
        with open(cti_path, encoding='utf-8', errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                m = _re.match(
                    r'^(math|sign|digit|letter|punctuation)\s+(\S+)\s+(\S+)',
                    line)
                if not m:
                    continue
                char_tok, dot_tok = m.group(2), m.group(3)
                if _re.match(r'^\\[xX][0-9a-fA-F]+$', char_tok):
                    try: ch = chr(int(char_tok[2:], 16))
                    except ValueError: continue
                elif len(char_tok) == 1:
                    ch = char_tok
                else:
                    continue
                parts = dot_tok.split('-')
                cell_bits = []
                skip = False
                for p in parts:
                    if p == 'a': cell_bits.append(0); continue
                    b = _dotstr_to_bits(p)
                    if b is None: skip = True; break
                    cell_bits.append(b)
                if skip:
                    continue
                key = _strip_zeros(tuple(cell_bits))
                if not key:
                    continue
                if key not in table:
                    table[key] = ch
    except Exception:
        log.error('6d-IME: 無法 parse nemethdefs.cti', exc_info=True)

    # 手動補充／覆蓋（優先於 cti 定義）
    _NEMETH_EXTRA = {
        (24, 40, 33): '°',   # 45-46-16  度
        (40, 2):      '>',   # 46-2      大於
        (16, 5):      '<',   # 5-13      小於
        (40, 5):      '=',   # 46-13     等於（覆蓋 κ，κ 改走選單）
    }
    table.update(_NEMETH_EXTRA)

    _NEMETH = table
    _NEMETH_MAX_LEN = max((len(k) for k in table), default=1)



# ═══════════════════════════════════════════════════════════
_NABCC = list(" a1b'k2l@cif/msp\"e3h9o6r\\djg>ntq,*5<-u8v.%[$+x!&;:4|0z7(_?w]#y)=")

# 大千鍵位 → 注音符號（縮點模式念聲母用）
_DAQIAN_TO_BPMF = dict(zip('1qaz2wsxedcrfv5tgbyhnujm8ik,9ol.0p;/-',
                           'ㄅㄆㄇㄈㄉㄊㄋㄌㄍㄎㄏㄐㄑㄒㄓㄔㄕㄖㄗㄘㄙㄧㄨㄩㄚㄛㄜㄝㄞㄟㄠㄡㄢㄣㄤㄥㄦ'))


# ═══════════════════════════════════════════════════════════
# 注音調號（五單鍵）
# ═══════════════════════════════════════════════════════════
_TONE_DIRECT = {
    4:  ' ',   # s → 第1聲
    2:  '6',   # d → ˊ 第2聲
    8:  '3',   # j → ˇ 第3聲
    16: '4',   # k → ˋ 第4聲
}
_BITS1_TONE = '7'   # f(bits=1) + buf有內容 → 輕聲


# ═══════════════════════════════════════════════════════════
# 標點序列表（完全採用 BrlIMEHelper 格序列）
#
# 規則：
#   雙格序列 → 輸入第二格後立即送出（不需空白）
#   單格序列 → 格 + 空白鍵 → 送出
#   有衝突的格（如 21=ㄅ前綴）由 _try_punct_or_bopo 決定走哪條路
#
# bits 對應：
#   ⠆ = 點2+3 = bits=6     ⠠ = 點6   = bits=32
#   ⠤ = 點3+6 = bits=36    ⠰ = 點5+6 = bits=48
#   ⠒ = 點2+5 = bits=18    ⠹ = 點1+4+5+6 = bits=57
#   ⠇ = 點1+2+3 = bits=7   ⠕ = 點1+3+5 = bits=21
#   ⠪ = 點2+4+6 = bits=42  ⠽ = 點1+3+4+5+6 = bits=61
#   ⠣ = 點1+2+6 = bits=35  ⠜ = 點3+4+5 = bits=28
#   ⠯ = 點1+2+3+4+6 = bits=47
#   ⠝ = 點1+3+4+5 = bits=29 ← 也是？
# ═══════════════════════════════════════════════════════════
_PUNCT_SEQ = {
    # 單格 + 空白 → 送標點
    (6,):   '，',   # ⠆⠀
    (32,):  '、',   # ⠠⠀
    (36,):  '。',   # ⠤⠀  （也是 」 第一格：⠤⠆）
    (48,):  '；',   # ⠰⠀  （也是 「 第一格：⠰⠤）
    (7,):   '！',   # ⠇⠀
    (57,):  '？',   # ⠹⠀
    (21,):  '）',   # ⠕⠀
    (42,):  '（',   # ⠪⠀
    (61,):  '】',   # ⠽⠀
    (47,):  '【',   # ⠯⠀
    (35,):  '〈',   # ⠣⠀
    (28,):  '〉',   # ⠜⠀
    # 雙格 → 立即送出（輸入第二格後馬上輸出）
    (18, 18):   '：',   # ⠒⠒
    (48, 36):   '「',   # ⠰⠤
    (36,  6):   '」',   # ⠤⠆
    (38, 38):   '『',   # ⠦⠦  點2+3+6 × 2
    (52, 52):   '』',   # ⠴⠴  點3+5+6 × 2
    (35, 35):   '《',   # ⠣⠣
    (28, 28):   '》',   # ⠜⠜
    (16,  2):   '—',   # ⠐⠂  點5 + 點2
}

# 前綴集合（加速判斷）
_PUNCT_PREFIXES = set()
for _k in _PUNCT_SEQ:
    for _i in range(1, len(_k) + 1):
        _PUNCT_PREFIXES.add(_k[:_i])

# 立即送出規則：雙格（或更多格）序列輸入最後一格後立即送出，不等空白
# 單格序列：需等空白鍵確認
# 實作：直接用 len(key) >= 2 判斷，無需預計算
_PUNCT_IMMEDIATE: set = frozenset(k for k in _PUNCT_SEQ if len(k) >= 2)


# ═══════════════════════════════════════════════════════════
# 六點鍵 掃描碼（實體鍵位置）→ bitmask
#
# 用掃描碼（scan code）而非虛擬鍵（VK）比對：VK 是作業系統依「目前作用中
# 的鍵盤配置」把掃描碼翻譯出來的結果，若使用者切到中文（注音）鍵盤配置，
# 物理上的 F 鍵可能被翻成完全不同的 VK（實測翻成數字鍵 2 的 VK），導致
# 只認 VK 的比對永遠抓不到。掃描碼代表鍵盤上的實體位置，不受作用中配置
# 影響，才是這種「抓實體按鍵」場景該用的依據。數值取自標準 PS/2 Set 1
# 掃描碼，與下面 _DAQIAN_KEY 表中同一批鍵的 scan 值一致。
# ═══════════════════════════════════════════════════════════
_BRL_KEY_SCAN = {
    0x21: 1 << 0,   # F = 點1
    0x20: 1 << 1,   # D = 點2
    0x1F: 1 << 2,   # S = 點3
    0x24: 1 << 3,   # J = 點4
    0x25: 1 << 4,   # K = 點5
    0x26: 1 << 5,   # L = 點6
}
SCAN_SPACE = 0x39
SCAN_A     = 0x1E   # A = 點7（Backspace）
SCAN_SEMI  = 0x27   # ; = 點8（Enter）
VK_SPACE = 0x20

# 按住空白、點一下點1／4／3／6 → 上下左右（跟 NVDA 對多數點字顯示器的預設相同），只有電腦鍵盤用
_ARROW_DOTS = {1 << 0: 'upArrow', 1 << 3: 'downArrow', 1 << 2: 'leftArrow', 1 << 5: 'rightArrow'}
# 按住空白、按點3456／點146 → nemethWord 的輸入框／念算式（跟它在點字顯示器上的快速鍵相同），只有電腦鍵盤用
_NEMETH_WORD_DOTS = {0b111100: 'NVDA+alt+w', 0b101001: 'NVDA+alt+shift+w'}
_NEMETH_WORD_APPS = {'winword', 'soffice'}


def _nemeth_word_ready():
    """nemethWord 有在執行，而且焦點在 Word 或 LibreOffice。"""
    try:
        import api
        if api.getFocusObject().appModule.appName not in _NEMETH_WORD_APPS:
            return False
        return any(type(p).__module__.split('.')[-1] == 'nemethWord'
                   for p in list(globalPluginHandler.runningPlugins))
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════
# 大千鍵位（VK, scan）
# ═══════════════════════════════════════════════════════════
_DAQIAN_KEY = {
    '1':(0x31,0x02), '2':(0x32,0x03), '3':(0x33,0x04),
    '4':(0x34,0x05), '5':(0x35,0x06), '6':(0x36,0x07),
    '7':(0x37,0x08), '8':(0x38,0x09), '9':(0x39,0x0A),
    '0':(0x30,0x0B),
    'q':(0x51,0x10), 'w':(0x57,0x11), 'e':(0x45,0x12),
    'r':(0x52,0x13), 't':(0x54,0x14), 'y':(0x59,0x15),
    'u':(0x55,0x16), 'i':(0x49,0x17), 'o':(0x4F,0x18),
    'p':(0x50,0x19),
    'a':(0x41,0x1E), 's':(0x53,0x1F), 'd':(0x44,0x20),
    'f':(0x46,0x21), 'g':(0x47,0x22), 'h':(0x48,0x23),
    'j':(0x4A,0x24), 'k':(0x4B,0x25), 'l':(0x4C,0x26),
    'z':(0x5A,0x2C), 'x':(0x58,0x2D), 'c':(0x43,0x2E),
    'v':(0x56,0x2F), 'b':(0x42,0x30), 'n':(0x4E,0x31),
    'm':(0x4D,0x32),
    '-':(0xBD,0x0C), '=':(0xBB,0x0D),
    '[':(0xDB,0x1A), ']':(0xDD,0x1B),
    ';':(0xBA,0x27), "'":(0xDE,0x28),
    ',':(0xBC,0x33), '.':(0xBE,0x34), '/':(0xBF,0x35),
    '`':(0xC0,0x29), '\\':(0xDC,0x2B),
    ' ':(0x20,0x39),
}


# ═══════════════════════════════════════════════════════════
# SendInput（繞過 NVDA inputCore，直接送 VK 給前景視窗）
# ═══════════════════════════════════════════════════════════
_INPUT_KEYBOARD    = 1
_KEYEVENTF_KEYUP   = 0x0002
_KEYEVENTF_UNICODE = 0x0004

class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ('wVk',         ctypes.wintypes.WORD),
        ('wScan',       ctypes.wintypes.WORD),
        ('dwFlags',     ctypes.wintypes.DWORD),
        ('time',        ctypes.wintypes.DWORD),
        ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong)),
    ]

class _INPUT_UNION(ctypes.Union):
    _fields_ = [('ki', _KEYBDINPUT), ('_pad', ctypes.c_byte * 28)]

class _INPUT(ctypes.Structure):
    _fields_ = [('type', ctypes.wintypes.DWORD), ('union', _INPUT_UNION)]

def _send_vk(vk: int, scan: int):
    inputs = (_INPUT * 2)()
    for i, flags in enumerate([0, _KEYEVENTF_KEYUP]):
        inputs[i].type = _INPUT_KEYBOARD
        inputs[i].union.ki.wVk   = vk
        inputs[i].union.ki.wScan = scan
        inputs[i].union.ki.dwFlags = flags
    ctypes.windll.user32.SendInput(2, inputs, ctypes.sizeof(_INPUT))


# 空白＋點8 只在瀏覽器（含 ViTools 桌面版）送 Ctrl+Shift+Enter，給網頁當快速鍵用
# （例如點字樂譜練習的「從頭播放」）；其他程式不攔，避免 Word 插入分欄符號之類的副作用。
_BROWSER_APPS = {'chrome', 'msedge', 'firefox', 'brave', 'opera', 'vivaldi', 'vitools'}


def _in_browser():
    try:
        import api
        return api.getFocusObject().appModule.appName in _BROWSER_APPS
    except Exception:
        return False


def _send_ctrl_shift_enter():
    from keyboardHandler import KeyboardInputGesture
    KeyboardInputGesture.fromName('control+shift+enter').send()


def _send_enter_bypass_ime():
    """同步：暫時解除前景視窗 IME → 送 VK_RETURN → 恢復 IME。
    在 WH_KEYBOARD_LL hook callback 中直接呼叫（同步），
    確保 IME 在 Enter 送出前已解除，不會產生注音組字框。
    """
    _IACE_DEFAULT         = 0x01
    _IACE_IGNORENOCONTEXT = 0x10
    imm32 = ctypes.windll.imm32
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if hwnd:
        imm32.ImmAssociateContextEx(hwnd, None, _IACE_IGNORENOCONTEXT)
    # 送 VK_RETURN
    inputs = (_INPUT * 2)()
    inputs[0].type = _INPUT_KEYBOARD
    inputs[0].union.ki.wVk   = 0x0D   # VK_RETURN
    inputs[0].union.ki.wScan = 0x1C
    inputs[0].union.ki.dwFlags = 0    # 普通按下（IME 已解除，不會組字）
    inputs[1].type = _INPUT_KEYBOARD
    inputs[1].union.ki.wVk   = 0x0D
    inputs[1].union.ki.wScan = 0x1C
    inputs[1].union.ki.dwFlags = _KEYEVENTF_KEYUP
    user32.SendInput(2, inputs, ctypes.sizeof(_INPUT))
    # 恢復 IME
    if hwnd:
        imm32.ImmAssociateContextEx(hwnd, None, _IACE_DEFAULT)


def _send_unicode_chars(text: str):
    """用 KEYEVENTF_UNICODE 直接送 Unicode 字元給前景視窗，完全繞過 IME。
    wVk=0, wScan=codepoint，搭配 KEYEVENTF_UNICODE。
    注意：BMP 以外的字元需拆成 surrogate pair，但點字輸出都在 BMP 內，不需處理。
    """
    if not text:
        return
    n = len(text)
    inputs = (_INPUT * (n * 2))()
    idx = 0
    for ch in text:
        code = ord(ch)
        for flags in (0, _KEYEVENTF_KEYUP):
            inputs[idx].type = _INPUT_KEYBOARD
            inputs[idx].union.ki.wVk    = 0
            inputs[idx].union.ki.wScan  = code
            inputs[idx].union.ki.dwFlags = _KEYEVENTF_UNICODE | flags
            idx += 1
    ctypes.windll.user32.SendInput(n * 2, inputs, ctypes.sizeof(_INPUT))


# ═══════════════════════════════════════════════════════════
# Phn.tbl 載入
# ═══════════════════════════════════════════════════════════
def _load_phn_tbl(path):
    result = {}
    try:
        raw = open(path, 'rb').read().decode('utf-8', errors='replace')
        raw = raw.replace('\x1a','').replace('\r\n','\n').replace('\r','\n')
        lines = [l for l in raw.split('\n') if l]
        for i in range(0, len(lines)-2, 3):
            brl, key, mask = lines[i], lines[i+1], lines[i+2]
            if brl:
                result[brl] = (key, mask)
    except Exception:
        log.error("6d-IME: 無法載入 Phn.tbl", exc_info=True)
    return result


def _load_suodian_tbl(path):
    """縮點表（tools/build_suodian.py 產生）：{((點, 有沒有空白), ...): 大千鍵位}，以及所有前綴。"""
    table, prefixes = {}, set()
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                if line.startswith('#') or '\t' not in line:
                    continue
                dots, keys = line.rstrip('\n').split('\t', 1)
                seq = []
                for part in dots.split('-'):
                    bits = 0
                    for ch in part.replace('0', ''):
                        bits |= 1 << (int(ch) - 1)
                    seq.append((bits, '0' in part))
                seq = tuple(seq)
                table[seq] = keys
                for i in range(1, len(seq)):
                    prefixes.add(seq[:i])
    except Exception:
        log.error("6d-IME: 無法載入 suodian.tbl", exc_info=True)
    return table, prefixes


# ═══════════════════════════════════════════════════════════
# 偏好設定對話框
# ═══════════════════════════════════════════════════════════
class TogglePrefsDialog(wx.Dialog):
    """選擇空白＋點456 循環中包含哪些點字模式（不含一般輸入法）"""

    def __init__(self, parent, enabled_modes):
        super().__init__(parent, title='豪點輸入法：模式選擇',
                         style=wx.DEFAULT_DIALOG_STYLE)
        self._result = list(enabled_modes)
        sizer = wx.BoxSizer(wx.VERTICAL)
        label = wx.StaticText(self, label='選擇空白＋點456 循環中包含的點字模式（至少一個）：')
        sizer.Add(label, 0, wx.ALL, 8)
        self._checks = {}
        for mode in _ALL_MODES_WITH_OFF:
            if mode is None:
                continue   # 一般輸入法不加入循環，由 Ctrl+NVDA+7 控制
            cb = wx.CheckBox(self, label=_MODE_NAMES[mode])
            cb.SetValue(mode in enabled_modes)
            self._checks[mode] = cb
            sizer.Add(cb, 0, wx.LEFT | wx.RIGHT, 16)
        btn_sizer = wx.StdDialogButtonSizer()
        ok_btn = wx.Button(self, wx.ID_OK)
        ok_btn.SetDefault()
        btn_sizer.AddButton(ok_btn)
        btn_sizer.AddButton(wx.Button(self, wx.ID_CANCEL))
        btn_sizer.Realize()
        sizer.Add(btn_sizer, 0, wx.ALL | wx.ALIGN_RIGHT, 8)
        self.SetSizer(sizer)
        sizer.Fit(self)
        self.Bind(wx.EVT_BUTTON, self._on_ok, id=wx.ID_OK)

    def _on_ok(self, evt):
        selected = [m for m, cb in self._checks.items() if cb.GetValue()]
        if len(selected) < 1:
            wx.MessageBox('請至少選擇一個模式。', '提示', wx.OK | wx.ICON_WARNING, self)
            return
        self._result = selected
        self.EndModal(wx.ID_OK)

    @property
    def result(self):
        return self._result


# ═══════════════════════════════════════════════════════════
# 檢查更新
# ═══════════════════════════════════════════════════════════
GITHUB_LATEST_API = "https://api.github.com/repos/hurthuang/6d-IME/releases/latest"
_UPDATE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/vnd.github+json",
}


def _parse_version(v):
    nums = [int(p) for p in re.findall(r'\d+', v)]
    nums += [0] * (4 - len(nums))
    return tuple(nums[:4])


def _current_version():
    try:
        return addonHandler.getCodeAddon().manifest.get("version", "0")
    except Exception:
        return "0"


def _from_store():
    """從 NVDA 附加元件商店安裝的，NVDA 會在 addons 資料夾放「<名稱>.json」；這時更新交給商店，不自己查 GitHub。"""
    try:
        return os.path.isfile(addonHandler.getCodeAddon().path + ".json")
    except Exception:
        return False

def _check_update_worker(silent=False):
    """silent=True 用於開機自動檢查：沒有新版本時完全不提示，避免每次啟動都念一次。"""
    if _from_store():
        if not silent:
            wx.CallAfter(ui.message, "這個附加元件是從 NVDA 附加元件商店安裝的，請到附加元件商店更新。")
        return
    current = _current_version()
    req = urllib.request.Request(GITHUB_LATEST_API, headers=_UPDATE_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        if not silent:
            wx.CallAfter(ui.message, f"檢查更新失敗：{e}")
        return

    latest = data.get("tag_name", "").lstrip("vV")
    if _parse_version(latest) <= _parse_version(current):
        if not silent:
            wx.CallAfter(ui.message, f"目前已是最新版本（v{current}）。")
        return

    asset_url = None
    for asset in data.get("assets", []):
        if asset.get("name", "").endswith(".nvda-addon"):
            asset_url = asset.get("browser_download_url")
            break
    release_url = data.get("html_url", "https://github.com/hurthuang/6d-IME/releases")
    wx.CallAfter(_prompt_update, latest, current, asset_url, release_url)


def _prompt_update(latest, current, asset_url, release_url):
    """在主執行緒彈出確認對話框；使用者按是才下載並開啟安裝。"""
    if not asset_url:
        ui.browseableMessage(
            f"有新版本可更新：v{latest}（目前使用：v{current}）\n\n下載頁面：\n{release_url}",
            "6d-IME 有新版本",
        )
        return
    result = gui.messageBox(
        f"發現新版本 v{latest}（目前使用：v{current}）。\n\n是否立即下載並安裝？",
        "6d-IME 有新版本",
        wx.YES_NO | wx.ICON_QUESTION,
    )
    if result == wx.YES:
        ui.message("正在下載更新…")
        threading.Thread(target=_download_and_install_worker, args=(asset_url,), daemon=True).start()


def _download_and_install_worker(asset_url):
    req = urllib.request.Request(asset_url, headers=_UPDATE_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read()
    except Exception as e:
        wx.CallAfter(ui.message, f"下載更新失敗：{e}")
        return

    tmp_path = os.path.join(tempfile.gettempdir(), "6dIME-update.nvda-addon")
    try:
        with open(tmp_path, "wb") as f:
            f.write(content)
    except Exception as e:
        wx.CallAfter(ui.message, f"儲存更新檔失敗：{e}")
        return

    # 交給系統開啟，觸發 NVDA 原生的附加元件安裝確認流程
    wx.CallAfter(os.startfile, tmp_path)


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    """
    6d-IME：六點點字多模式輸入

    注音標點輸入：
      雙格序列（如⠒⠒=：）→ 輸入第二格立即送出
      單格+空白（如⠕+空白=））→ 空白鍵確認
    """

    def __init__(self):
        super().__init__()
        plugin_dir = os.path.dirname(__file__)
        self._phn = _load_phn_tbl(os.path.join(plugin_dir, 'Phn.tbl'))
        log.info(f"6d-IME v10l: Phn.tbl {len(self._phn)} 筆")
        self._sd_table, self._sd_prefixes = _load_suodian_tbl(os.path.join(plugin_dir, 'suodian.tbl'))
        log.info(f"6d-IME: 縮點表 {len(self._sd_table)} 筆")
        self._sd_lock = threading.Lock()   # _sd_pending 會被鍵盤勾子執行緒和主執行緒存取
        self._sd_pending = None            # 等下一個動作的音節：(不加空白的大千鍵, 加空白的大千鍵)
        self._sd_pending_token = 0
        log.debug(f"6d-IME: 立即標點集合: {_PUNCT_IMMEDIATE}")

        self._mode            = None
        self._saved_brl_table = None
        self._ime_is_chinese  = None   # None=未知, True=中文, False=英數

        # 鍵盤模擬點字鍵的和弦狀態：空白鍵當第 9 個點字鍵，按的先後順序不影響結果
        self._dots_down     = 0       # 目前按著的點（bit 0–6）
        self._space_down    = False   # 空白鍵目前是否按下
        self._chord_dots    = 0       # 這次和弦累積的點
        self._chord_space   = False   # 這次和弦有沒有空白鍵
        self._chord_space_first = False   # 這次和弦的第一個點按下時，空白鍵已經按著
        self._chord_fired   = False   # 空白＋點組合已經執行過（避免放開時又送一次）

        # 進入注音模式時若自動切到微軟注音，記住原本的輸入法，離開 6d-IME 時切回去
        self._orig_ime = None
        self._pending_mode = _NO_PENDING

        # 注音緩衝
        self._brl_buf   = ''
        # 標點序列緩衝（只在 _brl_buf 空時使用）
        self._punct_buf = []
        # 剛送出音節的標誌：True 時 bits=1(f) 解讀為輕聲，False 時解讀為ㄓ前綴
        self._just_sent = False

        # 方案B：英文模式點字緩衝與 liblouis table 路徑
        # 用來在完全不觸發 IME 的情況下自行翻譯並送出文字
        # _eng_buf：int list，存 raw bits（對應 bufferBraille）
        # _eng_buf_text：已翻譯並送出的文字（對應 bufferText）
        # _eng_contracted：目前 table 是否為縮寫表（決定上字時機）
        self._eng_buf        = []   # List[int]
        self._eng_buf_text   = ''
        # _eng_start：_eng_buf 裡從這裡開始是還沒變成文字的方（組字區；縮寫表一律是 0）
        self._eng_start      = 0
        self._eng_contracted = False
        self._eng_table_path = []   # 傳給 louis.backTranslate 的 table 路徑清單

        # Nemeth 子模式（comp8 下 space+dots134 觸發）
        self._nemeth_sub: bool = False
        self._nemeth_buf: list = []  # List[int]

        # 啟動時 parse nemethdefs.cti
        _build_nemeth_table(os.path.join(plugin_dir, 'nemethdefs.cti'))
        log.info(f"6d-IME: Nemeth table {len(_NEMETH)} patterns, max_len={_NEMETH_MAX_LEN}")

        # 偏好：toggle 循環包含的模式，從 NVDA config 載入
        self._enabled_modes: list = self._load_enabled_modes()

        self._paused_by: set = set()   # 暫停豪點的附加元件（見 pause）

        self._old_kd = winInputHook.keyDownCallback
        self._old_ku = winInputHook.keyUpCallback
        winInputHook.keyDownCallback = self._on_key_down
        winInputHook.keyUpCallback   = self._on_key_up

        # 開機背景自動檢查一次更新，延遲幾秒避免搶在 NVDA 啟動流程前面；有新版才提示，沒有則靜默
        wx.CallLater(5000, lambda: threading.Thread(
            target=_check_update_worker, kwargs={"silent": True}, daemon=True
        ).start())

    def terminate(self):
        winInputHook.keyDownCallback = self._old_kd
        winInputHook.keyUpCallback   = self._old_ku
        self._restore_brl_table()
        self._restore_orig_ime(announce=False)

    # ── 給別的附加元件用：暫停／恢復 ─────────────────────────
    # 別的附加元件有自己收六點鍵的輸入框時（例：nemethWord 的 Nemeth 輸入框），
    # 呼叫 pause(名稱) 讓豪點暫時完全不動作：鍵盤、點字顯示器的點字鍵都放行，
    # 也不切輸入法；模式不變，全部 resume 後照原本的模式繼續。
    # 用法：p.pause('nemethWord') … p.resume('nemethWord')；p.isPaused() 查狀態。

    def pause(self, owner='other'):
        if not self._paused_by:
            self._reset_state()
            self._clear_handler_buf()
        self._paused_by.add(owner)
        log.debug(f'6d-IME: pause by {owner!r} → {self._paused_by!r}')

    def resume(self, owner='other'):
        self._paused_by.discard(owner)
        log.debug(f'6d-IME: resume by {owner!r} → {self._paused_by!r}')

    def isPaused(self):
        return bool(self._paused_by)

    # ── Config 持久化 ────────────────────────────────────
    _CFG_SECTION = '6dIME'
    _CFG_KEY     = 'enabledModes'
    _DEFAULT_MODES = [m for m in [0, 1, 2, 3, 4] if m is not None]  # 全部點字模式

    @classmethod
    def _ensure_config_section(cls):
        if cls._CFG_SECTION not in config.conf:
            config.conf[cls._CFG_SECTION] = {}

    def _load_enabled_modes(self) -> list:
        try:
            self._ensure_config_section()
            raw = config.conf[self._CFG_SECTION].get(self._CFG_KEY, '')
            if raw:
                modes = [int(x) for x in raw.split(',') if x.strip().lstrip('-').isdigit()]
                modes = [m for m in modes if m in (0, 1, 2, 3, 4, 5)]
                if modes:
                    return modes
        except Exception:
            log.debug('6d-IME: _load_enabled_modes 失敗', exc_info=True)
        return list(self._DEFAULT_MODES)

    def _save_enabled_modes(self):
        try:
            self._ensure_config_section()
            config.conf[self._CFG_SECTION][self._CFG_KEY] = ','.join(str(m) for m in self._enabled_modes)
        except Exception:
            log.debug('6d-IME: _save_enabled_modes 失敗', exc_info=True)

    # ── 模式切換 ──────────────────────────────────────────

    def _next_mode(self, reverse: bool = False):
        """計算下一個（或上一個）模式，回傳 mode 常數或 None（一般輸入法）。
        _enabled_modes 中可包含 None，直接在清單中循環（頭尾相接）。"""
        modes = self._enabled_modes
        if not modes:
            return None
        cur = self._effective_mode()
        if cur not in modes:
            # 目前模式不在清單中（例如剛開啟插件）：正向→第一個；反向→最後一個
            return modes[-1] if reverse else modes[0]
        idx = modes.index(cur)
        if reverse:
            return modes[idx - 1]           # idx==0 時取 modes[-1]（最後一個）
        else:
            return modes[(idx + 1) % len(modes)]

    def _effective_mode(self):
        """已排定但還沒切過去的模式優先（連按切換時要從排定的模式往下算）。"""
        return self._mode if self._pending_mode is _NO_PENDING else self._pending_mode

    def _schedule_mode(self, mode):
        self._pending_mode = mode
        wx.CallLater(150, self._flush_and_set_mode, mode)

    def script_toggle(self, gesture):
        """開啟/關閉六點輸入（Ctrl+NVDA+7）
        關閉時切到一般輸入法（None）；
        開啟時切到 _enabled_modes 中第一個點字模式。
        """
        if self._effective_mode() is not None:
            ui.message(_MODE_NAMES[None])
            self._schedule_mode(None)
        else:
            brl_modes = [m for m in self._enabled_modes if m is not None]
            if brl_modes:
                next_mode = brl_modes[0]
                ui.message(_MODE_NAMES[next_mode])
                self._schedule_mode(next_mode)
            else:
                ui.message('請先在偏好設定中選擇至少一個點字模式')

    script_toggle.__doc__ = '開啟或關閉六點輸入'
    script_toggle.category = '豪點輸入法'

    def script_toggle_cycle(self, gesture):
        """正向循環切換點字輸入模式（空白＋點456）"""
        brl_modes = [m for m in self._enabled_modes if m is not None]
        if not brl_modes:
            return
        cur = self._effective_mode()
        if cur not in brl_modes:
            next_mode = brl_modes[0]
        else:
            idx = brl_modes.index(cur)
            next_mode = brl_modes[(idx + 1) % len(brl_modes)]
        ui.message(_MODE_NAMES[next_mode])
        self._schedule_mode(next_mode)

    script_toggle_cycle.__doc__ = '切換到下一個點字輸入模式'
    script_toggle_cycle.category = '豪點輸入法'

    def script_toggle_reverse(self, gesture):
        """反向循環切換輸入模式"""
        next_mode = self._next_mode(reverse=True)
        ui.message(_MODE_NAMES[next_mode])
        self._schedule_mode(next_mode)

    script_toggle_reverse.__doc__ = '切換到上一個輸入模式'
    script_toggle_reverse.category = '豪點輸入法'

    def script_prefs(self, gesture):
        """開啟模式選擇偏好對話框"""
        def _show():
            dlg = TogglePrefsDialog(gui.mainFrame, self._enabled_modes)
            if dlg.ShowModal() == wx.ID_OK:
                self._enabled_modes = sorted(dlg.result, key=_ALL_MODES_WITH_OFF.index)
                self._save_enabled_modes()
                names = '、'.join(_MODE_NAMES[m] for m in self._enabled_modes)
                ui.message(f'已選擇：{names}')
            dlg.Destroy()
        wx.CallAfter(_show)

    script_prefs.__doc__ = '開啟豪點輸入法的模式設定'
    script_prefs.category = '豪點輸入法'

    # ── 點字顯示器的點字鍵 ──────────────────────────────────
    # NVDA 對所有點顯器送同一組手勢：bk:dots 收到單獨的點和單獨的空白；
    # 空白＋點是另外的手勢（bk:space+dot…），要個別綁定。
    # 只接管最少必要的空白＋點組合，其他留給點顯器原本的功能
    # （例如 Focus 的空白＋點456 原本是 Ctrl+End、空白＋點134 原本是 Alt）。

    def script_display_dots(self, gesture):
        """攔截點字顯示器的單獨點和單獨空白（bk:dots），路由到對應處理函式。
        一般輸入法模式下交回 NVDA 原本的點字輸入處理。
        """
        dots = getattr(gesture, 'dots', 0)
        space = getattr(gesture, 'space', False)
        if self._mode is None:
            # 一般輸入法模式：放行給 NVDA 原生處理
            import scriptHandler
            import globalCommands
            # bk:dots 也會攔到單獨的點7／點8，要交回 NVDA 原本的
            # 倒退刪除／Enter／轉譯，不然會被當成一格點字只念出點位。
            native = {
                0x40: globalCommands.commands.script_braille_eraseLastCell,
                0x80: globalCommands.commands.script_braille_enter,
                0xC0: globalCommands.commands.script_braille_translate,
            }.get(dots) if not space else None
            scriptHandler.queueScript(native or globalCommands.commands.script_braille_dots, gesture)
            return
        if space and not dots:
            queueHandler.queueFunction(queueHandler.eventQueue, self._process_space)
        elif dots:
            queueHandler.queueFunction(queueHandler.eventQueue, self._process_cell, dots)

    script_display_dots.category = '豪點輸入法'

    def script_display_cycle(self, gesture):
        """點顯器空白＋點456：六點輸入關閉時開啟，開啟時切換到下一個模式。
        長年的使用習慣，不論六點輸入開關都接管（會蓋掉點顯器原本的功能）。"""
        if self._effective_mode() is None:
            self.script_toggle(gesture)
        else:
            self.script_toggle_cycle(gesture)

    script_display_cycle.__doc__ = '點字顯示器：開啟六點輸入，或切換到下一個模式（空白＋點4568 也可以）'
    script_display_cycle.category = '豪點輸入法'

    def script_display_off(self, gesture):
        """點顯器空白＋點7：關閉六點輸入（六點輸入關閉時見 getScript，交回點顯器原本的功能）。"""
        if self._effective_mode() is not None:
            self.script_toggle(gesture)

    script_display_off.__doc__ = '點字顯示器：關閉六點輸入'
    script_display_off.category = '豪點輸入法'

    def script_display_space_dots(self, gesture):
        """點顯器空白＋任意點：縮點模式下是一方字（一聲、單方字輕聲）；其他模式見 getScript。"""
        self._space_chord(getattr(gesture, 'dots', 0))

    script_display_space_dots.__doc__ = '點字顯示器：縮點模式的空白＋點'
    script_display_space_dots.category = '豪點輸入法'

    def script_display_play(self, gesture):
        """點顯器空白＋點8：瀏覽器裡送 Ctrl+Shift+Enter（其他程式見 getScript，交回點顯器原本的功能）。"""
        _send_ctrl_shift_enter()

    script_display_play.__doc__ = '點字顯示器：在瀏覽器送出 Ctrl+Shift+Enter（例如點字樂譜練習從頭播放）'
    script_display_play.category = '豪點輸入法'

    def script_display_nemeth(self, gesture):
        """點顯器空白＋點134：電腦點字模式下進入 Nemeth 子模式（其他時候見 getScript）。"""
        queueHandler.queueFunction(queueHandler.eventQueue, self._nemeth_sub_enter)

    script_display_nemeth.__doc__ = '點字顯示器：電腦點字模式下進入 Nemeth 數學輸入'
    script_display_nemeth.category = '豪點輸入法'

    def getScript(self, gesture):
        if self._paused_by:
            return None
        script = super().getScript(gesture)
        # 空白＋點134 只在電腦點字模式接管；其他時候回傳 None，
        # NVDA 會接著交給點顯器原本的功能
        func = getattr(script, '__func__', None)
        if func is GlobalPlugin.script_display_nemeth and self._mode != MODE_COMP8:
            # 縮點模式下空白＋點134 是「摸」，其他模式交回點顯器原本的功能
            return self.script_display_space_dots if self._mode == MODE_SUODIAN else None
        # 空白＋任意點只在縮點模式接管
        if func is GlobalPlugin.script_display_space_dots and self._mode != MODE_SUODIAN:
            return None
        # 空白＋點7 只在六點輸入開著時接管
        if func is GlobalPlugin.script_display_off and self._effective_mode() is None:
            return None
        # 空白＋點8 只在瀏覽器接管
        if func is GlobalPlugin.script_display_play and not _in_browser():
            return None
        return script

    __gestures = {
        'kb:NVDA+control+7':          'toggle',          # 開/關六點輸入
        'kb:NVDA+control+shift+7':    'toggle_reverse',  # 反向循環（保留）
        'kb:NVDA+control+8':          'prefs',
        'kb:NVDA+alt+shift+m':        'nemeth_menu',     # Nemeth 符號選單
        'bk:dots':                    'display_dots',    # 點顯器的單獨點、單獨空白
        'bk:space+dot4+dot5+dot6':    'display_cycle',   # 點顯器空白＋點456
        'bk:space+dot4+dot5+dot6+dot8': 'display_cycle', # 點顯器空白＋點4568（和空白＋點456 相同）
        'bk:space+dots':              'display_space_dots',  # 點顯器空白＋任意點（只在縮點模式）
        'bk:space+dot1+dot3+dot4':    'display_nemeth',  # 點顯器空白＋點134（只在電腦點字模式）
        'bk:space+dot7':              'display_off',     # 點顯器空白＋點7：關閉（只在六點輸入開著時）
        'bk:space+dot8':              'display_play',    # 點顯器空白＋點8：Ctrl+Shift+Enter（只在瀏覽器）
    }

    def script_nemeth_menu(self, gesture):
        """Nemeth 補充符號選單（Alt+Shift+NVDA+M）：分類 + Backspace 返回上層"""
        _CATEGORIES = [
            ('四則運算', [
                ('÷', '÷ 除號',    '⠨⠌'),
                ('×', '× 乘號',    '⠈⠡'),
                ('±', '± 正負號',  '⠬⠤'),
                ('−', '− 數學減號','⠤'),
                ('+', '+ 加號',    '⠬'),
                ('√', '√ 根號',    '—'),
                ('²', '² 平方上標','—'),
                ('³', '³ 立方上標','—'),
                ('°', '° 度',      '⠘⠨⠡'),
                ('∞', '∞ 無限大',  '⠠⠿'),
                ('π', 'π 圓周率',  '⠨⠏'),
            ]),
            ('比較關係', [
                ('=',  '= 等號',    '⠨⠅'),
                ('>',  '> 大於',    '⠨⠂'),
                ('<',  '< 小於',    '⠐⠅'),
                ('≥', '≥ 大於等於','⠨⠂⠱'),
                ('≤', '≤ 小於等於','⠐⠅⠱'),
                ('≠', '≠ 不等於',  '⠌⠨⠅'),
                ('≈', '≈ 約等於',  '⠈⠱⠈⠱'),
            ]),
            ('集合', [
                ('∈', '∈ 屬於',   '⠈⠑'),
                ('∉', '∉ 不屬於', '⠌⠈⠑'),
                ('∪', '∪ 聯集',   '⠨⠬'),
                ('∩', '∩ 交集',   '⠨⠩'),
                ('∅', '∅ 空集合', '⠸⠴'),
                ('⊂', '⊂ 子集',   '—'),
                ('⊃', '⊃ 超集',   '—'),
            ]),
            ('幾何', [
                ('∠', '∠ 角',    '⠫⠪'),
                ('°', '° 度',    '⠘⠨⠡'),
                ('△', '△ 三角形','⠫⠞'),
                ('○', '○ 圓',    '⠫⠉'),
                ('□', '□ 方形',  '⠫⠲'),
                ('⊥', '⊥ 垂直',  '⠫⠏'),
                ('∥', '∥ 平行',  '⠫⠇'),
            ]),
            ('邏輯推理', [
                ('∵', '∵ 因為',    '⠈⠌'),
                ('∴', '∴ 所以',    '⠠⠡'),
                ('→', '→ 右箭頭',  '⠫⠕'),
                ('⇒', '⇒ 推得',    '⠫⠶⠶⠕'),
                ('⇔', '⇔ 若且唯若','⠫⠪⠶⠶⠕'),
                ('∀', '∀ 全稱量詞','⠈⠿'),
                ('∃', '∃ 存在量詞','⠈⠷'),
            ]),
            ('希臘字母', [
                ('α', 'α alpha',  '⠨⠁'),
                ('β', 'β beta',   '⠨⠃'),
                ('γ', 'γ gamma',  '⠨⠛'),
                ('δ', 'δ delta',  '⠨⠙'),
                ('ε', 'ε epsilon','⠨⠑'),
                ('θ', 'θ theta',  '⠨⠹'),
                ('κ', 'κ kappa',  '—'),
                ('λ', 'λ lambda', '⠨⠇'),
                ('μ', 'μ mu',     '⠨⠍'),
                ('σ', 'σ sigma',  '⠨⠎'),
                ('ω', 'ω omega',  '⠨⠺'),
                ('Σ', 'Σ Sigma',  '—'),
                ('Δ', 'Δ Delta',  '—'),
                ('Π', 'Π Pi',     '—'),
            ]),
            ('微積分', [
                ('∂', '∂ 偏微分',  '⠈⠙'),
                ('∫', '∫ 積分',    '⠮'),
                ('∬', '∬ 二重積分','⠮⠮'),
                ('∇', '∇ nabla',   '⠨⠫'),
                ('∞', '∞ 無限大',  '⠠⠿'),
            ]),
        ]

        # 第八類：全部符號，從 _NEMETH 動態生成，按 key 長度再按 bits 排序
        _all_items = []
        for key, ch in sorted(_NEMETH.items(), key=lambda kv: (len(kv[0]), kv[0])):
            brl = ''.join(chr(0x2800 + b) for b in key)
            name = f'U+{ord(ch):04X} {ch}'
            _all_items.append((ch, name, brl))
        _CATEGORIES.append(('全部符號', _all_items))

        def _show():
            gui.mainFrame.prePopup()

            class NemethDialog(wx.Dialog):
                def __init__(self, parent):
                    super().__init__(parent, title='Nemeth 符號選單',
                                     style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
                    self._level   = 'cat'
                    self._cat_idx = 0
                    self._result  = None

                    self._listbox = wx.ListBox(self, style=wx.LB_SINGLE)
                    self._listbox.Bind(wx.EVT_KEY_DOWN, self._on_key)

                    # 隱形 OK button：接收 Enter 鍵（NVDA 環境唯一可靠做法）
                    self._ok_btn = wx.Button(self, wx.ID_OK, label='')
                    self._ok_btn.SetDefault()
                    self._ok_btn.Hide()
                    self.Bind(wx.EVT_BUTTON, self._on_ok_btn, id=wx.ID_OK)

                    sizer = wx.BoxSizer(wx.VERTICAL)
                    sizer.Add(self._listbox, 1, wx.EXPAND | wx.ALL, 8)
                    self.SetSizer(sizer)
                    self.SetSize((360, 420))
                    self.CentreOnParent()

                    self._show_cats(0)
                    self._listbox.SetFocus()

                def _on_ok_btn(self, event):
                    """Enter 鍵觸發（透過隱形 default button）"""
                    self._commit()

                def _show_cats(self, sel=0):
                    self._level = 'cat'
                    self.SetTitle('Nemeth 符號選單')
                    self._listbox.Set([cat for cat, _ in _CATEGORIES])
                    self._listbox.SetSelection(
                        min(sel, self._listbox.GetCount() - 1))

                def _show_syms(self, cat_idx, sel=0):
                    self._level   = 'sym'
                    self._cat_idx = cat_idx
                    cat_name, items = _CATEGORIES[cat_idx]
                    self.SetTitle(cat_name)
                    labels = [f'{name}\t{brl}' for _, name, brl in items]
                    self._listbox.Set(labels)
                    self._listbox.SetSelection(
                        min(sel, self._listbox.GetCount() - 1))

                def _on_char_hook(self, event):
                    event.Skip()

                def _on_key(self, event):
                    kc = event.GetKeyCode()
                    if kc == wx.WXK_SPACE:
                        self._commit()
                    elif kc == wx.WXK_RIGHT:
                        if self._level == 'cat':
                            self._commit()
                        else:
                            event.Skip()
                    elif kc in (wx.WXK_LEFT, wx.WXK_BACK):
                        if self._level == 'sym':
                            self._show_cats(self._cat_idx)
                        else:
                            self.EndModal(wx.ID_CANCEL)
                    elif kc == wx.WXK_ESCAPE:
                        self.EndModal(wx.ID_CANCEL)
                    else:
                        event.Skip()

                def _commit(self):
                    idx = self._listbox.GetSelection()
                    if idx == wx.NOT_FOUND:
                        return
                    if self._level == 'cat':
                        self._show_syms(idx)
                    else:
                        _, items = _CATEGORIES[self._cat_idx]
                        self._result = items[idx][0]
                        self.EndModal(wx.ID_OK)

            dlg = NemethDialog(gui.mainFrame)
            if dlg.ShowModal() == wx.ID_OK and dlg._result:
                ch = dlg._result
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    _send_unicode_chars, ch)
            dlg.Destroy()
            gui.mainFrame.postPopup()

        wx.CallAfter(_show)

    script_nemeth_menu.category = '豪點輸入法'

    def _flush_and_set_mode(self, mode):
        """flush 組字區後切換模式（由 wx.CallLater 延後呼叫）。"""
        self._flush_before_mode_change()
        wx.CallLater(70, self._set_mode_silent, mode)

    def _set_mode_silent(self, mode):
        """切換模式但不播報名稱（名稱已在呼叫前播報）。"""
        old = self._mode
        if self._pending_mode == mode:
            self._pending_mode = _NO_PENDING
        log.debug(f"6d-IME _set_mode_silent: {old!r} → {mode!r}")
        self._reset_state()
        self._clear_handler_buf()
        if mode is None:
            self._ime_set(chinese=True)
            self._restore_brl_table()
            self._restore_orig_ime()
            self._mode = None
            return
        if mode in _MODE_TABLES:
            try:
                new_tbl = getBRLtable(_MODE_TABLES[mode])
            except Exception:
                log.error(f"6d-IME: 找不到 {_MODE_TABLES[mode]}", exc_info=True)
                self._ime_set(chinese=True)
                return
            self._eng_table_path = [new_tbl.fileName]
            self._eng_contracted  = new_tbl.contracted
            if old not in _ENG_MODES:
                self._saved_brl_table = brailleInput.handler.table
            self._ime_set(chinese=False)
            brailleInput.handler.table = new_tbl
        elif mode == MODE_BRL_UNICODE:
            self._ime_set(chinese=True)
            self._restore_brl_table()
        else:  # BOPOMOFO
            self._ime_set(chinese=True)
            self._restore_brl_table()
            self._ensure_ms_bopomofo()
        self._mode = mode

    # ── 自動切換微軟注音（TSF）──────────────────────────────
    # 注音模式送的是大千鍵位，前景輸入法必須是微軟注音。
    # 用 TSF ActivateProfile + FORSESSION 切換（整個工作階段一起切），
    # 第一次切換時記住原本的輸入法，回到一般輸入法時切回去。

    # 判斷前景程式目前的輸入法：用 NVDA 從前景程式收到的輸入法名稱（就是 NVDA 念的
    # 「微軟倉頡」）。不能只靠 tsf.get_active()：它查的是 NVDA 自己執行緒的輸入法，
    # 實測會跟前景程式脫鉤（NVDA 這邊是微軟注音，記事本實際上是倉頡）。

    def _fg_ime_name(self):
        import NVDAHelper
        return getattr(NVDAHelper, 'lastLayoutString', None) or None

    def _fg_is_ms_bopomofo(self):
        name = self._fg_ime_name()
        if name:
            return name == tsf.ms_bopomofo_name()
        return tsf.is_ms_bopomofo(tsf.get_active())

    def _ime_native_mode(self):
        """前景輸入法設成中文（不是英數）。微軟注音會記住上次的中／英數，
        切過去可能停在英數。只在進注音模式時補正一次，不是用來切中英。
        回傳設定後的 conversion mode；失敗回傳 None。"""
        WM_IME_CONTROL, IMC_GETCONVERSIONMODE, IMC_SETCONVERSIONMODE = 0x283, 1, 2
        IMC_SETOPENSTATUS, IME_CMODE_NATIVE = 6, 1
        try:
            user32, imm32 = ctypes.windll.user32, ctypes.windll.imm32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None

            class GUITHREADINFO(ctypes.Structure):
                _fields_ = [('cbSize', ctypes.c_ulong), ('flags', ctypes.c_ulong),
                            ('hwndActive', ctypes.c_void_p), ('hwndFocus', ctypes.c_void_p),
                            ('hwndCapture', ctypes.c_void_p), ('hwndMenuOwner', ctypes.c_void_p),
                            ('hwndMoveSize', ctypes.c_void_p), ('hwndCaret', ctypes.c_void_p),
                            ('rcCaret', ctypes.c_long * 4)]
            gti = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
            tid = user32.GetWindowThreadProcessId(hwnd, None)
            if user32.GetGUIThreadInfo(tid, ctypes.byref(gti)) and gti.hwndFocus:
                hwnd = gti.hwndFocus
            imm32.ImmGetDefaultIMEWnd.restype = ctypes.c_void_p
            ime_wnd = imm32.ImmGetDefaultIMEWnd(ctypes.c_void_p(hwnd))
            if not ime_wnd:
                return None
            send = user32.SendMessageW
            send.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
            send.restype = ctypes.c_ssize_t
            mode = send(ime_wnd, WM_IME_CONTROL, IMC_GETCONVERSIONMODE, 0)
            if not mode & IME_CMODE_NATIVE:
                send(ime_wnd, WM_IME_CONTROL, IMC_SETOPENSTATUS, 1)
                send(ime_wnd, WM_IME_CONTROL, IMC_SETCONVERSIONMODE, mode | IME_CMODE_NATIVE)
                mode = send(ime_wnd, WM_IME_CONTROL, IMC_GETCONVERSIONMODE, 0)
                log.debug(f'6d-IME: 輸入法設成中文 mode={mode:#x}')
            return mode
        except Exception:
            log.debug('6d-IME: _ime_native_mode 失敗', exc_info=True)
            return None

    def _ensure_ms_bopomofo(self):
        if self._fg_is_ms_bopomofo():
            wx.CallLater(50, self._ime_native_mode)
            return
        if not tsf.ms_bopomofo_enabled():
            ui.message('找不到微軟注音，請在 Windows 語言設定加入微軟注音')
            return
        if self._orig_ime is None:
            name = self._fg_ime_name()
            orig = tsf.find_by_name(name) if name else None
            if orig is None:
                active = tsf.get_active()
                if active and not tsf.is_ms_bopomofo(active):
                    orig = active
            self._orig_ime = orig
        if tsf.activate_ms_bopomofo():
            # 切換成功時 NVDA 自己會報新的輸入法名稱，這裡不重複報
            log.debug(f'6d-IME: 切到微軟注音，原本 {self._orig_ime!r}')
            wx.CallLater(200, self._ime_native_mode)   # 等切換生效再設中文
        else:
            ui.message('無法切換到微軟注音')

    def _restore_orig_ime(self, announce=True):
        orig, self._orig_ime = self._orig_ime, None
        if orig is None:
            return
        # 使用者在六點輸入期間自己換過輸入法，就不要再改回去
        if not self._fg_is_ms_bopomofo():
            return
        if tsf.activate(orig):
            log.debug(f'6d-IME: 切回原本的輸入法 {orig!r}')

    def event_foreground(self, obj, nextHandler):
        # 有些程式可能各自記住輸入法，注音模式下換視窗時再確認一次
        if self._mode in _ZH_MODES:
            # 暫停中不切輸入法；換到暫停豪點的視窗時它可能晚一點才呼叫 pause，所以到時候再看
            wx.CallLater(100, lambda: self._paused_by or self._ensure_ms_bopomofo())
        nextHandler()

    def _enter_key(self, send_newline, *args):
        """點8／鍵盤 ; 的 Enter。注音組字區還有字時跟一般按 Enter 一樣：
        先交給 IME 確定組字，再按一次才換行。其他時候用 send_newline 繞過 IME 換行。"""
        if self._mode == MODE_SUODIAN:
            self._sd_flush()
        if self._mode in _ZH_MODES and self._ime_composing:
            self._ime_composing = False
            self._brl_buf   = ''
            self._punct_buf = []
            self._sd_buf    = []
            queueHandler.queueFunction(queueHandler.eventQueue, _send_vk, 0x0D, 0x1C)   # VK_RETURN 給 IME
            return
        self._ime_composing = False
        if self._mode in _ENG_MODES and not self._nemeth_sub:
            # 組字中的字先送出（不加空白），再換行
            queueHandler.queueFunction(queueHandler.eventQueue, self._eng_flush)
        queueHandler.queueFunction(queueHandler.eventQueue, send_newline, *args)

    def _flush_before_mode_change(self):
        """模式切換前清理 plugin 內部緩衝；注音有組字中時先確認組字。

        判斷依據是 _ime_composing，不是問 IME 本身：這個系統的注音 IME
        是 TSF 架構，實測 ImmGetCompositionStringW 不管查哪個視窗、
        執行緒附著對不對，一律查不到 TSF 的組字內容，這條路走不通。
        改成完全信任 plugin 自己的追蹤——只要曾經送過音節鍵給 IME
        （_bopo_inner／_send_daqian_seq 設 True）就代表可能有東西還沒
        提交，直到這裡送出 Enter 或使用者按空白鍵整句確認才清除。
        """
        if self._mode in _ZH_MODES:
            self._brl_buf   = ''
            self._punct_buf = []
            self._sd_buf    = []
            pending = self._sd_take_pending()
            if pending:
                self._send_daqian_seq(pending[0])   # 等待中的音節先送出，下面的 Enter 才確認得到
            if self._ime_composing:
                self._ime_composing = False
                _send_vk(0x0D, 0x1C)   # VK_RETURN，送給仍關聯中的 IME
        elif self._mode in _ENG_MODES:
            if self._eng_buf:
                self._eng_clear()

    def _set_mode(self, mode):
        old = self._mode
        log.debug(f"6d-IME _set_mode: {old!r} → {mode!r}")
        self._reset_state()
        # 切換時清 brailleInput handler 緩衝
        self._clear_handler_buf()

        if mode is None:
            # 無條件恢復中文 IME
            self._ime_set(chinese=True)
            self._restore_brl_table()
            self._mode = None
            ui.message(_MODE_NAMES[None])
            return

        if mode in _MODE_TABLES:
            try:
                new_tbl = getBRLtable(_MODE_TABLES[mode])
            except Exception:
                log.error(f"6d-IME: 找不到 {_MODE_TABLES[mode]}", exc_info=True)
                ui.message(f'找不到點字表 {_MODE_TABLES[mode]}')
                # 失敗時恢復 IME 到中文
                self._ime_set(chinese=True)
                return
            # 方案B：記錄 liblouis table 路徑供 backTranslate 使用
            # new_tbl.fileName 是 liblouis 可接受的路徑字串
            self._eng_table_path = [new_tbl.fileName]
            self._eng_contracted = new_tbl.contracted
            log.debug(f'6d-IME: eng table path = {self._eng_table_path} contracted={self._eng_contracted}')
            # 無條件切英數 IME，並儲存 braille table（只在非英文模式時儲存）
            if old not in _ENG_MODES:
                self._saved_brl_table = brailleInput.handler.table
            self._ime_set(chinese=False)
            brailleInput.handler.table = new_tbl
        elif mode == MODE_BRL_UNICODE:
            # 無條件切中文 IME
            self._ime_set(chinese=True)
            self._restore_brl_table()
        else:  # BOPOMOFO
            # 無條件切中文 IME
            self._ime_set(chinese=True)
            self._restore_brl_table()

        self._mode = mode
        ui.message(_MODE_NAMES[mode])

    def _clear_handler_buf(self):
        try:
            brailleInput.handler._BrailleInputHandler__brailleBuffer = ''
        except Exception:
            pass

    # ── IME 解除關聯（ImmAssociateContextEx）────────────
    # 64 位元 NVDA 2026.1 下，WH_KEYBOARD_LL hook return False
    # 對 IME 無效：IME 仍然攔截按鍵產生組字框。
    # 解法：切到 comp8/UEB 時用 ImmAssociateContextEx 解除
    # 前景視窗的 IME 關聯，IME 完全不再攔截任何按鍵。
    # 切回注音時用 IACE_DEFAULT 恢復。
    # 視窗切換時需重新套用（_ime_ensure 負責）。

    # ImmAssociateContextEx flags
    _IACE_DEFAULT         = 0x01  # 恢復預設 IME context
    _IACE_IGNORENOCONTEXT = 0x10  # 解除時忽略無 context 的視窗

    def _ime_set(self, chinese: bool):
        """立即設定 IME 關聯狀態。"""
        self._ime_is_chinese = chinese
        self._ime_apply()

    def _ime_apply(self):
        """對目前前景視窗套用 IME 關聯狀態。"""
        try:
            imm32 = ctypes.windll.imm32
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            if not hwnd:
                return
            if self._ime_is_chinese:
                # 恢復 IME
                ret = imm32.ImmAssociateContextEx(hwnd, None, self._IACE_DEFAULT)
                log.debug(f'6d-IME: IME 恢復 hwnd={hwnd:#x} ret={ret}')
            else:
                # 解除 IME（IACE_IGNORENOCONTEXT 讓解除更強制）
                ret = imm32.ImmAssociateContextEx(hwnd, None, self._IACE_IGNORENOCONTEXT)
                log.debug(f'6d-IME: IME 解除 hwnd={hwnd:#x} ret={ret}')
        except Exception:
            log.debug('6d-IME: _ime_apply 失敗', exc_info=True)

    def _ime_ensure(self, chinese: bool):
        """每格輸入時確認狀態，視窗切換後補正。"""
        if self._ime_is_chinese != chinese:
            self._ime_is_chinese = chinese
            self._ime_apply()

    def _clear_key_state(self, vkCode: int):
        """用 SetKeyboardState 把指定 VK 的按下狀態清為 0，
        讓 IME 的 ToUnicodeEx 無法轉換出字元，阻止注音組字。
        在 64 位元 NVDA 下 hook return False 無法阻止 IME，
        必須額外用此方法讓 IME 找不到字元可組。"""
        try:
            ks = (ctypes.c_byte * 256)()
            ctypes.windll.user32.GetKeyboardState(ks)
            ks[vkCode] = 0          # 清除此鍵的按下狀態
            ctypes.windll.user32.SetKeyboardState(ks)
        except Exception:
            pass

    def _restore_brl_table(self):
        if self._saved_brl_table is not None:
            try:
                brailleInput.handler.table = self._saved_brl_table
            except Exception:
                pass
            self._saved_brl_table = None

    def _reset_state(self):
        # 不清物理按鍵狀態（_dots_down／_space_down／_chord_* 由 keyup 管理）
        self._brl_buf       = ''
        self._punct_buf     = []
        self._just_sent     = False
        self._ime_composing = False   # 注音模式：是否已送出注音鍵但尚未確認
        self._eng_buf       = []
        self._eng_buf_text  = ''
        self._eng_start     = 0
        self._nemeth_sub    = False
        self._nemeth_buf    = []
        self._sd_buf        = []      # 縮點：等第二方的第一方（聲母）
        if hasattr(self, '_sd_lock'):
            with self._sd_lock:
                self._sd_pending = None
        # 清除點字顯示器的 untranslated 狀態
        try:
            brailleInput.handler.untranslatedBraille = ''
            brailleInput.handler.untranslatedCursorPos = 0
            brailleInput.handler.updateDisplay()
        except Exception:
            pass

    # ── 鍵盤 Hook ─────────────────────────────────────────

    @staticmethod
    def _has_modifier():
        gas = ctypes.windll.user32.GetAsyncKeyState
        if (gas(0x11) & 0x8000 or gas(0x12) & 0x8000 or
                gas(0x5B) & 0x8000 or gas(0x5C) & 0x8000):
            return True
        # NVDA 鍵被 NVDA 自己攔下，GetAsyncKeyState 看不到，要問 NVDA（含相黏鍵）
        try:
            return any(keyboardHandler.isNVDAModifierKey(vk, ext)
                       for vk, ext in tuple(keyboardHandler.currentModifiers))
        except Exception:
            return False

    def _key_held(self, scanCode):
        """這個鍵是不是按下時被豪點攔截、還沒放開。"""
        if scanCode == SCAN_SPACE:
            return self._space_down
        bit = {SCAN_A: 1 << 6, SCAN_SEMI: 1 << 7}.get(scanCode) or _BRL_KEY_SCAN.get(scanCode, 0)
        return bool(self._dots_down & bit)

    def _on_key_down(self, vkCode, scanCode, extended, injected):
        if injected or self._paused_by:
            return self._old_kd(vkCode, scanCode, extended, injected)
        # 有修飾鍵（Ctrl / Alt / Win / NVDA 鍵）時完全放行，不干擾快捷鍵
        if self._has_modifier():
            if self._key_held(scanCode):
                return False   # 先按著點字鍵才按修飾鍵：重複訊號不當成快捷鍵
            return self._old_kd(vkCode, scanCode, extended, injected)
        # Space：有模式時攔截；一般輸入法時完全放行給 IME（用掃描碼比對，見上方說明）
        if scanCode == SCAN_SPACE:
            if self._mode is not None:
                self._chord_key_down(space=True)
                self._clear_key_state(vkCode)
                return False
            return self._old_kd(vkCode, scanCode, extended, injected)
        if scanCode == SCAN_A:   # A = 點7
            if self._mode is not None:
                self._chord_key_down(bit=1 << 6)
                self._clear_key_state(vkCode)
                return False
        if scanCode == SCAN_SEMI:   # ; = 點8：單獨放開＝Enter，也可以和點、空白一起按（縮點、空白＋點8）
            if self._mode is not None:
                self._chord_key_down(bit=1 << 7)
                self._clear_key_state(vkCode)
                return False
        # 六點鍵（fdsjkl）：有模式時攔截；一般輸入法時完全放行給 IME
        if scanCode in _BRL_KEY_SCAN:
            if self._mode is not None:
                self._chord_key_down(bit=_BRL_KEY_SCAN[scanCode])
                self._clear_key_state(vkCode)
                return False
            return self._old_kd(vkCode, scanCode, extended, injected)
        if self._mode is None:
            # 一般輸入法模式：其他鍵放行
            return self._old_kd(vkCode, scanCode, extended, injected)
        # 其他鍵（輸入模式下）：清狀態，放行
        if self._brl_buf or self._punct_buf:
            self._error_beep()
            self._brl_buf   = ''
            self._punct_buf = []
        return self._old_kd(vkCode, scanCode, extended, injected)

    def _on_key_up(self, vkCode, scanCode, extended, injected):
        if injected:
            return self._old_ku(vkCode, scanCode, extended, injected)
        if scanCode in (SCAN_SPACE, SCAN_A, SCAN_SEMI) or scanCode in _BRL_KEY_SCAN:
            bit = {SCAN_A: 1 << 6, SCAN_SEMI: 1 << 7}.get(scanCode) or _BRL_KEY_SCAN.get(scanCode, 0)
            if not self._key_held(scanCode):
                # 按下時沒被攔截（例如當時是一般輸入法、或是快捷鍵），放開也照常放行
                return self._old_ku(vkCode, scanCode, extended, injected)
            if self._has_modifier():
                # 按著點字鍵時又按了修飾鍵：這一方作廢，只清按鍵狀態
                # （不清的話會以為鍵還按著，下一方多出點）
                self._chord_fired = True
            if scanCode == SCAN_SPACE:
                self._chord_key_up(space=True)
            else:
                self._chord_key_up(bit=bit)
            return False
        return self._old_ku(vkCode, scanCode, extended, injected)

    # ── 鍵盤和弦（空白鍵當第 9 個點字鍵）──────────────────
    # 點和空白全部放開時才決定送什麼，所以「空白＋點456」「點456＋空白」結果一樣。
    # 空白＋點的組合在放開任一個鍵時就執行，按住其中一邊再按另一邊可以連續執行
    # （例如按住 456 連按空白，連續切換模式）。

    def _chord_key_down(self, bit=0, space=False):
        if self._chord_fired:
            if self._space_down if space else self._dots_down & bit:
                return   # 按住不放的重複訊號，不是新的一組（不然放開空白時會多送一個空白）
            # 組合已執行過、還有鍵按著：從目前按著的鍵重新開始一組
            self._chord_fired = False
            self._chord_dots  = self._dots_down
            self._chord_space = self._space_down
        if space:
            self._space_down  = True
            self._chord_space = True
        else:
            if not self._chord_dots:
                self._chord_space_first = self._space_down
            self._dots_down  |= bit
            self._chord_dots |= bit

    def _chord_key_up(self, bit=0, space=False):
        if space:
            self._space_down = False
        else:
            self._dots_down &= ~bit
        if self._mode is None:
            # 按著鍵的時候六點輸入被關掉：只清狀態，不送任何東西
            if self._dots_down == 0 and not self._space_down:
                self._chord_dots, self._chord_space, self._chord_fired = 0, False, False
            return
        if self._chord_space and self._chord_dots and not self._chord_fired:
            space_held = (self._chord_space_first and self._space_down
                          and self._mode != MODE_SUODIAN)
            nemeth = (space_held and self._chord_dots in _NEMETH_WORD_DOTS
                      and _nemeth_word_ready())
            if nemeth and self._dots_down:
                return   # 等點字鍵全部放開：那時空白還按著才算（點3456 也是數字記號，打快時會重疊）
            self._chord_fired = True
            # 方向鍵要「先按住空白、點鍵先放開」：打快時空白和前後的字重疊，先按的會先放開，不會符合
            if nemeth:
                self._nemeth_word_key(_NEMETH_WORD_DOTS[self._chord_dots])
            elif space_held and not self._dots_down and self._chord_dots in _ARROW_DOTS:
                self._arrow_key(_ARROW_DOTS[self._chord_dots])
            else:
                self._space_chord(self._chord_dots)
        if self._dots_down == 0 and not self._space_down:
            if not self._chord_fired:
                if self._chord_dots:
                    self._process_cell(self._chord_dots)
                elif self._chord_space:
                    self._process_space()
            self._chord_dots, self._chord_space, self._chord_fired = 0, False, False

    def _arrow_key(self, name):
        """按住空白＋點1／4／3／6 的方向鍵（縮點模式不用：空白＋點是一聲、輕聲）。"""
        if ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000:   # 按著 Shift → 選取
            name = 'shift+' + name
        if self._mode in _ENG_MODES:
            queueHandler.queueFunction(queueHandler.eventQueue, self._eng_key, name)
            return
        # 注音音節打到一半：跟按真的方向鍵一樣，嗶一聲、清掉記錄，按鍵交給輸入法
        if self._brl_buf or self._punct_buf:
            self._error_beep()
            self._brl_buf   = ''
            self._punct_buf = []
        queueHandler.queueFunction(queueHandler.eventQueue, self._emulate_key, name)

    def _nemeth_word_key(self, name):
        """按住空白＋點3456／點146：先確定組字中的字，再叫 nemethWord。"""
        if self._nemeth_sub:
            self._error_beep()
            return
        if self._mode in _ENG_MODES:
            queueHandler.queueFunction(queueHandler.eventQueue, self._eng_key, name)
            return
        composing = self._mode in _ZH_MODES and self._ime_composing
        # 注音組字中：送 Enter 確定，跟切換模式一樣
        queueHandler.queueFunction(queueHandler.eventQueue, self._flush_before_mode_change)
        if composing:
            # 等輸入法把字放進文件，nemethWord 才拿得到對的游標位置
            wx.CallAfter(wx.CallLater, 200, self._emulate_key, name)
        else:
            queueHandler.queueFunction(queueHandler.eventQueue, self._emulate_key, name)

    @staticmethod
    def _emulate_key(name):
        """跟點字顯示器的快速鍵一樣交給 NVDA：方向鍵會念出移到的字或行，瀏覽模式也能用。"""
        inputCore.manager.emulateGesture(keyboardHandler.KeyboardInputGesture.fromName(name))

    def _eng_key(self, name):
        """英文模式：組字中左右鍵移動組字游標並念那一方；其他時候先送出組字再執行。"""
        if self._nemeth_sub:
            self._error_beep_now()
            return
        pending = len(self._eng_buf) - self._eng_start
        if pending and name in ('leftArrow', 'rightArrow'):
            cursor = self._eng_cursor() + (1 if name == 'rightArrow' else -1)
            if not 0 <= cursor <= pending:
                self._error_beep_now()
                return
            self._eng_sync_display(cursor)
            if cursor < pending:
                self._eng_report_cell(self._eng_start + cursor, always=True)
            return
        if self._eng_flush():
            self._emulate_key(name)

    def _space_chord(self, dots):
        """空白＋點（鍵盤和點顯器共用）。空白＋點456／4568 切換模式（縮點規則 v0.3 起一聲不加空白，
        縮點模式也能用空白＋點456）；縮點模式的其他組合是進階打法的一聲、輕聲。"""
        if self._mode == MODE_SUODIAN:
            self._sd_flush()
        if dots in (0b111000, 0b10111000):
            # 空白＋點456／4568 → 下一個模式
            queueHandler.queueFunction(queueHandler.eventQueue, self.script_toggle_cycle, None)
        elif dots == 0b1000000:   # 空白＋點7 → 關閉六點輸入
            queueHandler.queueFunction(queueHandler.eventQueue, self.script_display_off, None)
        elif dots == 0b10000000 and _in_browser():   # 空白＋點8 → 瀏覽器裡送 Ctrl+Shift+Enter
            queueHandler.queueFunction(queueHandler.eventQueue, _send_ctrl_shift_enter)
        elif dots == 0b1101 and self._mode == MODE_COMP8:   # 空白＋點134 → Nemeth 子模式
            queueHandler.queueFunction(queueHandler.eventQueue, self._nemeth_sub_enter)
        elif self._mode == MODE_SUODIAN:   # 縮點：空白是一聲（或單方字輕聲的一部分）
            self._ime_ensure(chinese=True)
            self._sd_cell(dots, True)
        else:
            # 沒有指令的組合，多半是打字時空白鍵和前一格重疊：照順序送格再送空白
            self._process_cell(dots)
            self._process_space()


    # ── 空白鍵 ────────────────────────────────────────────

    def _process_space(self):
        if self._mode == MODE_SUODIAN:
            self._sd_space()
            return
        if self._mode in _ENG_MODES:
            # Nemeth 子模式：flush 後退出
            if self._nemeth_sub:
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    self._nemeth_flush)
                return
            # 有沒有組字等輪到時才判斷：前面的方可能還在佇列裡
            queueHandler.queueFunction(queueHandler.eventQueue, self._eng_space)
            return

        if self._mode == MODE_BRL_UNICODE:
            queueHandler.queueFunction(
                queueHandler.eventQueue,
                _send_vk, VK_SPACE, 0x39)
            return

        # ── 注音模式 ──
        # 注意：跟 _bopo_inner 一樣，這裡送出的空白鍵只是把目前音節以第1聲
        # 確認、加進 IME 持續累積的詞語組字區，並不代表字已經送進文件，
        # 所以不要在這裡清 _ime_composing——理由與 _bopo_inner 開頭的說明
        # 相同，這裡提早清除同樣會讓切模式前的 flush 邏輯形同虛設。
        if self._brl_buf:
            # 有音節 → 第1聲確認
            queueHandler.queueFunction(
                queueHandler.eventQueue,
                _send_vk, *_DAQIAN_KEY[' '])
            self._brl_buf      = ''
            self._punct_buf    = []
            return

        if self._punct_buf:
            # 有標點序列 → 查表送出
            key = tuple(self._punct_buf)
            self._punct_buf = []
            punct = _PUNCT_SEQ.get(key)
            if punct:
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    brailleInput.handler.sendChars, punct)
            else:
                # 不是標點 → 逐格轉注音，再送第1聲確認
                for b in key:
                    self._bopo_inner(b)
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    _send_vk, *_DAQIAN_KEY[' '])
            return

        # 完全空白 → 送真實 VK_SPACE（核取方塊勾選）
        queueHandler.queueFunction(
            queueHandler.eventQueue,
            _send_vk, VK_SPACE, 0x39)

    # ── 格處理（模式分派）─────────────────────────────────

    def _process_cell(self, bits: int):
        if bits == 0:
            return
        # 點7單獨 = Backspace，點8單獨 = Enter（所有模式均適用）
        if bits == 64:    # 點7
            if self._mode == MODE_SUODIAN and self._sd_cancel():
                return
            if self._mode in _ENG_MODES:
                queueHandler.queueFunction(queueHandler.eventQueue, self._eng_backspace)
                return
            queueHandler.queueFunction(
                queueHandler.eventQueue,
                _send_vk, 0x08, 0x0E)   # VK_BACK, scan=0x0E
            return
        if bits == 128:   # 點8 → Enter（跟鍵盤 ; 一樣暫時拔掉 IME 送 VK_RETURN；
            # 原本的 KEYEVENTF_UNICODE chr(13) 在新版記事本實測會被吃掉，不會換行）
            self._enter_key(_send_enter_bypass_ime)
            return
        if self._mode == MODE_SUODIAN:
            self._ime_ensure(chinese=True)
            self._sd_cell(bits, False)
            return
        if self._mode in _ENG_MODES:
            if bits > 255:
                return
            # Nemeth 子模式：累積格，空白鍵 flush
            if self._nemeth_sub:
                self._nemeth_buf.append(bits)
                return
            # 方案B：不走 brailleInput.handler，改用自己的緩衝 + KEYEVENTF_UNICODE
            # 不呼叫任何 SendInput VK，IME 根本收不到按鍵，不會產生組字框
            # 緩衝與組字游標都在主執行緒改（游標定位鍵也在那裡移動游標）
            queueHandler.queueFunction(queueHandler.eventQueue, self._eng_insert, bits)
            return
        elif self._mode == MODE_BRL_UNICODE:
            # 直接輸出 Unicode 點字字元 U+2800+bits
            # 使用 KEYEVENTF_UNICODE 繞過 IME（sendChars 在中文 IME 下會被攔截）
            if bits > 255:
                return
            queueHandler.queueFunction(
                queueHandler.eventQueue,
                _send_unicode_chars, chr(0x2800 + bits))
        else:
            # 注音模式：確保 IME 為中文，只用 6-dot（bits 1-63）
            self._ime_ensure(chinese=True)
            if bits >= 64:
                return
            self._process_bopomofo(bits)

    # ── 縮點 ──────────────────────────────────────────────
    # 規則 v0.3：讀打一致（打法和縮點閱讀相同），另有 18 個音節的進階打法只打聲母那一方。
    # 每一方是 (點, 有沒有空白)，查 suodian.tbl（tools/build_suodian.py 產生）：
    #   - 完整命中、後面不會再接：送出大千鍵（含調號）
    #   - 完整命中、但後面還可能接（進階打法 138 是「各」，後面接韻母就是輕聲字的聲母），
    #     或加空白是另一個聲調（138＋空白是輕聲「個」）：先暫存，看下一個動作；逾時照現在的送出
    #   - 只是前綴（聲母、沒有聲母的一聲／輕聲字的韻母）：等下一方
    #   - 都不是：前面暫存的先送出，或當作標點（「？」是韻母 1456 再按空白，「『」是 236、236）
    # 標點「！」「）」的第一方剛好是聲母 ㄎ、ㄅ：聲母後面接單獨的空白時是標點；
    # 進階打法的一聲（科 123＋空白）要和空白同時按。

    def _sd_cell(self, bits, space):
        if self._punct_buf:
            cand = tuple(self._punct_buf) + (bits,)
            if not space and cand in _PUNCT_PREFIXES:
                self._punct_buf.append(bits)
                if cand in _PUNCT_IMMEDIATE:
                    self._punct_buf = []
                    self._sd_send_punct(_PUNCT_SEQ[cand])
                return
            self._punct_buf = []
            self._error_beep()
        seq = tuple(self._sd_buf) + ((bits, space),)
        keys = self._sd_table.get(seq)
        prefix = seq in self._sd_prefixes
        if keys or prefix:
            self._sd_take_pending()   # 前面暫存的是這個音節的前半，不用了
            withSpace = None if space else self._sd_table.get(seq[:-1] + ((bits, True),))
            if keys and not prefix and not withSpace:
                self._sd_buf = []
                queueHandler.queueFunction(queueHandler.eventQueue, self._send_daqian_seq, keys)
                return
            self._sd_buf = list(seq)
            if keys:
                self._sd_hold(keys, withSpace)
                return
            name = self._sd_initial_name(seq)
            if name:
                queueHandler.queueFunction(queueHandler.eventQueue, ui.message, name)
            return
        if self._sd_buf:
            buf, self._sd_buf = self._sd_buf, []
            pending = self._sd_take_pending()
            if pending:
                # 暫存的是完整的字（例：138 各），這一方是下一個字的開頭
                self._ime_composing = True
                queueHandler.queueFunction(queueHandler.eventQueue, self._send_daqian_seq, pending[0])
                self._sd_cell(bits, space)
                return
            cand = tuple(b for b, sp in buf) + (bits,)
            if not space and not any(sp for b, sp in buf) and cand in _PUNCT_PREFIXES:
                # 前面的韻母其實是標點的開頭（例：『 236、236）
                self._punct_buf = list(cand)
                if cand in _PUNCT_IMMEDIATE:
                    self._punct_buf = []
                    self._sd_send_punct(_PUNCT_SEQ[cand])
                return
            # 前面的方接不成字：提示，再從這一方重新開始
            self._error_beep()
            self._sd_cell(bits, space)
            return
        if (bits,) in _PUNCT_PREFIXES:
            if space:
                # 單方標點和空白一起按到（打太快），照標點送出
                punct = _PUNCT_SEQ.get((bits,))
                if punct:
                    self._sd_send_punct(punct)
                else:
                    self._error_beep()
            else:
                self._punct_buf = [bits]
            return
        self._error_beep()

    def _sd_space(self):
        """縮點模式下單獨的空白。"""
        pending = self._sd_take_pending()
        buf, self._sd_buf = self._sd_buf, []
        if pending:
            if pending[1]:
                # 緊接在暫存的那一方後面：當成那一方加空白（進階打法的輕聲，例：138 再按空白＝個）
                queueHandler.queueFunction(queueHandler.eventQueue, self._send_daqian_seq, pending[1])
                return
            self._ime_composing = True
            queueHandler.queueFunction(queueHandler.eventQueue, self._send_daqian_seq, pending[0])
            queueHandler.queueFunction(queueHandler.eventQueue, _send_vk, VK_SPACE, 0x39)
            return
        if buf:
            cells = tuple(b for b, sp in buf)
            punct = _PUNCT_SEQ.get(cells) if not any(sp for b, sp in buf) else None
            if punct:
                self._sd_send_punct(punct)   # 「？」「！」「）」等：一方再按空白
            elif len(buf) == 1 and self._sd_table.get(((buf[0][0], True),)):
                # 進階打法的一聲：聲母按完才按空白也可以（例：哥 13 再按空白）
                queueHandler.queueFunction(queueHandler.eventQueue, self._send_daqian_seq,
                                           self._sd_table[((buf[0][0], True),)])
            else:
                self._error_beep()
            return
        if self._punct_buf:
            key, self._punct_buf = tuple(self._punct_buf), []
            punct = _PUNCT_SEQ.get(key)
            if punct:
                self._sd_send_punct(punct)
            else:
                self._error_beep()
            return
        queueHandler.queueFunction(queueHandler.eventQueue, _send_vk, VK_SPACE, 0x39)

    def _sd_cancel(self):
        """點7（倒退）時取消還沒送出的方、暫存的音節或標點；有取消回傳 True。"""
        if self._sd_take_pending() or self._sd_buf or self._punct_buf:
            self._sd_buf, self._punct_buf = [], []
            queueHandler.queueFunction(queueHandler.eventQueue, ui.message, '取消')
            return True
        return False

    def _sd_hold(self, keys, keysWithSpace):
        """完整的字先不送出，等下一個動作：空白鍵→keysWithSpace（有的話）；
        接得上的下一方→更長的字；其他動作或逾時→keys。"""
        with self._sd_lock:
            self._sd_pending = (keys, keysWithSpace)
            self._sd_pending_token += 1
            token = self._sd_pending_token
        timer = threading.Timer(SD_HOLD_SECONDS, lambda: queueHandler.queueFunction(
            queueHandler.eventQueue, self._sd_flush, token))
        timer.daemon = True
        timer.start()

    def _sd_take_pending(self, token=None):
        """取出暫存的音節（token 不同表示已被後來的取代，不取）。"""
        with self._sd_lock:
            pending = self._sd_pending
            if pending is None or (token is not None and token != self._sd_pending_token):
                return None
            self._sd_pending = None
            return pending

    def _sd_flush(self, token=None):
        """暫存的音節照現在的寫法送出（逾時、Enter、切換模式等）。"""
        pending = self._sd_take_pending(token)
        if pending:
            self._sd_buf = []
            self._ime_composing = True   # 送出前就標記，緊接的 Enter 才會先確認組字
            queueHandler.queueFunction(queueHandler.eventQueue, self._send_daqian_seq, pending[0])

    @staticmethod
    def _sd_send_punct(punct):
        queueHandler.queueFunction(queueHandler.eventQueue, brailleInput.handler.sendChars, punct)

    def _sd_initial_name(self, seq):
        """等第二方時念出聲母（ㄍ、ㄐ 同一方時兩個都念）。"""
        firsts = []
        for k, keys in self._sd_table.items():
            if k[:len(seq)] == seq and keys:
                b = _DAQIAN_TO_BPMF.get(keys[0])
                if b and b not in firsts:
                    firsts.append(b)
        return ' '.join(firsts)

    # ── 注音/標點分派 ─────────────────────────────────────

    def _process_bopomofo(self, bits: int):
        """
        路由規則：
        1. 調號格（bits=1,2,4,8,16）：
           先清 punct_buf（轉注音），再處理調號
        2. brl_buf 有內容：繼續注音
        3. brl_buf 空：
           若 punct_buf 能接受 bits（是有效前綴）→ 累積標點
           否則：把 punct_buf 轉注音，再把 bits 送注音
        """
        is_tone = (bits == 1 or bits in _TONE_DIRECT)

        if is_tone:
            # 調號：先把 punct_buf 轉注音
            if self._punct_buf:
                buf = list(self._punct_buf)
                self._punct_buf = []
                for b in buf:
                    self._bopo_inner(b)
            self._bopo_inner(bits)
            return

        if self._brl_buf:
            # 注音進行中：繼續注音
            self._bopo_inner(bits)
            return

        # brl_buf 空：嘗試累積標點序列
        candidate = tuple(self._punct_buf) + (bits,)
        if candidate in _PUNCT_PREFIXES:
            self._punct_buf.append(bits)
            # 若立即命中（雙格且無更長序列）→ 立即送出
            if candidate in _PUNCT_IMMEDIATE:
                self._punct_buf = []
                punct = _PUNCT_SEQ[candidate]
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    brailleInput.handler.sendChars, punct)
            return

        # candidate 不是前綴：把 punct_buf 轉注音，再處理新 bits
        if self._punct_buf:
            buf = list(self._punct_buf)
            self._punct_buf = []
            for b in buf:
                self._bopo_inner(b)
        # 再試一次只有 (bits,)
        if (bits,) in _PUNCT_PREFIXES:
            self._punct_buf.append(bits)
            if (bits,) in _PUNCT_IMMEDIATE:
                self._punct_buf = []
                punct = _PUNCT_SEQ[(bits,)]
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    brailleInput.handler.sendChars, punct)
        else:
            self._bopo_inner(bits)

    # ── 注音邏輯核心 ──────────────────────────────────────

    def _bopo_inner(self, bits: int):
        """
        處理注音格（調號 + 一般格）。
        調號觸發規則：
          A) buf 空 → 直接送調號
          B) buf 在 Phn.tbl 完整命中 → 先送音節再送調號
          C) buf 是純前綴（等韻母）→ 試把 NABCC(bits) 接在 buf 後：
               有效 → 繼續累積；無效 → 錯誤提示清空
        """
        # 注意：這個函式裡的「送聲調鍵確認音節」動作（不論是走
        # _send_daqian_seq 還是直接送裸調號）都只是把這個音節加進 IME
        # 持續累積的詞語組字區，並不是把字送進文件——新酷音/新注音這類
        # 詞語模式下，組字區會一路累積多個字（例如「之」→「之ㄕ」→
        # 「知識」）直到真正的整句提交動作（Enter、或視窗失去 IME 焦點）
        # 才會整串送出。所以這裡刻意不把 _ime_composing 清成 False——
        # 只要曾經送過音節鍵給 IME，就該一直視為「可能還有東西沒提交」，
        # 直到 _process_space 的整句確認、_reset_state、或模式切換前的
        # flush 真正送出提交鍵為止。之前在這裡提早清成 False，導致
        # _flush_before_mode_change 判斷永遠以為沒有東西要 flush。
        if bits == 1:
            if self._brl_buf:
                # buf 有內容：音節尚未送出，輕聲確認
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    _send_vk, *_DAQIAN_KEY[_BITS1_TONE])
                self._brl_buf      = ''
                self._just_sent    = False
            elif self._just_sent:
                # buf 空但剛送出音節：輕聲調號（送大千 '7'）
                self._just_sent    = False
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    _send_vk, *_DAQIAN_KEY[_BITS1_TONE])
            else:
                # buf 空且沒有剛送出音節：ㄓ聲母前綴
                self._brl_buf += _NABCC[1]   # 'a'
                self._try_lookup()
            return

        ch = _NABCC[bits]
        td = _TONE_DIRECT.get(bits)

        if td is not None:
            # 調號
            if not self._brl_buf:
                self._just_sent    = False
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    _send_vk, *_DAQIAN_KEY[td])
                return
            if self._brl_buf in self._phn:
                # B) 完整命中：先送音節再送調號
                ks = self._phn[self._brl_buf][0]
                self._brl_buf      = ''
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    self._send_daqian_seq, ks)
                queueHandler.queueFunction(
                    queueHandler.eventQueue,
                    _send_vk, *_DAQIAN_KEY[td])
                return
            # C) 純前綴：試接
            test = self._brl_buf + ch
            if test in self._phn or any(
                    k.startswith(test) and len(k) > len(test)
                    for k in self._phn):
                self._brl_buf = test
                if test in self._phn:
                    ks = self._phn[test][0]
                    queueHandler.queueFunction(
                        queueHandler.eventQueue,
                        self._send_daqian_seq, ks)
                    self._brl_buf = ''
            else:
                log.warning(f"6d-IME: {repr(self._brl_buf)}+bits={bits} 無效，清空")
                self._error_beep()
                self._brl_buf = ''
            return

        # 一般格
        self._just_sent = False
        self._brl_buf += ch
        self._try_lookup()

    def _try_lookup(self):
        buf = self._brl_buf
        if buf in self._phn:
            ks = self._phn[buf][0]
            queueHandler.queueFunction(
                queueHandler.eventQueue,
                self._send_daqian_seq, ks)
            self._brl_buf  = ''
            self._just_sent = True   # 剛送出音節，下一個 bits=1 是輕聲而非ㄓ前綴
            return
        if len(buf) == 1:
            return
        first = buf[0]
        if first in self._phn:
            ks = self._phn[first][0]
            queueHandler.queueFunction(
                queueHandler.eventQueue,
                self._send_daqian_seq, ks)
            self._brl_buf = buf[1:]
            self._try_lookup()
        else:
            log.warning(f"6d-IME: {repr(buf)} 無法解析")
            self._error_beep()
            self._brl_buf = ''

    # ── 送出 ──────────────────────────────────────────────

    # 組字（UEB 二級的整個字、UEB 一級的數字記號等還沒變成文字的方）比照 NVDA 的 brailleInput：
    # 游標放在 brailleInput.handler.untranslatedCursorPos，點字顯示器照它畫游標，
    # 游標定位鍵按在組字區時 NVDA 也是改它，所以插入、刪除前都要先讀回來。
    # 下面的函式都在主執行緒（eventQueue）執行。

    def _eng_clear(self):
        self._eng_buf      = []
        self._eng_buf_text = ''
        self._eng_start    = 0

    def _eng_pending_text(self) -> str:
        """組字區的 Unicode 點字"""
        return ''.join(chr(0x2800 + b) for b in self._eng_buf[self._eng_start:])

    def _eng_cursor(self) -> int:
        """組字游標（在第幾方前面）。顯示的不是我們的組字區時（例如換焦點時被 NVDA 清掉）當作在最後。"""
        pending = self._eng_pending_text()
        handler = brailleInput.handler
        if pending and handler.untranslatedBraille == pending:
            return max(0, min(handler.untranslatedCursorPos, len(pending)))
        return len(pending)

    def _eng_sync_display(self, cursor: int = 0):
        """組字區與游標交給 NVDA，更新點字顯示器。組字區是空的就清除顯示。"""
        try:
            pending = self._eng_pending_text()
            brailleInput.handler.untranslatedBraille = pending
            # 清空時一定要歸零，不然之後 NVDA 自己的點字輸入會從錯的位置開始
            brailleInput.handler.untranslatedCursorPos = min(cursor, len(pending))
            brailleInput.handler.updateDisplay()
        except Exception:
            log.debug('6d-IME: _eng_sync_display 失敗', exc_info=True)

    def _eng_back_translate(self, cells, partial=False):
        """點字 → 文字；失敗回傳 None。用 dotsIO 模式（cell | 0x8000），與 NVDA 原生行為一致。"""
        if not self._eng_table_path:
            log.warning('6d-IME: eng_table_path 為空')
            return None
        if not cells:
            return ''
        LOUIS_DOTS_IO_START = 0x8000
        mode = louis.dotsIO | louis.noUndefinedDots
        if partial:
            mode |= louis.partialTrans
        try:
            result = louis.backTranslate(
                self._eng_table_path + ['braille-patterns.cti'],
                ''.join(chr(cell | LOUIS_DOTS_IO_START) for cell in cells),
                mode=mode,
            )
        except Exception:
            log.debug('6d-IME: louis.backTranslate 失敗', exc_info=True)
            return None
        return result[0] if isinstance(result, (tuple, list)) else result

    def _eng_insert(self, bits: int):
        """在組字游標的位置加一方。"""
        if self._mode not in _ENG_MODES:
            return
        cursor = self._eng_cursor()
        pos = self._eng_start + cursor
        self._eng_buf.insert(pos, bits)
        log.debug(f'6d-IME: eng_buf insert bits={bits:#04x} pos={pos} contracted={self._eng_contracted}')
        if self._eng_contracted:
            # 縮寫表（UEB G2）：累積到空白鍵再送出
            self._eng_report_cell(pos)
            self._eng_sync_display(cursor + 1)
            return
        # 非縮寫表（comp8、UEB G1）：每格立即翻譯，只送出比上次多的部分
        full_text = self._eng_back_translate(self._eng_buf)
        if full_text is None:
            self._error_beep()
            self._eng_sync_display(cursor + 1)
            return
        new_text = full_text[len(self._eng_buf_text):]
        self._eng_buf_text = full_text
        if new_text:
            self._eng_start = len(self._eng_buf)
            _send_unicode_chars(new_text)
            self._eng_sync_display()
        else:
            # 沒有產生文字（如數字符號 number sign）：報讀點字格
            import config as _config
            if _config.conf["keyboard"]["speakTypedCharacters"]:
                brailleInput.speakDots(bits)
            self._eng_sync_display(cursor + 1)

    def _eng_backspace(self):
        """點7：組字中刪掉游標前一方並念點位；沒有組字時才對程式送 Backspace。"""
        pending = len(self._eng_buf) - self._eng_start
        if self._nemeth_sub or not pending:
            _send_vk(0x08, 0x0E)   # VK_BACK, scan=0x0E
            return
        cursor = self._eng_cursor()
        if not cursor:
            # 游標在組字最前面：不能刪到文件裡的字
            self._error_beep_now()
            return
        cell = self._eng_buf.pop(self._eng_start + cursor - 1)
        brailleInput.speakDots(cell)
        self._eng_sync_display(cursor - 1)

    def _eng_report_cell(self, pos: int, always=False):
        """縮寫表（UEB G2）念出第 pos 方多出來的字母（例如 ⠪ → "o w"）。
        跟 brailleInput._reportContractedCell 一樣用 partialTrans 猜；
        前面的文字被這一方改變、或沒有新文字（例如數字符號）時念點位。"""
        import config as _config
        if not always and not _config.conf["keyboard"]["speakTypedCharacters"]:
            return
        old_text = self._eng_back_translate(self._eng_buf[:pos], partial=True)
        new_text = self._eng_back_translate(self._eng_buf[:pos + 1], partial=True)
        if old_text is not None and new_text and new_text.startswith(old_text) and new_text != old_text:
            # 逐字元空格分隔播報，例如 "o w"
            speech.speakMessage(' '.join(new_text[len(old_text):]))
        else:
            brailleInput.speakDots(self._eng_buf[pos])

    def _eng_flush(self) -> bool:
        """送出組字中的字，不加空白。游標在中間也送整個字。翻譯失敗時保留組字、回傳 False。"""
        if not self._eng_buf:
            return True
        if self._eng_contracted:
            text = self._eng_back_translate(self._eng_buf)
            if text is None:
                self._error_beep_now()
                return False
            if text:
                _send_unicode_chars(text)
        # 非縮寫表各格已即時送出，只清緩衝
        self._eng_clear()
        self._eng_sync_display()
        return True

    def _eng_space(self):
        """空白鍵：送出組字中的字，再送空白。"""
        if not self._eng_buf:
            # 緩衝空：送真實 VK_SPACE（核取方塊等控制項需要）
            _send_vk(VK_SPACE, 0x39)
        elif self._eng_flush():
            _send_unicode_chars(' ')

    def _send_daqian_seq(self, seq: str):
        for ch in seq:
            pair = _DAQIAN_KEY.get(ch)
            if pair:
                _send_vk(*pair)
        self._ime_composing = True   # 已送注音鍵，IME 組字區有字

    def _error_beep(self):
        queueHandler.queueFunction(queueHandler.eventQueue, self._error_beep_now)

    @staticmethod
    def _error_beep_now():
        try:
            winsound.Beep(440, 80)
        except Exception:
            pass

    # ── Nemeth 子模式（comp8 內嵌）────────────────────────

    def _nemeth_sub_enter(self):
        """進入 Nemeth 子模式：先清掉目前 eng_buf，再報「數學」。"""
        if self._eng_buf:
            # 電腦點字每格都已即時送出，只要清緩衝
            self._eng_clear()
            self._eng_sync_display()
        self._nemeth_sub = True
        self._nemeth_buf = []
        ui.message('數學')

    def _nemeth_flush(self):
        """
        空白鍵確認：貪婪最長匹配把 _nemeth_buf 翻譯成符號送出。
        字母格（NABCC 有對應字母）查不到 Nemeth 時直接送字母。
        送出後退出子模式，語音報「電腦點字」。
        """
        buf = list(self._nemeth_buf)
        self._nemeth_buf = []
        self._nemeth_sub = False

        out = []
        i = 0
        while i < len(buf):
            matched = False
            # 貪婪最長匹配 Nemeth 表
            for length in range(min(_NEMETH_MAX_LEN, len(buf) - i), 0, -1):
                key = tuple(buf[i:i + length])
                ch = _NEMETH.get(key)
                if ch is not None:
                    out.append(ch)
                    i += length
                    matched = True
                    break
            if not matched:
                # fallback：查 NABCC
                b = buf[i]
                if 0 < b < 64:
                    fb = _NABCC[b]
                    if fb != ' ':
                        out.append(fb)
                    else:
                        self._error_beep()
                else:
                    self._error_beep()
                i += 1
        if out:
            _send_unicode_chars(''.join(out))
        ui.message('電腦點字')
