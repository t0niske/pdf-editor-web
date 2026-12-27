"""Шрифты: чтение встроенных в PDF и подбор системных, когда во встроенном нет нужной буквы."""
from __future__ import annotations

import io
import logging
import re
import threading
from pathlib import Path

import pymupdf
from fontTools import subset
from fontTools.ttLib import TTCollection, TTFont

mu = pymupdf.mupdf
logging.getLogger("fontTools").setLevel(logging.ERROR)

SPACES = "\u00a0\u2007\u202f\u2002\u2003\u2009\u200a\t"
# Знаки, которые можно подменить близнецом, если самого знака в шрифте нет.
TWINS = {" ": "\u00a0", "\u00a0": " ", "-": "\u00ad\u2010\u2011", "\u00ad": "-\u2010", "\u2010": "-", "\u2011": "-"}
BASIC = "".join(map(chr, range(0x20, 0x7F))) + "".join(map(chr, range(0x410, 0x450))) + "Ёё«»„“”‘’–—…№•·°±×§©®™€₽\u00a0"


def clean_name(name: str) -> str:
    """'ABCDEF+Times New Roman,Bold' -> 'timesnewromanbold'."""
    name = re.sub(r"^[A-Z]{6}\+", "", name or "").replace("#20", " ")
    return re.sub(r"[^0-9a-zа-яё]", "", name.lower())


# ---------------------------------------------------------------- шрифты внутри PDF

def _parse_tounicode(data: bytes) -> dict[str, str]:
    """ToUnicode CMap -> {код в hex: текст}."""
    out: dict[str, str] = {}

    def uni(h: str) -> str:
        try:
            return bytes.fromhex(h).decode("utf-16-be", "replace")
        except ValueError:
            return ""

    text = data.decode("latin-1")
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for code, dst in re.findall(r"<\s*([0-9A-Fa-f]+)\s*>\s*<\s*([0-9A-Fa-f\s]*)>", block):
            out[code.upper()] = uni(re.sub(r"\s", "", dst))
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for lo, hi, dst, arr in re.findall(
            r"<\s*([0-9A-Fa-f]+)\s*>\s*<\s*([0-9A-Fa-f]+)\s*>\s*(?:<\s*([0-9A-Fa-f]+)\s*>|\[(.*?)\])", block, re.S
        ):
            a, b, n = int(lo, 16), int(hi, 16), len(lo)
            if b - a > 0xFFFF:
                continue
            if dst:
                base = uni(dst)
                for i in range(b - a + 1):
                    if base:
                        out[f"{a + i:0{n}X}"] = base[:-1] + chr(min(ord(base[-1]) + i, 0x10FFFF))
            else:
                for i, h in enumerate(re.findall(r"<\s*([0-9A-Fa-f]+)\s*>", arr)):
                    out[f"{a + i:0{n}X}"] = uni(h)
    return out


class PdfFace:
    """Шрифт, который уже лежит в PDF: какие буквы в нём есть, их коды и ширины.

    Коды, ширины и наличие рисунка буквы узнаём у самого MuPDF: рисуем все коды
    на черновой странице. Так одинаково работают TrueType, CFF, Type1 и Type3.
    """

    def __init__(self, doc: pymupdf.Document, xref: int, name: str):
        self.xref, self.name = xref, name
        self.glyphs: dict[str, tuple[str, float, int]] = {}  # буква -> (hex-код, ширина в em, номер глифа)
        try:
            self._load(doc)
        except Exception:  # битый шрифт: просто считаем, что букв в нём нет
            self.glyphs = {}

    def _load(self, doc):
        subtype = doc.xref_get_key(self.xref, "Subtype")[1]
        composite = subtype == "/Type0"
        kind, ref = doc.xref_get_key(self.xref, "ToUnicode")
        tounicode = _parse_tounicode(doc.xref_stream(int(ref.split()[0])) or b"") if kind == "xref" else {}
        if composite:
            codes = [c for c in tounicode if len(c) == 4]
            if not codes:
                if "Identity" not in doc.xref_get_key(self.xref, "Encoding")[1]:
                    return
                codes = [f"{i:04X}" for i in range(1, 6000)]
        else:
            codes = [f"{i:02X}" for i in range(256)]

        tmp = pymupdf.open()
        tmp.new_page(width=2000, height=2000)
        grafted = mu.pdf_graft_object(
            pymupdf._as_pdf_document(tmp), mu.pdf_new_indirect(pymupdf._as_pdf_document(doc), self.xref, 0)
        )
        fref = f"{mu.pdf_to_num(grafted)} 0 R"

        # 1. Буква и ширина: каждый код рисуем дважды, расстояние между копиями и есть ширина.
        found: list[tuple[str, str, float, int]] = []
        for group in _chunks(codes, 7000):
            page = _probe_page(tmp, fref, [f"1 0 0 1 {i % 50 * 40} {i // 50 * 14 + 4} Tm <{c}{c}> Tj" for i, c in enumerate(group)], 10)
            cells: dict[int, list] = {}
            for span in page.get_texttrace():
                for ucs, gid, (x, y), _ in span["chars"]:
                    row = round((2000 - y - 4) / 14)
                    cells.setdefault(row * 50 + int((x + 0.01) // 40), []).append((x, ucs, gid))
            for i, code in enumerate(group):
                cell = sorted(cells.get(i, []))
                if len(cell) < 2:
                    continue
                known = tounicode.get(code)
                if known is not None and len(known) != 1:
                    continue  # лигатура: одной буквой её не набрать
                ch = known or (chr(cell[0][1]) if 0 < cell[0][1] < 0x110000 else "")
                gid = cell[0][2]
                if not ch or ch == "\ufffd" or (gid <= 0 and subtype != "/Type3"):
                    continue
                found.append((ch, code, (cell[1][0] - cell[0][0]) / 10, gid))

        # 2. Есть ли у кода рисунок: в урезанных шрифтах неиспользованные буквы пустые.
        blank_ref = None
        shapes: list[bytes | None] = []
        for group in _chunks([f[1] for f in found], 9900):
            extra = ["0000"] if composite else []
            page = _probe_page(tmp, fref, [f"1 0 0 1 {i % 100 * 20 + 4} {i // 100 * 20 + 6} Tm <{c}> Tj" for i, c in enumerate(group + extra)], 11)
            pix = page.get_pixmap(colorspace=pymupdf.csGRAY)
            data, stride = pix.samples, pix.stride
            for i in range(len(group) + len(extra)):
                x, y = i % 100 * 20, 2000 - (i // 100 + 1) * 20
                cell = b"".join(data[(y + r) * stride + x:(y + r) * stride + x + 20] for r in range(20))
                shape = cell if min(cell) < 225 else None
                if i == len(group):
                    blank_ref = shape
                else:
                    shapes.append(shape)
        same: dict[bytes, int] = {}
        for s in shapes:
            if s:
                same[s] = same.get(s, 0) + 1
        for (ch, code, width, gid), shape in zip(found, shapes):
            drawn = shape is not None and shape != blank_ref and same[shape] <= 3
            if (drawn or ch.isspace() or ch == "\u00ad") and ch not in self.glyphs:
                self.glyphs[ch] = (code, width, gid)
        tmp.close()

    def get(self, ch: str):
        if ch in self.glyphs:
            return self.glyphs[ch]
        for twin in TWINS.get(ch, ""):
            if twin in self.glyphs:
                return self.glyphs[twin]
        return None

    def webfont(self, doc) -> bytes | None:
        """Собирает из встроенного шрифта такой, который понимает браузер (для поля ввода)."""
        _, ext, _, data = doc.extract_font(self.xref)
        cmap = {ord(c): g for c, (_, _, g) in self.glyphs.items()}
        if not data or not cmap:
            return None
        if ext in ("ttf", "otf"):
            font = TTFont(io.BytesIO(data), recalcBBoxes=False, recalcTimestamp=False)
            order = font.getGlyphOrder()
        elif ext in ("cff", "cid"):
            from fontTools.cffLib import CFFFontSet
            from fontTools.fontBuilder import FontBuilder
            from fontTools.ttLib import newTable

            cff = CFFFontSet()
            cff.decompile(io.BytesIO(data), None)
            top = cff[0]
            order = list(top.charset)
            upem = round(1 / (getattr(top, "FontMatrix", None) or [0.001])[0])
            fb = FontBuilder(upem, isTTF=False)
            fb.setupGlyphOrder(order)
            table = newTable("CFF ")
            table.cff = cff
            fb.font["CFF "] = table
            adv = {g: 500 for g in order}
            for _, w, g in self.glyphs.values():
                if g < len(order):
                    adv[order[g]] = round(w * upem)
            fb.setupHorizontalMetrics({g: (a, 0) for g, a in adv.items()})
            fb.setupHorizontalHeader(ascent=round(0.8 * upem), descent=-round(0.2 * upem))
            fb.setupNameTable({"familyName": "pe", "styleName": "Regular"})
            fb.setupCharacterMap({})
            fb.setupOS2()
            fb.setupPost()
            font = fb.font
        else:
            return None
        from fontTools.ttLib import newTable
        from fontTools.ttLib.tables._c_m_a_p import cmap_format_12

        sub = cmap_format_12(12)
        sub.platformID, sub.platEncID, sub.language, sub.format, sub.reserved, sub.length, sub.nGroups = 3, 10, 0, 12, 0, 0, 0
        sub.cmap = {u: order[g] for u, g in cmap.items() if g < len(order)}
        if 0xA0 in sub.cmap and 0x20 not in sub.cmap:
            sub.cmap[0x20] = sub.cmap[0xA0]
        font["cmap"] = newTable("cmap")
        font["cmap"].tableVersion, font["cmap"].tables = 0, [sub]
        for tag in ("GSUB", "GPOS", "GDEF", "kern", "DSIG", "hdmx", "VDMX", "LTSH"):
            if tag in font:
                del font[tag]
        out = io.BytesIO()
        font.save(out)
        return out.getvalue()


def _chunks(seq, n):
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def _probe_page(tmp, fref, ops, size):
    page = tmp.new_page(width=2000, height=2000)
    xref = tmp.get_new_xref()
    tmp.update_object(xref, "<<>>")
    tmp.update_stream(xref, (f"BT /F {size} Tf " + "\n".join(ops) + " ET").encode(), compress=False)
    tmp.xref_set_key(page.xref, "Resources", f"<</Font<</F {fref}>>>>")
    tmp.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
    return tmp[page.number]


# ---------------------------------------------------------------- системные шрифты

ALIASES = {
    "helvetica": "arial", "helveticaneue": "arial", "liberationsans": "arial", "nimbussans": "arial", "nimbussansl": "arial",
    "arialcyr": "arial", "arialunicode": "arial", "dejavusans": "verdana", "times": "timesnewroman", "timesroman": "timesnewroman",
    "timesnewromanps": "timesnewroman", "timesnewromancyr": "timesnewroman", "liberationserif": "timesnewroman",
    "nimbusroman": "timesnewroman", "nimbusromno9l": "timesnewroman", "tinos": "timesnewroman", "arimo": "arial",
    "courier": "couriernew", "couriernewps": "couriernew", "liberationmono": "couriernew", "nimbusmono": "couriernew",
    "carlito": "calibri", "caladea": "cambria", "sfprotext": "segoeui", "sfprodisplay": "segoeui",
}
STYLE_WORDS = r"(semibold|demibold|extrabold|ultrabold|bold|black|heavy|oblique|italic|ital|light|medium|regular|normal|book|thin|roman|mt|ps)"
LAST_RESORT = ["segoeui", "segoeuisymbol", "arial", "timesnewroman", "cambriamath", "microsoftyahei", "msgothic", "malgungothic", "nirmalaui"]


class SysFace:
    def __init__(self, path, index, family, sub, full, ps, bold, italic):
        self.path, self.index, self.family, self.sub = path, index, family, sub
        self.full, self.ps, self.bold, self.italic = full, ps, bold, italic
        self._chars: set[int] | None = None

    @property
    def key(self):
        return self.path, self.index

    def open(self):
        return TTFont(self.path, fontNumber=self.index, lazy=True)

    def chars(self) -> set[int]:
        if self._chars is None:
            try:
                self._chars = set(self.open().getBestCmap() or {})
            except Exception:
                self._chars = set()
        return self._chars

    def has(self, ch):
        return ord(ch) in self.chars()

    def subset(self, chars: str) -> bytes:
        opts = subset.Options()
        opts.layout_features, opts.hinting, opts.notdef_outline, opts.name_IDs = [], False, True, [1, 2, 4, 6]
        opts.drop_tables += ["GSUB", "GPOS", "GDEF", "kern", "DSIG", "meta", "COLR", "CPAL", "SVG ", "CBDT", "CBLC"]
        font = self.open()
        sub = subset.Subsetter(opts)
        sub.populate(text=chars)
        sub.subset(font)
        out = io.BytesIO()
        font.save(out)
        return out.getvalue()


class FontBook:
    """Шрифты приложения и добавленные пользователем в виртуальную файловую систему."""
    def __init__(self):
        self._faces = None
        self._by_name = {}
        self._lock = threading.Lock()

    def reload(self):
        self._faces = None
        self._by_name.clear()
        self.load()

    def load(self):
        with self._lock:
            if self._faces is not None:
                return
            files = sorted(Path("/fonts").glob("*.ttf"), key=lambda p: not p.name.startswith("custom-"))
            rows = [r for p in files for r in _read_faces(p)]
            faces = [SysFace(*r) for r in rows]
            for f in faces:
                for name in (f.ps, f.full, f.family + f.sub, f.family if f.sub.lower() in ("regular", "normal", "roman") else ""):
                    if clean_name(name):
                        self._by_name.setdefault(clean_name(name), f)
            self._faces = faces

    def exact(self, name) -> SysFace | None:
        self.load()
        return self._by_name.get(clean_name(name))

    def _family(self, family, bold, italic) -> SysFace | None:
        found = [f for f in self._faces if clean_name(f.family) == family]
        return min(found, key=lambda f: (f.bold != bold) * 2 + (f.italic != italic), default=None)

    def similar(self, name, bold=False, italic=False, serif=False, mono=False) -> SysFace | None:
        """Самый похожий системный шрифт: тот же, та же гарнитура или общий по типу."""
        self.load()
        full = clean_name(name)
        bold = bold or bool(re.search("bold|black|heavy", full))
        italic = italic or bool(re.search("ital|obli", full))
        exact = self.exact(name)
        if exact and (not bold or exact.bold) and (not italic or exact.italic):
            return exact
        base = full
        while re.search(STYLE_WORDS + "$", base):
            base = re.sub(STYLE_WORDS + "$", "", base)
        serif = "sans" not in full and (serif or bool(re.search("times|serif|roman|garamond|georgia|minion|book", full)))
        generic = "couriernew" if mono else "timesnewroman" if serif else "arial"
        # У Medium часто нет флага Bold. Для замены берём ближайшее утолщённое
        # начертание, иначе буквы становятся неотличимы от соседнего Regular.
        medium = "medium" in full and not bold
        if medium and not serif and not mono:
            semi = self._family("segoeuisemibold", True, italic)
            if semi:
                return semi
        bold = bold or medium
        family = clean_name(exact.family) if exact else ALIASES.get(base, base)
        same = self._family(family, bold, italic)
        if same and (not bold or same.bold):
            return same
        fallback = {"arial": "liberationsans", "timesnewroman": "liberationserif", "couriernew": "liberationmono"}
        return (self._family(generic, bold, italic) or self._family(fallback[generic], bold, italic)
                or same or next(iter(self._faces), None))

    def covering(self, ch, bold=False, italic=False) -> SysFace | None:
        self.load()
        for family in LAST_RESORT:
            face = self._family(family, bold, italic)
            if face and face.has(ch):
                return face
        for face in sorted(self._faces, key=lambda f: (f.bold != bold, f.italic != italic)):
            if face.has(ch):
                return face
        # Встроенный CJK-шрифт MuPDF разворачиваем только при необходимости.
        if 0x3000 <= ord(ch) <= 0xFFFF:
            path = Path("/fonts/cjk.ttf")
            if not path.exists():
                path.write_bytes(pymupdf.Font("cjk").buffer)
                self._faces.extend(SysFace(*r) for r in _read_faces(path))
                return next((f for f in self._faces if f.has(ch)), None)
        return None


def _read_faces(path: Path):
    rows = []
    try:
        count = len(TTCollection(str(path), lazy=True).fonts) if path.suffix.lower() == ".ttc" else 1
        for i in range(count):
            font = TTFont(str(path), fontNumber=i, lazy=True)
            if "fvar" in font or "name" not in font or "cmap" not in font:
                continue
            get = font["name"].getDebugName
            os2 = font["OS/2"] if "OS/2" in font else None
            family, sub = get(1) or "", get(2) or "Regular"
            weight = os2.usWeightClass if os2 else 400
            rows.append([str(path), i, family, sub, get(4) or "", get(6) or "", weight >= 600 or "bold" in sub.lower(),
                         bool(os2 and os2.fsSelection & 1) or "italic" in sub.lower()])
            font.close()
    except Exception:
        pass  # повреждённый файл шрифта пропускаем
    return rows
