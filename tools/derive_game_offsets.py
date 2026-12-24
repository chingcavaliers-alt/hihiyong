"""由「執行中的遊戲」推算新版 game.exe 的資料位置（沒有對應的 Game.pdb 時的後備做法）。

遊戲小改版時，全域物件（GLGaeaClient、背包表、好友、大地圖視窗…）和虛擬函式表的位置會整體平移，
但結構內部的欄位偏移通常不變。這支工具拿「上一個已驗證的版本」(offsets_db\\<Build>.ini) 當參考，
在執行中的遊戲記憶體裡找出每個全域物件的新位置，逐項用資料內容驗證（角色名字 / 血量、道具表、字串表、
視角矩陣、好友表、視窗名稱…），全部通過才輸出；任何一項對不上就失敗，不輸出猜的結果。

只讀遊戲記憶體（OpenProcess 0x0410），不寫入、不注入。
用法：python -I derive_game_offsets.py --exe game.exe --pid 1234 [--pid 5678] --out 輸出.ini [--db offsets_db]
"""
import argparse
import ctypes
import re
import struct
import sys
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

TOOL_VERSION = 31          # 要和參考 INI / 管理器 GAME_OFFSETS_TOOL_VERSION 相同
SEARCH_GAEA = 0x300000     # 找 GLGaeaClient 時，相對參考位置最多平移多遠
SEARCH_NEAR = 0x6000       # 其他全域物件相對 Gaea 平移量的搜尋範圍
SEARCH_WIDE = 0x80000      # 附近找不到時放寬的範圍
SEARCH_VFT = 0x100000      # 虛擬函式表平移量上限

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi")
k32.OpenProcess.restype = ctypes.c_void_p


class Derive(Exception):
    pass


# ----------------------------------------------------------------- 讀遊戲記憶體
def rd(h, addr, n):
    buf = ctypes.create_string_buffer(n)
    got = ctypes.c_size_t()
    if not k32.ReadProcessMemory(ctypes.c_void_p(h), ctypes.c_void_p(addr), buf, n, ctypes.byref(got)) or got.value != n:
        return None
    return buf.raw


def rd_chunks(h, addr, n):
    out = bytearray()
    off = 0
    while off < n:
        c = min(0x10000, n - off)
        d = rd(h, addr + off, c)
        out += d if d else b"\0" * c
        off += c
    return bytes(out)


def u64(h, a):
    d = rd(h, a, 8)
    return struct.unpack("<Q", d)[0] if d else None


def i32(h, a):
    d = rd(h, a, 4)
    return struct.unpack("<i", d)[0] if d else None


def u32(h, a):
    d = rd(h, a, 4)
    return struct.unpack("<I", d)[0] if d else None


def isptr(h, q):
    return bool(q) and 0x10000 < q < 0x7FFFFFFFFFFF and rd(h, q, 8) is not None


class Game:
    def __init__(self, pid):
        self.pid = pid
        self.h = k32.OpenProcess(0x0410, 0, pid)
        if not self.h:
            raise Derive(f"打不開遊戲行程 {pid}")
        mods = (ctypes.c_void_p * 1)()
        need = wintypes.DWORD()
        psapi.EnumProcessModules(ctypes.c_void_p(self.h), mods, 8, ctypes.byref(need))
        self.base = mods[0]
        hdr = rd(self.h, self.base, 0x1000)
        if not hdr or hdr[:2] != b"MZ":
            raise Derive("讀不到 game.exe 標頭")
        pe = struct.unpack_from("<I", hdr, 0x3C)[0]
        n = struct.unpack_from("<H", hdr, pe + 6)[0]
        opt = struct.unpack_from("<H", hdr, pe + 20)[0]
        self.image_size = struct.unpack_from('<I', hdr, pe + 0x50)[0]
        self.build = f"{struct.unpack_from('<I', hdr, pe + 8)[0]:08X}-{self.image_size:X}"
        self.secs = {}
        so = pe + 24 + opt
        for i in range(n):
            nm, vs, va, rs, ro = struct.unpack_from("<8sIIII", hdr, so + i * 40)
            self.secs.setdefault(nm.rstrip(b"\0").decode(errors="replace"), []).append((va, vs))
        for need_sec in (".data", ".rdata", ".text"):
            if need_sec not in self.secs:
                raise Derive(f"game.exe 沒有 {need_sec} 區段")
        self.data_va, self.data_size = self.secs[".data"][0]
        self.rdata = self.secs[".rdata"][0]
        self.text = [(va, va + vs) for va, vs in self.secs[".text"]]
        self.data = rd_chunks(self.h, self.base + self.data_va, self.data_size)

    def in_rdata(self, rva):
        return self.rdata[0] <= rva < self.rdata[0] + self.rdata[1]

    def in_text(self, rva):
        return any(a <= rva < b for a, b in self.text)

    def vft_of(self, addr):
        """物件第一個 qword（虛擬函式表位址）轉成 RVA；不像虛擬函式表就回 None。"""
        q = u64(self.h, addr)
        if q is None:
            return None
        rva = q - self.base
        return rva if self.in_rdata(rva) else None

    def looks_like_vft(self, rva):
        """虛擬函式表：連續幾個 qword 都指向 .text。"""
        d = rd(self.h, self.base + rva, 32)
        if not d:
            return False
        return all(self.in_text(q - self.base) for q in struct.unpack("<4Q", d))


# ----------------------------------------------------------------- 參考 INI
def read_ini(path):
    vals = {}
    for line in Path(path).read_text(encoding="utf-16").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    return vals


def pick_reference(db, build):
    """offsets_db 裡最接近目標版本、Status=OK、工具版本相同的一份。"""
    want = int(build.split("-")[0], 16)
    best = None
    for f in Path(db).glob("*.ini"):
        try:
            v = read_ini(f)
        except Exception:
            continue
        if v.get("Status") != "OK" or v.get("Build") == build or "GaeaInstanceRva" not in v:
            continue
        if not v.get("ToolVersion", "").isdigit() or int(v["ToolVersion"]) != TOOL_VERSION:
            continue
        try:
            stamp = int(v["Build"].split("-")[0], 16)
        except Exception:
            continue
        key = (stamp <= want, -abs(want - stamp))   # 優先「比目標舊、最接近」的版本
        if best is None or key > best[0]:
            best = (key, v)
    if not best:
        raise Derive("offsets_db 裡沒有可當參考的已知版本位置資料")
    return best[1]


# ----------------------------------------------------------------- 找各個全域物件
class Finder:
    def __init__(self, g, ref):
        self.gaea_far = False
        self.g, self.ref = g, ref
        self.H = lambda key: int(ref[key].split("|")[0], 16)

    def has_off(self, *names):
        return all(n in self.ref for n in names)

    def data_u64(self, rva):
        i = rva - self.g.data_va
        if i < 0 or i + 8 > len(self.g.data):
            return None
        return struct.unpack_from("<Q", self.g.data, i)[0]

    # GLGaeaClient：角色名字、血量、地圖
    def valid_gaea(self, rva):
        g, H = self.g, self.H
        i = rva - g.data_va
        need = H("CharOffset") + max(H("HpMaxOffset"), H("CharNameOffset") + 40, 0x20)
        if i < 0 or i + need >= len(g.data) or i + H("LandPtrOffset") + 8 >= len(g.data):
            return False
        q = struct.unpack_from("<Q", g.data, i)[0]
        if not g.in_rdata(q - g.base):
            return False
        c = i + H("CharOffset")
        hp = struct.unpack_from("<i", g.data, c + H("HpNowOffset"))[0]
        mx = struct.unpack_from("<i", g.data, c + H("HpMaxOffset"))[0]
        if not (0 < hp <= mx <= 2_000_000_000):
            return False
        raw = g.data[c + H("CharNameOffset"):c + H("CharNameOffset") + 34].split(b"\0")[0]
        if not (1 <= len(raw) <= 33):
            return False
        try:
            name = raw.decode("cp950")
        except UnicodeDecodeError:
            return False
        if not name.isprintable():
            return False
        land = struct.unpack_from("<Q", g.data, i + H("LandPtrOffset"))[0]
        if not isptr(g.h, land):
            return False
        mid = i32(g.h, land + H("LandMapIdOffset"))
        return mid is not None and 0 < mid < 100000

    def find_gaea(self):
        ref = self.H("GaeaInstanceRva")
        hits = []
        for d in range(-SEARCH_GAEA, SEARCH_GAEA + 1, 8):
            if self.valid_gaea(ref + d):
                hits.append(d)
        if not hits:
            # 12/09 6B1759FE 版：其他全域物件只平移 +0x2000 左右，GLGaeaClient 卻搬到 -0x398FA0（超出搜尋範圍）→ 整個 .data 掃一遍，只有一處對得上才採用
            hits = [rva - ref for rva in range(self.g.data_va, self.g.data_va + len(self.g.data) - 0x400, 8) if self.valid_gaea(rva)]
            if len(hits) != 1:
                raise Derive("找不到 GLGaeaClient（角色可能還沒登入遊戲）" if not hits else f"GLGaeaClient 有 {len(hits)} 個候選，無法決定")
            self.gaea_far = True    # Gaea 單獨搬走：其他全域物件不能拿它的平移量當起點
        return min(hits, key=abs)

    # 其他全域物件
    def nearest(self, key, validator, around, span=SEARCH_NEAR):
        ref = self.H(key)
        hits = []
        for d in range(around - span, around + span + 1, 8):
            try:
                if validator(ref + d):
                    hits.append(d)
            except (struct.error, TypeError):
                pass
        if not hits:
            return None
        return min(hits, key=lambda d: abs(d - around))

    def nearest_by_vft(self, key, validator, around, vkey, other_vft, other_vkey, span=SEARCH_NEAR):
        """內介面：前後相鄰的幾個位置都過得了 v_inner（12/09 6B1759FE：+0x20B0 / +0x20B8 / +0x20D0，指向同一批視窗），
        取「虛擬函式表平移量」最接近 ViewPort 虛擬函式表平移量的那個（真正的物件虛擬函式表和其他物件一起平移）。"""
        if other_vft is None:
            return None
        want = other_vft - self.H(other_vkey)
        ref, best = self.H(key), None
        for d in range(around - span, around + span + 1, 8):
            try:
                if not validator(ref + d):
                    continue
            except (struct.error, TypeError):
                continue
            v = self.g.vft_of(self.g.base + ref + d)
            if v is None:
                continue
            score = (abs(v - self.H(vkey) - want), abs(d - around))
            if best is None or score < best[0]:
                best = (score, d)
        return best[1] if best else None

    def v_itemman(self, rva):
        g, H = self.g, self.H
        arr = self.data_u64(rva + H("ItemManPpItemOffset"))
        if not isptr(g.h, arr):
            return False
        d = rd(g.h, arr, 0x400 * 8)
        if not d:
            return False
        ptrs = struct.unpack("<1024Q", d)
        if sum(1 for q in ptrs if isptr(g.h, q)) < 200:
            return False
        names = 0
        for q in ptrs[1:40]:
            it = u64(g.h, q) if q else None
            s = rd(g.h, it + H("ItemNameOffset"), 12) if it else None
            if s and re.match(rb"IN_\d{3}_\d{3}\x00", s):
                names += 1
        return names >= 3

    def v_strtable(self, rva):
        g, H = self.g, self.H
        head = self.data_u64(rva + H("ItemStringMapOffset"))
        size = self.data_u64(rva + H("ItemStringMapOffset") + 8)
        return isptr(g.h, head) and size is not None and 1000 < size < 5_000_000

    def v_viewport(self, rva):
        g, H = self.g, self.H
        if g.vft_of(g.base + rva) is None:
            return False
        r = rd(g.h, g.base + rva + H("ViewPortRectOffset"), 16)
        if not r:
            return False
        x, y, w, hh = struct.unpack("<4i", r)
        if not (x == 0 and y == 0 and 320 <= w <= 8000 and 240 <= hh <= 8000):
            return False
        m = rd(g.h, g.base + rva + H("ViewMatrixOffset"), 12)
        return bool(m) and all(abs(v) <= 1.001 for v in struct.unpack("<3f", m))

    def v_inner(self, rva):
        g, H = self.g, self.H
        if g.vft_of(g.base + rva) is None:
            return False
        ok = 0
        for key in ("InnerPartyWindowOffset", "InnerFriendWindowOffset", "InnerBusWindowOffset",
                    "InnerDialogueWindowOffset", "InnerInvWindowOffset", "InnerNewMapWindowOffset"):
            w = u64(g.h, g.base + rva + H(key))
            nm = rd(g.h, w + H("UiNameOffset"), 12) if isptr(g.h, w) else None
            if nm and (nm.startswith(b"BASIC_WINDOW") or nm.startswith(b"BASE_WINDOW")):
                ok += 1
        return ok >= 4

    def v_stage(self, rva):
        g, H = self.g, self.H
        if g.vft_of(g.base + rva) is None:
            return False
        return isptr(g.h, self.data_u64(rva + H("GlobalStageActiveOffset"))) and isptr(g.h, self.data_u64(rva + H("GlobalStageLobyOffset")))

    def v_friend(self, rva):
        g, H = self.g, self.H
        head = self.data_u64(rva + H("FriendMapOffset"))
        cnt = self.data_u64(rva + H("FriendMapOffset") + 8)
        if not isptr(g.h, head) or cnt is None or cnt > 600:
            return False
        flag = rd(g.h, head + 0x19, 1)
        return bool(flag) and flag[0] == 1

    def v_friend_named(self, rva):
        """好友表裡至少有一個人、名字讀得出來。空的 std::map 到處都有（11/15 推到附近一個空表，組隊全部「不在好友名單」）。"""
        if not self.v_friend(rva):
            return False
        g, H = self.g, self.H
        head = self.data_u64(rva + H("FriendMapOffset"))
        cnt = self.data_u64(rva + H("FriendMapOffset") + 8)
        if not cnt:
            return False
        root = u64(g.h, head + 8)
        node = rd(g.h, root, 0x40) if isptr(g.h, root) else None
        if not node or node[0x19]:
            return False
        size, cap = struct.unpack_from("<QQ", node, 0x30)
        if not 1 <= size <= 33:
            return False
        raw = node[0x20:0x20 + size] if cap < 16 else rd(g.h, struct.unpack_from("<Q", node, 0x20)[0], size)
        try:
            return bool(raw) and raw.decode("cp950").isprintable()
        except UnicodeDecodeError:
            return False

    def v_party(self, rva):
        g, H = self.g, self.H
        pid_ = self.data_u64(rva + H("PartyIdOffset"))
        vb = self.data_u64(rva + H("PartyMapOffset"))
        ve = self.data_u64(rva + H("PartyMapOffset") + 8)
        if pid_ is None or vb is None or ve is None:
            return False
        if (pid_ & 0xFFFFFFFF) != 0xFFFFFFFF and (pid_ & 0xFFFFFFFF) > 1_000_000:
            return False
        if vb == 0 and ve == 0:
            return (pid_ & 0xFFFFFFFF) == 0xFFFFFFFF
        sz = H("PartyEntrySize")
        return isptr(g.h, vb) and ve >= vb and (ve - vb) % sz == 0 and (ve - vb) // sz <= 16

    def v_daily(self, rva):
        """每日任務狀態：日期（從 1970 起的第幾天）合理、列數合理。要開過 T 視窗才有資料，沒開過全是 0 → 不算。"""
        today = self.data_u64(rva + self.H("DailyTodayOffset"))
        cnt = self.data_u64(rva + self.H("DailyCountOffset"))
        if today is None or cnt is None:
            return False
        today &= 0xFFFFFFFF
        cnt &= 0xFFFFFFFF
        return 19000 < today < 30000 and 1 <= cnt <= self.H("DailyRowCount")

    def v_quick(self, rva):
        n = self.H("QuickKeysCount")
        d = rd(self.g.h, self.g.base + rva, 4 * n)
        if not d:
            return False
        v = struct.unpack("<%di" % n, d)
        return all(0 < x < 256 for x in v) and len(set(v)) == len(v)

    def v_quick_loose(self, rva):
        """沒有開頭可核對時（tail / 只看掃描碼）：等差 / 等比的數列（1,2,3,…、1,2,4,8,… 這類編號 / 位元表）不算。
        有開頭可核對時不能擋：12/20 另一台道具快捷欄設成數字鍵 4～9（掃描碼 5..10 連號），221 一律擋掉連號，
        推算和執行時都採用差 0x20 的錯表，每日討伐按起點卡一直沒回到起點。"""
        if not self.v_quick(rva):
            return False
        v = struct.unpack("<%di" % self.H("QuickKeysCount"), rd(self.g.h, self.g.base + rva, 4 * self.H("QuickKeysCount")))
        steps = {b - a for a, b in zip(v, v[1:])}
        ratios = {b / a for a, b in zip(v, v[1:])}
        return len(steps) > 1 and len(ratios) > 1

    def v_quick_tail(self, rva):
        """strict 找不到時的中間一關：快捷鍵表前面緊接著的兩個值一定是 (2, 3)（固定開頭的最後兩項）。
        只看「6 個不重複的掃描碼」會誤中差 8 位元組的位置：把開頭的 (2, 3) 當成前兩個快捷鍵（變成 1、2），
        後面每一格都錯兩格，按錯鍵（2026-11-09 另一台電腦實際發生：召喚傭兵按到 E = 命運箱子、召喚寵物按到 W = 前點卡）。"""
        if not self.v_quick_loose(rva):
            return False
        d = rd(self.g.h, self.g.base + rva - 8, 8)
        return bool(d) and struct.unpack("<2i", d) == (2, 3)

    def v_quick_head(self, rva):
        """遊戲更新後固定開頭的最後兩項會變（2→3：11/14 6AF77EDC 實測 1,1,1.0f,1.0f,3,3），strict 就全部落空，
        接著 v_quick_tail 誤中差 0x20 的位置（前面剛好是下一段的 2,3；那裡是 4..9），快捷欄每一格都按錯鍵（寵物卡變成 6）。
        中間再加一關：前面 24 位元組的前 4 項（1,1,1.0f,1.0f）對得上就算。"""
        if not self.v_quick(rva):
            return False
        d = rd(self.g.h, self.g.base + rva - 24, 16)
        return bool(d) and struct.unpack("<4i", d) == (1, 1, 0x3F800000, 0x3F800000)

    def v_quick_shape(self, rva):
        """前面 24 位元組其實是遊戲選項（兩個開關 0/1、兩個 0～1 的比例、兩個 0～10 的小整數），每台電腦值不同：
        11/15 另一台電腦開頭和這台不同，head 對不上、tail 誤中差 0x20 的位置（0x1504310）。只看形狀（和管理程式執行時的核對相同）。"""
        if not self.v_quick(rva):
            return False
        d = rd(self.g.h, self.g.base + rva - 24, 24)
        if not d:
            return False
        a, b, f1, f2, c, e = struct.unpack("<2i2f2i", d)
        if not any(struct.unpack("<6i", d)):   # 開頭 24 位元組全 0：是別的表（12/16 6B216B90 誤中 0x15C5E58）
            return False
        # 12/07 6B15D616 另一台：正確位置的兩個比例是 1.1f / 1.1f（超過 1 就被擋），反而採用差 0x130 的錯表（比例 0f / 1.4e-45f，
        # 其實是整數 1 被當成 float 讀）。比例放寬到 0～4，但非 0 的極小值（整數誤讀成 float）不算
        ok = lambda f: f == 0 or 1e-6 <= f <= 4
        return a in (0, 1) and b in (0, 1) and ok(f1) and ok(f2) and 0 <= c <= 10 and 0 <= e <= 10

    def v_quick_strict(self, rva):
        """在 v_quick 之外，還要求前面 24 位元組是已知的固定開頭（1,1,1.0f,1.0f,2,3）。
        11/06 發現只看「6 個不重複的掃描碼」會誤中旁邊另一張表（差 0x60），按錯鍵。"""
        if not self.v_quick(rva):
            return False
        d = rd(self.g.h, self.g.base + rva - 24, 24)
        return bool(d) and struct.unpack("<6i", d) == (1, 1, 0x3F800000, 0x3F800000, 2, 3)


# ----------------------------------------------------------------- 虛擬函式表
def crow_vft(g, f, land, list_key="LandCrowListOffset"):
    """怪物（或採集物，list_key 換成 LandMaterialListOffset）清單裡最常見的虛擬函式表。"""
    H = f.H
    lst = land + H(list_key)
    amt = i32(g.h, lst)
    node = u64(g.h, lst + H("CrowListHeadOffset"))
    vs = {}
    for _ in range(min(amt or 0, 50)):
        if not node:
            break
        nb = rd(g.h, node, H("CrowNodeNextOffset") + 8)
        if not nb:
            break
        obj = struct.unpack_from("<Q", nb, H("CrowNodeDataOffset"))[0]
        node = struct.unpack_from("<Q", nb, H("CrowNodeNextOffset"))[0]
        r = g.vft_of(obj) if obj else None
        if r is not None:
            vs[r] = vs.get(r, 0) + 1
    return max(vs, key=vs.get) if vs else None


def window_vft(g, f, inner_rva, key):
    w = u64(g.h, g.base + inner_rva + f.H(key))
    return g.vft_of(w) if isptr(g.h, w) else None


def vft_delta(old_list, new_rva):
    d = new_rva - old_list[0]
    return d if abs(d) <= SEARCH_VFT else None


# ----------------------------------------------------------------- 推算
def anchors(deltas, gaea_last=False, gaea_far=False):
    """搜尋其他全域物件時的平移量起點（不重複，依序）：Gaea、已找到的其他物件（中位數優先）、0；
    gaea_last 時 Gaea 放到最後，gaea_far（Gaea 單獨搬走）時不用 Gaea。
    中位數：12/09 6B1759FE 版大多數物件平移 +0x2000～+0x20B0，道具表 +0x2390、字串表 +0x20CA0；
    以第一個找到的道具表為起點，好友表會選到 +0x25E0 那張每個角色都一樣的表（真正的在 +0x20A0）。"""
    others = [d for k, d in deltas.items() if k != "GaeaInstanceRva"]
    if others:
        others = [sorted(others)[(len(others) - 1) // 2]] + others
    g = [deltas["GaeaInstanceRva"]] if "GaeaInstanceRva" in deltas and not gaea_far else []
    out = []
    for d in (others + [0] + g) if gaea_last else (g + others + [0]):
        if d not in out:
            out.append(d)
    return out


def derive_one(g, ref):
    f = Finder(g, ref)
    H = f.H
    deltas = {}
    log = []
    dg = f.find_gaea()
    deltas["GaeaInstanceRva"] = dg
    gaea_rva = H("GaeaInstanceRva") + dg
    for key, validator in (("ItemManInstanceRva", f.v_itemman), ("StringTableInstanceRva", f.v_strtable),
                           ("ViewPortInstanceRva", f.v_viewport), ("InnerInterfaceRva", f.v_inner),
                           ("GlobalStageRva", f.v_stage), ("FriendInstanceRva", f.v_friend)):
        d = None
        # 平移量的起點：先用 Gaea 的，再用已找到的其他全域物件的（12/09 6B1759FE 版 Gaea 單獨搬走，其他物件都只平移 +0x2000 左右），最後用 0
        for around in anchors(deltas, gaea_far=f.gaea_far):
            if key == "FriendInstanceRva":     # 先找有好友、名字讀得出來的；所有行程都沒好友才退回只看表的形狀
                d = f.nearest(key, f.v_friend_named, around)
            if d is None and key == "InnerInterfaceRva" and "ViewPortInstanceRva" in deltas:
                d = f.nearest_by_vft(key, validator, around, "InnerInterfaceVftableRvas",
                                     g.vft_of(g.base + H("ViewPortInstanceRva") + deltas["ViewPortInstanceRva"]), "ViewPortVftableRvas")
            if d is None:
                d = f.nearest(key, validator, around)
            if d is None:   # 12/02 6B0F929F 版：道具表和 Gaea 的平移量差了 0xE070（超過 SEARCH_NEAR）→ 放寬範圍再找一次，一樣要驗證通過
                d = f.nearest(key, validator, around, SEARCH_WIDE)
            if d is not None:
                break
        if d is None:
            raise Derive(f"對不上 {key}")
        deltas[key] = d
    # 隊伍：和好友相鄰；沒有隊伍時資料很空，先試和好友同一個平移量
    df = deltas["FriendInstanceRva"]
    if f.v_party(H("PartyInstanceRva") + df):
        deltas["PartyInstanceRva"] = df
    else:
        d = f.nearest("PartyInstanceRva", f.v_party, df, 0x400)
        if d is None:
            raise Derive("對不上 PartyInstanceRva")
        deltas["PartyInstanceRva"] = d
    # 外介面：和內介面相鄰的固定距離
    di = deltas["InnerInterfaceRva"]
    for d in sorted(range(di - 0x200, di + 0x201, 8), key=lambda x: abs(x - di)):
        if g.vft_of(g.base + H("OuterInstanceRva") + d) is not None:
            deltas["OuterInstanceRva"] = d
            break
    else:
        raise Derive("對不上 OuterInstanceRva")
    # 快捷鍵：有固定的 6 個掃描碼
    if "QuickKeysRva" in ref:
        # 起點：其他全域物件的平移量（和快捷鍵表一起平移）優先，Gaea 最後（12/09 Gaea 單獨搬走）。
        # 12/16 6B216B90：全域物件分兩群平移（ViewPort / GlobalStage +0x3D080、其他 +0x494B0），中位數落在另一群，
        # 只用第一個起點時形狀誤中 0x15C5E58 的 1..8 表 → 參考位置最接近快捷鍵表的那個物件的平移量排第一，其餘依序試
        qref = f.H("QuickKeysRva")
        near = sorted((k for k in deltas if k != "GaeaInstanceRva" and k in ref), key=lambda k: abs(f.H(k) - qref))
        starts = []
        for a in [deltas[near[0]]] * bool(near) + list(anchors(deltas, gaea_last=True, gaea_far=f.gaea_far)) + [dg]:
            if a not in starts:
                starts.append(a)

        def first(*vals):
            for a in starts:
                hits = [x for x in (f.nearest("QuickKeysRva", v, a) for v in vals) if x is not None]
                if hits:
                    return min(hits, key=lambda x: abs(x - a))
            return None
        d = first(f.v_quick_strict)
        if d is None:   # 完整開頭對不上：「開頭前 4 項」和「只看形狀」一起找、取最接近起點的，再不行退到「前面緊接著 (2, 3)」、只看掃描碼
            # 12/05 6B12B2FC 版另一台：真正的位置只過得了「形狀」，「開頭前 4 項」先誤中差 0x130 的另一張表就採用了 →
            # 叫雇傭兵從 Q 變成按 3、寵物從 A 變成按 6（這台推算的平移量和 Gaea 完全一樣）
            d = first(f.v_quick_head, f.v_quick_shape)
        if d is None:
            d = first(f.v_quick_tail)
        if d is None:
            d = first(f.v_quick_loose)
        if d is None:
            raise Derive("對不上 QuickKeysRva")
        deltas["QuickKeysRva"] = d
    # 每日任務狀態：打開過 T 視窗才有資料，只能靠前後已驗證的全域物件夾住（兩邊平移量相同才採用）
    if "DailyStateRva" in ref:
        old = H("DailyStateRva")
        near = {k: d for k, d in deltas.items() if not (f.gaea_far and k == "GaeaInstanceRva")}
        lo = [(H(k), d) for k, d in near.items() if H(k) < old]
        hi = [(H(k), d) for k, d in near.items() if H(k) > old]
        if lo and hi:
            dlo = max(lo)[1]
            dhi = min(hi)[1]
            if dlo == dhi:
                deltas["DailyStateRva"] = dlo
            else:   # 前後平移量不同（這版小幅改動）：夾在兩者之間逐格試，資料看起來像每日任務（日期合理、列數合理）且只有一個才採用
                good = [d for d in range(min(dlo, dhi), max(dlo, dhi) + 1, 8) if f.v_daily(old + d)]
                if len(good) == 1:
                    deltas["DailyStateRva"] = good[0]
        if "DailyStateRva" not in deltas:
            # 12/09 6B1759FE 版：每日任務狀態和前後物件的平移量都不同（+0x2AD00，前後是 +0x2000 / +0x20A0）→ 整個 .data 找，
            # 有開過 T（日期 / 列數合理）而且只有一處才採用
            good = [rva - old for rva in range(g.data_va, g.data_va + len(g.data) - 0x40, 8) if f.v_daily(rva)]
            if len(good) == 1:
                deltas["DailyStateRva"] = good[0]
    # 虛擬函式表
    vdelta = {}
    old_v = lambda key: [int(x, 16) for x in ref[key].split("|")]
    q = g.vft_of(g.base + gaea_rva)
    d = vft_delta(old_v("GaeaVftableRvas"), q) if q is not None else None
    if d is None:
        raise Derive("對不上 GaeaVftableRvas")
    vdelta["GaeaVftableRvas"] = d
    for key, inst in (("ViewPortVftableRvas", "ViewPortInstanceRva"), ("InnerInterfaceVftableRvas", "InnerInterfaceRva"),
                      ("OuterVftableRvas", "OuterInstanceRva")):
        if key in ref:
            q = g.vft_of(g.base + H(inst) + deltas[inst])
            d = vft_delta(old_v(key), q) if q is not None else None
            if d is None:
                raise Derive(f"對不上 {key}")
            vdelta[key] = d
    inner_rva = H("InnerInterfaceRva") + deltas["InnerInterfaceRva"]
    for key, off in (("PartyWindowVftableRvas", "InnerPartyWindowOffset"), ("ModalWindowVftableRvas", "InnerModalWindowOffset")):
        if key in ref:
            q = window_vft(g, f, inner_rva, off)
            d = vft_delta(old_v(key), q) if q is not None else None
            if d is None:
                raise Derive(f"對不上 {key}")
            vdelta[key] = d
    land = u64(g.h, g.base + gaea_rva + H("LandPtrOffset"))
    q = crow_vft(g, f, land) if isptr(g.h, land) else None
    if q is not None:
        d = vft_delta(old_v("CrowVftableRvas"), q)
        if d is not None:
            vdelta["CrowVftableRvas"] = d
    # 採集物：附近有採集物就直接看它的虛擬函式表（各個虛擬函式表的平移量不一定相同，這版 Material 就和別的不一樣）
    if "MaterialVftableRvas" in ref and "MaterialVftableRvas" not in vdelta and isptr(g.h, land):
        try:
            q = crow_vft(g, f, land, "LandMaterialListOffset")
        except KeyError:
            q = None
        d = vft_delta(old_v("MaterialVftableRvas"), q) if q is not None else None
        if d is not None:
            vdelta["MaterialVftableRvas"] = d
    # 沒有物件可看的（這張圖沒有怪 / 沒有採集物）：用其他已驗證的平移量當候選，只有「看起來像虛擬函式表」的候選才採用
    for key in ("CrowVftableRvas", "MaterialVftableRvas"):
        if key in vdelta or key not in ref:
            continue
        cands = sorted(set(vdelta.values()))
        ok = [c for c in cands if g.looks_like_vft(old_v(key)[0] + c)]
        if len(ok) != 1:
            if key == "MaterialVftableRvas":   # 只有採集功能用：附近沒有採集物又對不上就先留空，其他功能照常用
                continue
            raise Derive(f"無法確認 {key}（候選 {len(ok)} 個）")
        vdelta[key] = ok[0]
    return deltas, vdelta, f.gaea_far


def compose(ref, deltas, vdelta, build, gaea_far=False):
    out = {}
    unhandled = []
    for k, v in ref.items():
        if k in ("Status", "ToolVersion", "ResolvedAt", "Build", "Error"):
            continue
        if k in deltas:
            out[k] = f"0x{int(v, 16) + deltas[k]:X}"
        elif k in vdelta:
            out[k] = "|".join(f"0x{int(x, 16) + vdelta[k]:X}" for x in v.split("|"))
        elif re.search(r"Rvas?$", k):
            unhandled.append(k)
            if k == "DailyStateRva":
                continue
            if k == "MaterialVftableRvas":
                out["MaterialError"] = "新版推算時附近沒有採集物，無法確認採集物位置（採集功能暫不可用）"
                continue
            raise Derive(f"無法推算 {k}")
        else:
            out[k] = v
    if "DailyStateRva" not in out and "DailyStateRva" in ref and "PartyInstanceRva" in ref and "PartyInstanceRva" in out:
        # 12/24 6B2CF602：6B1759FE 起 Gaea 和每日任務狀態分開搬，Gaea-0x30B0 已經不成立（推出 0x181F250，實際在隊伍表前面）；
        # 6B1A89E4 / 6B216B90 / 6B226BCE 都是 PartyInstanceRva-0x15F0 → 沿用參考版本和隊伍表的距離。讀取端會檢查日期 / 列數。
        out["DailyStateRva"] = f"0x{int(out['PartyInstanceRva'], 16) + int(ref['DailyStateRva'], 16) - int(ref['PartyInstanceRva'], 16):X}"
        out["DailyNote"] = "DailyStateRva 沿用參考版本和 PartyInstanceRva 的距離（推算當下沒辦法用資料確認）"
    elif "DailyStateRva" not in out and "GaeaInstanceRva" in out and not gaea_far:   # Gaea 單獨搬走時這個距離不成立
        # 2026-11-22：推不出來時以前直接拿掉，下一版用這版當參考也沒有，6B013031 起一路都讀不到每日任務。
        # 6AEDB170 起每個版本都是 GaeaInstanceRva-0x30B0（11/22 6B019B54 實機核對），先用這個距離；讀取端會檢查日期 / 列數。
        out["DailyStateRva"] = f"0x{int(out['GaeaInstanceRva'], 16) - 0x30B0:X}"
        out["DailyNote"] = "DailyStateRva 用 GaeaInstanceRva-0x30B0（推算當下沒辦法用資料確認）"
    elif "DailyStateRva" in unhandled:
        out["DailyError"] = "新版推算時無法確認每日任務狀態位置"
    out = {"Build": build, **out}
    return out


# ----------------------------------------------------------------- 角色欄位（結構內部偏移）
# 2026-11-15 改版：GLCharacter 中間插了新欄位，後面的欄位整串 +0x118 / +0x140，只驗證名字 / 血量的推算沒發現，
# 寵物 / 雇傭兵 / 快捷欄 / 每日道具到期 / 座標全部讀錯。這裡拿舊版 game.exe（game_ref\<參考版本>.exe）和新版比對：
# 程式碼裡「mov reg,[reg+欄位偏移]」這種指令前後的機器碼當特徵，到新版找同一處、讀出新的偏移；
# 找不到的欄位用前後已確定欄位的平移量推（兩邊相同才採用），再用執行中的遊戲記憶體逐項核對（座標、裝備、時間、寵物）。
CHAR_FIELDS = ("CharNameOffset", "CharClassOffset", "MoneyOffset", "ExpNowOffset", "HpNowOffset", "HpMaxOffset",
               "PutOnItemsOffset", "SkillQuickActOffset", "SkillQuickOffset", "ActionQuickOffset", "InvenOffset",
               "BankOffset", "AutoSkillActiveOffset", "AutoHuntOffset", "CoolMapTypeOffset", "MagicDollOffset",
               "SkillFactOffset", "QItemFactOffset", "VehicleOnOffset", "CharPosOffset", "CharActionOffset",
               "CharActStateOffset", "CharTargetOffset", "CharTarNumOffset", "CharTarIdsOffset", "RunSkillOffset",
               "ActiveSkillOffset", "CharSummonGuidOffset", "VehicleReqOffset", "VehicleActiveOffset",
               "CharMouseTargetOffset", "CharMyTargetOffset")
GAEA_FIELDS = ("PetValidOffset", "SummonValidOffset", "ServerTimeOffset")   # GLGaeaClient 上、角色物件後面的欄位


def exe_text(path):
    b = Path(path).read_bytes()
    pe = struct.unpack_from("<I", b, 0x3C)[0]
    n = struct.unpack_from("<H", b, pe + 6)[0]
    opt = struct.unpack_from("<H", b, pe + 20)[0]
    for i in range(n):
        nm, vs, va, rs, ro = struct.unpack_from("<8sIIII", b, pe + 24 + opt + i * 40)
        if nm.rstrip(b"\0") == b".text":
            return b[ro:ro + rs]
    raise Derive(f"{path} 沒有 .text 區段")


def field_votes(old, new, x):
    """舊版程式碼裡用到偏移 x（disp32）的指令，在新版找到同樣前後文時讀出的新偏移，回傳 {新偏移: 票數}。"""
    pat = struct.pack("<I", x)
    votes = {}
    i = old.find(pat, 2)
    seen = 0
    while i != -1 and seen < 300:
        m, m2 = old[i - 1], old[i - 2]
        if ((m >> 6) == 2 and (m & 7) != 4) or ((m2 >> 6) == 2 and (m2 & 7) == 4):
            seen += 1
            for nb, na in ((12, 8), (10, 8), (8, 6), (6, 4)):
                if i < nb:
                    continue
                rx = re.escape(old[i - nb:i]) + b"(?s:....)" + re.escape(old[i + 4:i + 4 + na])
                ms = [mt.start() for mt in re.finditer(rx, new)]
                if 1 <= len(ms) <= 2:
                    for q in ms:
                        v = struct.unpack_from("<I", new, q + nb)[0]
                        votes[v] = votes.get(v, 0) + 1
                    break
        i = old.find(pat, i + 1)
    return votes


class FieldCheck:
    """用執行中的遊戲核對欄位位置：True = 對、False = 不對、None = 資料不夠判斷（例如沒叫寵物）。"""
    def __init__(self, g, gaea, ref):
        self.g, self.gaea, self.ref = g, gaea, ref
        self.char = gaea + int(ref["CharOffset"], 16)

    def check(self, key, off):
        fn = getattr(self, "c_" + key, None)
        if not fn:
            return None
        try:
            return fn(off)
        except (struct.error, TypeError):
            return False

    def c_CharPosOffset(self, off):
        d = rd(self.g.h, self.char + off, 12)
        x, y, z = struct.unpack("<3f", d)
        ok = all(v == v and abs(v) < 1e6 for v in (x, y, z))
        return ok and (abs(x) > 1 or abs(z) > 1)

    def c_PutOnItemsOffset(self, off):
        size = int(self.ref.get("ItemCustomSize", "0x120"), 16)
        born = int(self.ref.get("BornTimeOffset", "0x8"), 16)
        good = 0
        for s in range(8):
            d = rd(self.g.h, self.char + off + s * size, born + 4)
            nid = struct.unpack_from("<I", d, 0)[0]
            t = struct.unpack_from("<I", d, born)[0]
            if nid not in (0, 0xFFFFFFFF) and 1_400_000_000 < t < 2_200_000_000:
                good += 1
        return True if good >= 2 else (None if good == 0 else False)

    def c_ServerTimeOffset(self, off):
        t = struct.unpack("<q", rd(self.g.h, self.gaea + off, 8))[0]
        return abs(t - datetime.now().timestamp()) < 3 * 86400

    def _flag(self, off):
        d = rd(self.g.h, self.gaea + off - 8, 9)
        p, flag = struct.unpack_from("<Q", d, 0)[0], d[8]
        if p == 0 and flag == 0:
            return None
        # 旗標前面是指向 game.exe 映像內（.data / .rdata）的指標
        return self.g.base <= p < self.g.base + self.g.image_size and flag in (0, 1)

    c_PetValidOffset = _flag
    c_SummonValidOffset = _flag


def fix_fields(g, gaea, ref, values, ref_exe, new_exe):
    """回傳 (改過的 values, 說明)；舊版 game.exe 不在就原樣回傳（欄位沿用參考版本，和以前一樣）。"""
    if not ref_exe or not Path(ref_exe).is_file():
        values["FieldNote"] = "沒有參考版本的 game.exe（game_ref），角色欄位沿用參考版本、未比對"
        return values, "skip"
    old, new = exe_text(ref_exe), exe_text(new_exe)
    char_off = int(ref["CharOffset"], 16)
    chk = FieldCheck(g, gaea, ref)
    pos = {}                                     # 欄位 → 在角色物件裡的位置（Gaea 欄位換算成角色座標）
    for k in CHAR_FIELDS:
        if k in ref:
            pos[k] = int(ref[k], 16)
    for k in GAEA_FIELDS:
        if k in ref and int(ref[k], 16) > char_off:
            pos[k] = int(ref[k], 16) - char_off
    shift, weak = {}, {}
    anchor =int(ref.get("HpMaxOffset", "0"), 16)      # 名字 / 血量已由 valid_gaea 驗證過，它們之前的欄位不動
    for k, p in pos.items():
        if p <= anchor:
            shift[k] = 0
    for k, p in pos.items():
        if k in shift or p < 0x1000:              # 太小的偏移在程式碼裡到處都是（別的結構也用），比對不可靠
            continue
        v = field_votes(old, new, int(ref[k], 16))
        top = sorted(v.items(), key=lambda kv: -kv[1])
        if top and top[0][1] >= 2 and (len(top) == 1 or top[0][1] >= 2 * top[1][1]):
            shift[k] = top[0][0] - int(ref[k], 16)
        elif len(top) == 1:
            weak[k] = top[0][0] - int(ref[k], 16)   # 只有一處對上：要和前後欄位的平移量一致才採用
    known = sorted((pos[k], shift[k]) for k in shift)
    errors = []
    for k, p in sorted(pos.items(), key=lambda kv: kv[1]):
        if k in shift:
            continue
        lo = [s for q, s in known if q < p]
        hi = [s for q, s in known if q > p]
        cands = []
        for s in ([lo[-1]] if lo else []) + ([hi[0]] if hi else []):
            if s not in cands:
                cands.append(s)
        if len(cands) == 1:
            shift[k] = cands[0]
            continue
        if weak.get(k) in cands:
            shift[k] = weak[k]
            continue
        ok = [s for s in cands if chk.check(k, int(ref[k], 16) + s)]
        if len(ok) == 1:
            shift[k] = ok[0]
        else:
            errors.append(k)
    # 有記憶體核對的欄位：比對結果核對不過、而前後平移量其中一個核對得過 → 用核對得過的
    for k in list(shift):
        if chk.check(k, int(ref[k], 16) + shift[k]) is False:
            alts = {s for _, s in known} - {shift[k]}
            good = [s for s in alts if chk.check(k, int(ref[k], 16) + s)]
            if len(good) == 1:
                shift[k] = good[0]
            else:
                del shift[k]
                errors.append(k)
    moved = 0
    for k, s in shift.items():
        if s:
            values[k] = f"0x{int(ref[k], 16) + s:X}"
            moved += 1
    if errors:
        values["FieldError"] = "新版推算時無法確認這些角色欄位（沿用參考版本，可能讀錯）：" + ",".join(sorted(errors))
    return values, f"fields moved={moved} unsure={len(errors)}"


def write_ini(path, values, status, error=""):
    lines = ["[GameOffsets]", f"Status={status}", f"ToolVersion={TOOL_VERSION}",
             f"ResolvedAt={datetime.now():%Y-%m-%d %H:%M:%S}"]
    if error:
        lines.append(f"Error={error}")
    lines += [f"{k}={v}" for k, v in values.items()]
    Path(path).write_text("\r\n".join(lines) + "\r\n", encoding="utf-16", newline="")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--exe", type=Path, required=True)
    ap.add_argument("--pid", type=int, action="append", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--ref-exe", type=Path, help="參考版本的 game.exe（預設 offsets_db 旁邊的 game_ref\\<參考版本>.exe）")
    args = ap.parse_args()
    build = ""
    try:
        errors = []
        result = None
        for pid in args.pid:
            try:
                g = Game(pid)
                build = g.build
                ref = pick_reference(args.db, build)
                deltas, vdelta, gaea_far = derive_one(g, ref)
                values = compose(ref, deltas, vdelta, build, gaea_far)
                gaea = g.base + int(ref["GaeaInstanceRva"], 16) + deltas["GaeaInstanceRva"]
                ref_exe = args.ref_exe or (args.db.parent / "game_ref" / f"{ref['Build']}.exe")
                for k in ("FieldNote", "FieldError"):   # 參考版本自己的比對說明不能沿用到新版（12/02 比對成功仍留著「沒有 game_ref」）
                    values.pop(k, None)
                try:
                    values, note = fix_fields(g, gaea, ref, values, ref_exe, args.exe)
                except Exception as exc:     # 比對失敗不擋全域位置的結果（欄位沿用參考版本，和以前一樣）
                    values["FieldNote"] = f"角色欄位比對失敗：{exc}".replace("\n", " ")
                    note = "fields failed"
                print(note)
                result = (values, ref)
                break
            except Derive as e:
                errors.append(f"{pid}: {e}")
        if not result:
            raise Derive("；".join(errors) or "沒有可用的遊戲行程")
        values, ref = result
        values["DerivedFrom"] = ref["Build"]
    except Exception as exc:
        write_ini(args.out, {"Build": build}, "FAIL", f"推算失敗：{exc}".replace("\n", " "))
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    write_ini(args.out, values, "OK")
    if re.fullmatch(r"[0-9A-F]+-[0-9A-F]*[1-9A-F][0-9A-F]*", build):
        try:
            args.db.mkdir(parents=True, exist_ok=True)
            write_ini(args.db / f"{build}.ini", values, "OK")
        except OSError as exc:
            print(f"WARN 無法寫入已知版本資料夾：{exc}", file=sys.stderr)
    print(f"OK build={build} from={values['DerivedFrom']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
