# -*- coding: utf-8 -*-
"""
azw3_reader.py —— 纯 Python 实现的 AZW3 / KF8 / MOBI 电子书解析器（无第三方依赖）

功能：
  * 解析 PalmDB + MOBI/KF8 头，拼接并解压正文（PalmDOC / 不压缩）
  * 利用 FDST、Skeleton、Fragment 索引把 KF8 碎片还原成一个个 XHTML 文件
  * 提取内嵌图片、字体、CSS 流
  * 把 kindle:embed / kindle:flow 之类的 Kindle 专有引用改写成普通文件路径
  * 读取书名、作者、语言等元数据

不支持：带 DRM 加密的书籍。
"""

import base64
import os
import re
import struct

__all__ = ["Azw3Book", "Azw3Error", "convert_azw3_to_html"]


class Azw3Error(Exception):
    """解析失败时抛出，message 直接给用户看。"""


# --------------------------------------------------------------------------
# 基础读取工具
# --------------------------------------------------------------------------

def _u16(buf, off):
    return struct.unpack_from(">H", buf, off)[0]


def _u32(buf, off):
    return struct.unpack_from(">I", buf, off)[0]


BASE32_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUV"


def from_base32(text):
    """Kindle 的 base32 解码：数字 0-9 表示 0..9，字母 A-V 表示 10..31，低位在右。"""
    if isinstance(text, bytes):
        text = text.decode("latin-1")
    value = 0
    scale = 1
    for ch in reversed(text):
        ch = ch.upper()
        if "0" <= ch <= "9":
            digit = ord(ch) - 48
        elif "A" <= ch <= "Z":
            digit = ord(ch) - 65 + 10
        else:
            break
        if digit:
            value += digit * scale
        scale *= 32
    return value


def palmdoc_decompress(data):
    """PalmDOC (LZ77 变体) 解压。"""
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        i += 1
        if c == 0x00 or 0x09 <= c <= 0x7F:
            out.append(c)
        elif 0x01 <= c <= 0x08:
            out += data[i:i + c]
            i += c
        elif 0x80 <= c <= 0xBF:
            if i >= n:
                break
            pair = ((c << 8) | data[i]) & 0x3FFF
            i += 1
            distance = pair >> 3
            length = (pair & 0x07) + 3
            if distance == 0 or distance > len(out):
                continue
            start = len(out) - distance
            for k in range(length):
                out.append(out[start + k])
        else:  # 0xC0..0xFF
            out.append(0x20)
            out.append(c ^ 0x80)
    return bytes(out)


def trailing_entry_size(rec):
    """记录尾部条目长度（头部 0xF2 的 flags 指示是否需要裁剪）。"""
    num = 0
    for v in bytearray(rec[-4:]):
        if v & 0x80:
            num = 0
        num = (num << 7) | (v & 0x7F)
    return num


# --------------------------------------------------------------------------
# 资源类型识别
# --------------------------------------------------------------------------

def sniff_resource(data):
    """识别记录里的资源类型，返回 (扩展名, 数据) 或 None。"""
    if not data:
        return None
    for skip in (0, 8, 12, 4):
        if len(data) <= skip + 8:
            continue
        head = data[skip:skip + 8]
        rest = data[skip:]
        if head[:3] == b"\xff\xd8\xff":
            return "jpg", rest
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return "png", rest
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return "gif", rest
        if head[:4] in (b"OTTO", b"true", b"ttcf"):
            return "otf", rest
        if head[:4] == b"\x00\x01\x00\x00":
            return "ttf", rest
        if head[:4] == b"wOFF":
            return "woff", rest
        if head[:4] == b"wOF2":
            return "woff2", rest
    # SVG（KF8 的 RESC 记录）通常是 xmlns 开头的 XML
    probe = data[:400].lstrip()
    if probe.startswith(b"<?xml") or probe.startswith(b"<svg") or b"<svg" in data[:400]:
        start = data.find(b"<")
        if start >= 0:
            return "svg", data[start:]
    return None


MIME_EXT = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
    "image/gif": "gif", "image/svg+xml": "svg",
    "text/css": "css", "application/x-font-ttf": "ttf",
    "application/x-font-otf": "otf", "application/font-woff": "woff",
    "font/ttf": "ttf", "font/otf": "otf", "font/woff": "woff",
}

MIME_BY_EXT = {
    "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "svg": "image/svg+xml", "ttf": "font/ttf", "otf": "font/otf",
    "woff": "font/woff", "woff2": "font/woff2",
}


# --------------------------------------------------------------------------
# INDX 索引解析
# --------------------------------------------------------------------------

def _read_varlen(data, pos):
    """Kindle 的可变长整数：每个字节低 7 位有效，最高位为 1 表示这是最后一个字节。"""
    value = 0
    start = pos
    while pos < len(data):
        v = data[pos]
        pos += 1
        value = (value << 7) | (v & 0x7F)
        if v & 0x80:
            break
    return value, pos, pos - start


def _parse_indx_header(data):
    if data[:4] != b"INDX":
        raise Azw3Error("索引记录格式异常（不是 INDX）")
    words = ("len", "nul1", "type", "gen", "start", "count", "code",
             "lng", "total", "ordt", "ligt", "nligt", "nctoc")
    vals = struct.unpack_from(">%dL" % len(words), data, 4)
    hdr = dict(zip(words, vals))
    hdr["cbc"] = _u32(data, 0x24) if len(data) > 0x28 else 0
    return hdr


def _read_tagx(data, start):
    """读取 TAGX 标签表，返回 (控制字节数, [(tag, valuesPerEntry, mask, endFlag)])。"""
    if data[start:start + 4] != b"TAGX":
        return 0, []
    first_entry = _u32(data, start + 4)
    cbc = _u32(data, start + 8)
    tags = []
    for pos in range(start + 12, start + first_entry, 4):
        tags.append((data[pos], data[pos + 1], data[pos + 2], data[pos + 3]))
    return cbc, tags


def _count_bits(v):
    return bin(v).count("1")


def _get_tag_map(data, start, end, cbc, tag_table):
    tags = []
    control_index = 0
    data_start = start + cbc
    for tag, values_per_entry, mask, end_flag in tag_table:
        if end_flag == 0x01:
            control_index += 1
            continue
        if start + control_index >= len(data):
            break
        value = data[start + control_index] & mask
        if value:
            if value == mask:
                if _count_bits(mask) > 1:
                    size, data_start, _ = _read_varlen(data, data_start)
                    tags.append((tag, None, size, values_per_entry))
                else:
                    tags.append((tag, 1, None, values_per_entry))
            else:
                while not (mask & 0x01):
                    mask >>= 1
                    value >>= 1
                tags.append((tag, value, None, values_per_entry))
    result = {}
    for tag, value_count, value_bytes, values_per_entry in tags:
        values = []
        if value_count is not None:
            for _ in range(value_count):
                for _ in range(values_per_entry):
                    val, data_start, _ = _read_varlen(data, data_start)
                    values.append(val)
        else:
            consumed_total = 0
            while consumed_total < value_bytes:
                val, data_start, used = _read_varlen(data, data_start)
                consumed_total += used
                values.append(val)
        result[tag] = values
    return result


def _read_ctoc(data):
    """读取 CTOC（字符串池），返回 {字节偏移: 文本}。"""
    table = {}
    pos = 0
    while pos < len(data):
        if data[pos] == 0:
            break
        off = pos
        length, pos, _ = _read_varlen(data, pos)
        name = data[pos:pos + length]
        pos += length
        table[off] = name
        if not data[pos:pos + 1] or length == 0:
            break
    return table


# --------------------------------------------------------------------------
# 主类
# --------------------------------------------------------------------------

class Azw3Book(object):
    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            self.data = f.read()
        if len(self.data) < 128:
            raise Azw3Error("文件太小，不是有效的 AZW3/MOBI 文件")
        if self.data[0x3C:0x40] not in (b"BOOK",) or self.data[0x40:0x44] != b"MOBI":
            raise Azw3Error("文件头不是 PalmDB + MOBI 格式，可能不是 AZW3/MOBI 电子书")

        self._load_records()
        self._parse_header(0)
        # 合并文件（MOBI6 + KF8）里，KF8 部分从 EXTH 121 指定的记录开始
        if self.version == 6 and self.exth.get(121):
            boundary = struct.unpack(">I", self.exth[121][:4])[0]
            if 0 < boundary < self.nrec:
                self.kf8_start = boundary
                self._parse_header(boundary)

        self.encrypted = self.crypto_type not in (0,)
        self.meta = self._read_metadata()
        self.parts = []      # [(序号, bytes xhtml)]
        self.flows = []      # [(mime, bytes)]
        self.resources = {}  # {embed索引: (ext, bytes)}
        self.warnings = []
        self._extract_text()
        self._extract_resources()

    # ---------------- 底层记录 ----------------
    def _load_records(self):
        n = _u16(self.data, 0x4C)
        if n <= 0 or n > 100000:
            raise Azw3Error("记录数量异常，文件可能已损坏")
        offs = []
        for i in range(n):
            off = _u32(self.data, 0x4E + 8 * i)
            if off >= len(self.data):
                raise Azw3Error("记录偏移越界，文件可能已损坏")
            offs.append(off)
        offs.append(len(self.data))
        self.nrec = n
        self.record_offsets = offs

    def rec(self, i):
        if i < 0 or i >= self.nrec:
            return b""
        return self.data[self.record_offsets[i]:self.record_offsets[i + 1]]

    def _parse_header(self, recno):
        r0 = self.rec(recno)
        if len(r0) < 0x100:
            raise Azw3Error("MOBI 头记录过短")
        self.header_record = recno
        self.compression = _u16(r0, 0x00)
        self.text_length = _u32(r0, 0x04)
        self.text_records = _u16(r0, 0x08)
        self.crypto_type = _u16(r0, 0x0C)
        if r0[0x10:0x14] != b"MOBI":
            raise Azw3Error("找不到 MOBI 头")
        self.hdr_len = _u32(r0, 0x14)
        self.mobi_type = _u32(r0, 0x18)
        self.codepage = _u32(r0, 0x1C)
        self.version = _u32(r0, 0x24)
        self.title_off = _u32(r0, 0x54)
        self.title_len = _u32(r0, 0x58)
        self.first_nontext = _u32(r0, 0x50)
        self.first_resc = _u32(r0, 0x6C)
        self.drm_off = _u32(r0, 0xA8)
        self.drm_count = _u32(r0, 0xAC)
        self.fdst_off = _u32(r0, 0xC0)
        self.fdst_count = _u32(r0, 0xC4)
        self.ncx_idx = _u32(r0, 0xF4)
        self.frag_idx = _u32(r0, 0xF8)
        self.skel_idx = _u32(r0, 0xFC)
        self.guide_idx = _u32(r0, 0x104) if self.hdr_len >= 0x108 else 0xFFFFFFFF
        self.start = recno
        self._parse_exth(r0)

    def _parse_exth(self, r0):
        self.exth = {}
        pos = 0x10 + self.hdr_len
        if r0[pos:pos + 4] != b"EXTH":
            return
        count = _u32(r0, pos + 8)
        p = pos + 12
        for _ in range(count):
            if p + 8 > len(r0):
                break
            rtype = _u32(r0, p)
            rlen = _u32(r0, p + 4)
            if rlen < 8 or p + rlen > len(r0):
                break
            self.exth.setdefault(rtype, r0[p + 8:p + rlen])
            p += rlen

    def rec_index(self, idx):
        """索引值 → 真实记录号（0xFFFFFFFF 表示不存在）。"""
        if idx == 0xFFFFFFFF or idx >= 0xFFFFFFF0:
            return -1
        return self.start + idx

    # ---------------- 元数据 ----------------
    def _read_metadata(self):
        meta = {"title": "", "author": "", "language": "", "publisher": "", "cover": None}
        r0 = self.rec(self.header_record)
        if self.title_len and self.title_off + self.title_len <= len(r0):
            raw = r0[self.title_off:self.title_off + self.title_len]
            meta["title"] = raw.decode(self.codec, "replace")
        if 503 in self.exth:
            meta["title"] = self.exth[503].decode("utf-8", "replace") or meta["title"]
        if 100 in self.exth:
            meta["author"] = self.exth[100].decode("utf-8", "replace")
        if 524 in self.exth:
            meta["language"] = self.exth[524].decode("utf-8", "replace")
        if 101 in self.exth:
            meta["publisher"] = self.exth[101].decode("utf-8", "replace")
        if not meta["title"]:
            meta["title"] = os.path.splitext(os.path.basename(self.path))[0]
        return meta

    @property
    def codec(self):
        if self.codepage == 65001:
            return "utf-8"
        if self.codepage == 1252:
            return "cp1252"
        return "utf-8" if self.codepage >= 65000 else "cp1252"

    # ---------------- 正文 ----------------
    def _extract_text(self):
        if self.encrypted:
            raise Azw3Error("这本书带 DRM 加密，无法直接转换（请使用已去除 DRM 的文件）")
        if self.compression == 17480:
            raise Azw3Error("这本书使用了 HUFF/CDIC 压缩，暂不支持")
        if self.compression not in (1, 2):
            raise Azw3Error("未知的压缩方式：%d" % self.compression)

        chunks = []
        for i in range(self.text_records):
            raw = self.rec(self.header_record + 1 + i)
            if not raw:
                break
            chunks.append(raw)
        self.text_records_raw = chunks

        # 头部 0xF2 的 flags 决定尾部条目裁剪方式（与 Kindle 规范一致）
        flags = _u16(self.rec(self.header_record), 0xF2) if self.hdr_len >= 0xE4 else 0
        multibyte = flags & 1
        trailers = 0
        f = flags >> 1
        while f:
            if f & 1:
                trailers += 1
            f >>= 1
        self.trailing_flags = flags

        def trim(raw):
            data = raw
            for _ in range(trailers):
                num = trailing_entry_size(data)
                if 0 < num <= len(data):
                    data = data[:-num]
            if multibyte and data:
                data = data[:-(data[-1] & 3) - 1]
            return data

        out = bytearray()
        for raw in chunks:
            rec = trim(raw)
            if self.compression == 2:
                out += palmdoc_decompress(rec)
            else:
                out += rec
        rawml = bytes(out)

        if self.text_length and len(rawml) > self.text_length:
            self.warnings.append("正文长度比头部声明多 %d 字节，已截断" % (len(rawml) - self.text_length))
            rawml = rawml[:self.text_length]
        elif self.text_length and len(rawml) < self.text_length:
            self.warnings.append("正文长度比头部声明少 %d 字节" % (self.text_length - len(rawml)))
        self.rawml = rawml

        if self.version >= 8:
            self._split_kf8()
        else:
            self._split_mobi6()

    def _flows_bounds(self):
        bounds = None
        idx = self.rec_index(self.fdst_off)
        if idx > 0:
            hdr = self.rec(idx)
            if hdr[:4] == b"FDST":
                count = _u32(hdr, 0x08)
                if 0 < count < 100000 and 12 + count * 8 <= len(hdr):
                    starts = [_u32(hdr, 12 + 8 * j) for j in range(count)]
                    bounds = starts + [len(self.rawml)]
        if not bounds:
            bounds = [0, len(self.rawml)]
        return bounds

    def _split_kf8(self):
        bounds = self._flows_bounds()
        raw = self.rawml
        flows = []
        for j in range(len(bounds) - 1):
            flows.append(raw[bounds[j]:bounds[j + 1]])
        text = flows[0] if flows else b""
        self.flows = flows[1:] if len(flows) > 1 else []

        skel_tbl, frag_tbl = self._read_indices()
        if not skel_tbl:
            # 没有索引（少数不规范文件）：整体当作一个文件
            self.parts = [(0, text)]
            self.warnings.append("未找到 KF8 骨架索引，已按单文件处理")
            return

        parts = []
        frag_ptr = 0
        for filenum, skelname, fragcnt, skelpos, skellen in skel_tbl:
            skeleton = text[skelpos:skelpos + skellen]
            baseptr = skelpos + skellen
            for _ in range(fragcnt):
                if frag_ptr >= len(frag_tbl):
                    break
                insertpos, _aid, _filenum, _seq, startpos, length = frag_tbl[frag_ptr]
                frag_ptr += 1
                piece = text[baseptr:baseptr + length]
                baseptr += length
                pos = insertpos - skelpos
                if pos < 0 or pos > len(skeleton):
                    pos = max(0, min(len(skeleton), len(skeleton)))
                skeleton = skeleton[:pos] + piece + skeleton[pos:]
            parts.append((filenum, skeleton))
        if frag_ptr < len(frag_tbl):
            self.warnings.append("碎片索引比骨架索引多 %d 条，多余的碎片已忽略" % (len(frag_tbl) - frag_ptr))
        self.parts = parts

    def _split_mobi6(self):
        self.parts = [(0, self.rawml)]
        self.flows = []

    def _parse_index(self, idx):
        """解析一个 INDX 索引，返回 [(text, tagMap)]。"""
        recno = self.rec_index(idx)
        if recno < 0:
            return []
        main = self.rec(recno)
        if main[:4] != b"INDX":
            return []
        hdr = _parse_indx_header(main)
        cbc, tag_table = _read_tagx(main, hdr["len"])
        entries = []
        n_sections = hdr["count"]
        # 字符串池（CTOC）跟在各个 INDX 记录之后
        ctoc = {}
        ctoc_off = recno + n_sections + 1
        for j in range(hdr.get("nctoc", 0)):
            ctoc.update(_read_ctoc(self.rec(ctoc_off + j)))
        for s in range(1, n_sections + 1):
            sec = self.rec(recno + s)
            if len(sec) < 0x20:
                continue
            shdr = _parse_indx_header(sec)
            idxt = shdr["start"]
            count = shdr["count"]
            positions = []
            for j in range(count):
                off = idxt + 4 + 2 * j
                if off + 2 > len(sec):
                    break
                positions.append(_u16(sec, off))
            positions.append(idxt)
            for j in range(len(positions) - 1):
                sp, ep = positions[j], positions[j + 1]
                if sp >= len(sec):
                    continue
                tlen = sec[sp]
                text = sec[sp + 1:sp + 1 + tlen]
                tagmap = _get_tag_map(sec, sp + 1 + tlen, ep, cbc, tag_table)
                entries.append((text, tagmap))
        self._last_ctoc = ctoc
        return entries

    def _read_indices(self):
        skel = []
        frag = []
        if self.skel_idx != 0xFFFFFFFF:
            entries = self._parse_index(self.skel_idx)
            for filenum, (text, tm) in enumerate(entries):
                try:
                    fragcnt = tm.get(1, [0])[0]
                    pos, length = tm[6][0], tm[6][1]
                except (KeyError, IndexError):
                    continue
                skel.append((filenum, text, fragcnt, pos, length))
        if self.frag_idx != 0xFFFFFFFF:
            entries = self._parse_index(self.frag_idx)
            ctoc = getattr(self, "_last_ctoc", {}) or {}
            for text, tm in entries:
                try:
                    insertpos = int(text)
                except ValueError:
                    continue
                aid = b""
                try:
                    aid = ctoc.get(tm[2][0], b"")
                except (KeyError, IndexError):
                    pass
                try:
                    filenum = tm[3][0]
                    seqnum = tm[4][0]
                    startpos, length = tm[6][0], tm[6][1]
                except (KeyError, IndexError):
                    continue
                frag.append((insertpos, aid, filenum, seqnum, startpos, length))
        return skel, frag

    # ---------------- 资源 ----------------
    def _extract_resources(self):
        resources = {}
        start = self.first_resc if self.first_resc not in (0, 0xFFFFFFFF) else self.first_nontext
        if start in (0, 0xFFFFFFFF):
            start = self.header_record + 1 + self.text_records
        skip_records = set()
        for idx in (self.rec_index(self.fdst_off), self.rec_index(self.ncx_idx),
                    self.rec_index(self.skel_idx), self.rec_index(self.frag_idx),
                    self.rec_index(self.guide_idx)):
            if idx > 0:
                skip_records.add(idx)
        base = start
        for i in range(start, self.nrec):
            if i in skip_records:
                continue
            raw = self.rec(i)
            if not raw or raw[:4] in (b"INDX", b"FDST", b"FLIS", b"FCIS", b"TAGX", b"DATP"):
                continue
            found = sniff_resource(raw)
            if not found:
                continue
            ext, payload = found
            resources[i - base + 1] = (ext, payload)
        self.resources = resources

    # ---------------- 输出 ----------------
    def cover_bytes(self):
        off = self.exth.get(201)
        if not off:
            return None
        try:
            n = struct.unpack(">I", off[:4])[0]
        except struct.error:
            return None
        key = n + 1  # EXTH 201 是相对首张图片的序号（从 0 开始）
        if key in self.resources:
            ext, payload = self.resources[key]
            if ext in ("jpg", "png", "gif"):
                return ext, payload
        return None

    def chapter_titles(self, limit=120):
        """从每个 part 的一级标题里猜章节名，用于生成目录页。"""
        out = []
        for num, part in self.parts:
            text = part.decode(self.codec, "replace")
            title = ""
            for tag in ("h1", "h2", "title", "h3"):
                m = re.search(r"<%s[^>]*>(.*?)</%s>" % (tag, tag), text, re.S | re.I)
                if m:
                    title = re.sub(r"<[^>]+>", "", m.group(1))
                    title = re.sub(r"\s+", " ", title).strip()
                    if title:
                        break
            out.append((num, title[:120]))
        return out


# --------------------------------------------------------------------------
# 组装成可直接渲染的 HTML
# --------------------------------------------------------------------------

_EMBED_RE = re.compile(rb"kindle:embed:([0-9A-Va-v]+)(\?[^\"'\)\s>]*)?")
_FLOW_RE = re.compile(rb"kindle:flow:([0-9A-Va-v]+)(\?[^\"'\)\s>]*)?")
_POS_RE = re.compile(rb"kindle:pos:fid:[0-9A-Va-v]+:off:[0-9A-Va-v]+")
_BAD_ATTR_RE = re.compile(rb"\s(?:aid|AID)\s*=\s*(\"[^\"]*\"|'[^']*')")
_IMAGE_TAG_RE = re.compile(rb"<img\b[^>]*>", re.I | re.S)
_RECINDEX_RE = re.compile(rb"recindex\s*=\s*[\"']([0-9A-Va-v]+)[\"']", re.I)
_SRC_MISSING_RE = re.compile(rb"<(img|image)\b(?![^>]*\b(?:src|xlink:href|href)\s*=)", re.I)


PAGE_SIZES = {
    "A4": "A4",
    "A5": "A5",
    "B5": "B5",
    "16开": "185mm 260mm",
    "Letter": "letter",
}


def convert_azw3_to_html(path, outdir, toc=False, cover=True, chapter_breaks=True,
                         page_size="A4", page_margin=(18, 16, 18, 16),
                         font_size=11, line_height=1.75):
    """解析 AZW3 并输出一个合并后的 HTML（连同 images/ styles/ 目录）。

    返回 dict：{'html': 主 HTML 路径, 'title': 书名, 'author': 作者, 'chapters': 章节数}
    """
    book = Azw3Book(path)
    os.makedirs(outdir, exist_ok=True)
    assets_dir = os.path.join(outdir, "assets")
    css_dir = os.path.join(outdir, "styles")
    os.makedirs(assets_dir, exist_ok=True)
    os.makedirs(css_dir, exist_ok=True)

    # 1) 写出资源（图片 / 字体），建立 embed 索引 → 文件名 映射
    resource_names = {}
    for idx, (ext, payload) in sorted(book.resources.items()):
        name = "img%04d.%s" % (idx, ext)
        with open(os.path.join(assets_dir, name), "wb") as f:
            f.write(payload)
        resource_names[idx] = name

    def _lookup(idx):
        return (resource_names.get(idx) or resource_names.get(idx + 1)
                or resource_names.get(idx - 1))

    def embed_html(m):
        """HTML 里的 kindle:embed → assets/xxx"""
        name = _lookup(from_base32(m.group(1)))
        return ("assets/" + name).encode("ascii") if name else b""

    def embed_asset(m):
        """CSS/SVG 里的 kindle:embed → ../assets/xxx"""
        name = _lookup(from_base32(m.group(1)))
        return ("../assets/" + name).encode("ascii") if name else b""

    def embed_datauri(m):
        """SVG 里的 kindle:embed → 内嵌 base64（SVG 作为图片加载时不能引用外部文件）"""
        idx = from_base32(m.group(1))
        key = idx if idx in book.resources else (idx + 1 if idx + 1 in book.resources else idx - 1)
        if key not in book.resources:
            return b""
        ext, payload = book.resources[key]
        mime = MIME_BY_EXT.get(ext, "application/octet-stream")
        return b"data:%s;base64,%s" % (mime.encode("ascii"), base64.b64encode(payload))

    # 2) 写出 CSS / SVG 流
    css_files = []
    flow_names = {}
    for j, flow in enumerate(book.flows):
        if not flow:
            continue
        ext = "svg" if b"<svg" in flow[:400].lower() else "css"
        text = _EMBED_RE.sub(embed_datauri if ext == "svg" else embed_asset, flow)
        name = "flow%04d.%s" % (j + 1, ext)
        with open(os.path.join(css_dir, name), "wb") as f:
            f.write(text)
        css_files.append(("styles/" + name, ext))
        flow_names[j + 1] = "styles/" + name
        flow_names[j] = "styles/" + name

    def flow_sub(m):
        target = flow_names.get(from_base32(m.group(1)))
        return target.encode("ascii") if target else b""

    # 3) 逐个 part 处理
    part_order = {num: order for order, (num, _p) in enumerate(book.parts)}

    def _link_fix(m):
        filenum = int(m.group(1))
        anchor = m.group(3)
        if anchor:
            return b'href="#%s"' % anchor
        return b'href="#chap%d"' % part_order.get(filenum, 0)

    chapters = []
    for order, (num, part) in enumerate(book.parts):
        html = _EMBED_RE.sub(embed_html, part)
        html = _FLOW_RE.sub(flow_sub, html)
        html = _POS_RE.sub(b"#", html)
        html = _BAD_ATTR_RE.sub(b"", html)

        # mobi6: <img recindex="00001"> → src
        def recidx_sub(m):
            target = _lookup(from_base32(m.group(1)))
            return b'src="assets/%s"' % (target.encode("ascii") if target else b"")

        html = _RECINDEX_RE.sub(recidx_sub, html)
        # 内部链接：partNNNN.xhtml#xxx → #xxx（合并成单文件后仍然可以跳转）
        html = re.sub(rb'href\s*=\s*["\'][^"\']*?part(\d{4})\.x?html(#([^"\']*))?["\']',
                      _link_fix, html, flags=re.I)

        # 提取 body 内容
        m = re.search(rb"<body[^>]*>(.*?)</body>", html, re.S | re.I)
        body = m.group(1) if m else html
        if not m:
            body = re.sub(rb"<[?/]?(?:html|head|body)[^>]*>", b"", body, flags=re.I)
        chapters.append((order, num, body))

    # 4) 拼装主文档
    title = book.meta.get("title") or "电子书"
    author = book.meta.get("author") or ""
    size_css = PAGE_SIZES.get(page_size, "A4")
    mt, mr, mb, ml = page_margin
    base_css = """
    @page { size: %(size)s; margin: %(mt)dmm %(mr)dmm %(mb)dmm %(ml)dmm; }
    html { -webkit-print-color-adjust: exact; }
    body { margin: 0; padding: 0; font-family: "Microsoft YaHei", "Source Han Sans SC",
           "PingFang SC", "SimSun", serif; line-height: %(lh)s; font-size: %(fs)dpt; }
    img, svg, image { max-width: 100%%; height: auto; }
    table { max-width: 100%%; border-collapse: collapse; }
    pre, code { white-space: pre-wrap; word-wrap: break-word; }
    a { color: inherit; text-decoration: none; }
    h1, h2, h3, h4 { line-height: 1.35; page-break-after: avoid; }
    .chapter-body img { display: block; margin: 0 auto; }
    .chapter { page-break-before: always; }
    .chapter.no-break { page-break-before: auto; }
    .generated-toc { page-break-after: always; }
    .generated-toc h1 { font-size: 20pt; margin: 0 0 18pt 0; text-align: center; }
    .generated-toc ol { padding-left: 1.4em; }
    .generated-toc li { margin: 3pt 0; font-size: 12pt; }
    .cover-page { page-break-after: always; text-align: center; margin: 0; padding: 0; }
    .cover-page img { max-width: 100%%; max-height: 92vh; }
    """ % {"size": size_css, "mt": mt, "mr": mr, "mb": mb, "ml": ml,
           "lh": line_height, "fs": font_size}

    out = []
    out.append('<!DOCTYPE html>\n<html lang="zh">\n<head>\n<meta charset="utf-8">')
    out.append("<title>%s</title>" % _escape(title))
    out.append("<style>%s</style>" % base_css)
    for path, ext in css_files:
        if ext == "css":
            out.append('<link rel="stylesheet" href="%s">' % _escape(path))
    out.append("</head>\n<body>")

    if cover:
        # 书里第一页本身就有封面图时不再重复插入
        first_text = chapters[0][2][:1200].lower() if chapters else b""
        already_has_cover = b"cover" in first_text and b"<img" in first_text
        cov = book.cover_bytes()
        if cov and not already_has_cover:
            ext, payload = cov
            cname = "cover.%s" % ext
            with open(os.path.join(assets_dir, cname), "wb") as f:
                f.write(payload)
            out.append('<div class="cover-page"><img src="assets/%s" alt="封面"></div>' % cname)

    if toc:
        items = []
        has_own_toc = False
        for order, num, body in chapters:
            text = body.decode(book.codec, "replace")
            m = re.search(r"<h([1-3])[^>]*>(.*?)</h\1>", text, re.S | re.I)
            label = ""
            if m:
                label = re.sub(r"<[^>]+>", "", m.group(2))
                label = re.sub(r"\s+", " ", label).strip()
            if label:
                items.append((order, label[:80]))
            if re.fullmatch(r"目\s*录|contents?|table of contents|brief contents",
                            label.strip(), re.I) or re.search(r"sgc-toc-title|class=\"toc\"", text):
                has_own_toc = True
        if len(items) >= 3 and not has_own_toc:
            out.append('<div class="generated-toc"><h1>目  录</h1><ol>')
            for order, label in items:
                out.append('<li><a href="#chap%d">%s</a></li>' % (order, _escape(label)))
            out.append("</ol></div>")

    for order, num, body in chapters:
        text = body.decode(book.codec, "replace")
        cls = "chapter" if (chapter_breaks or order == 0) else "chapter no-break"
        if order == 0:
            cls = "chapter no-break"
        out.append('<div class="%s" id="chap%d"><div class="chapter-body">' % (cls, order))
        out.append(text)
        out.append("</div></div>")

    out.append("</body>\n</html>")
    html_path = os.path.join(outdir, "book.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return {
        "html": html_path,
        "title": title,
        "author": author,
        "chapters": len(chapters),
        "warnings": book.warnings,
        "book": book,
    }


def _escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))
