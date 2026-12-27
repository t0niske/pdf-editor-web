"""Движок правки: находит надписи в PDF, вырезает старые буквы и вписывает новые.

Координаты: «страница» — пункты от левого верхнего угла без учёта поворота страницы,
(u, v) — те же пункты, повёрнутые вдоль строки: u идёт по строке, v — вниз от неё.
"""
from __future__ import annotations

import itertools
import math
import re
import statistics
import threading
import time
import traceback
from dataclasses import dataclass, field, replace

import pymupdf

from fontbook import BASIC, SPACES, FontBook, PdfFace, SysFace, clean_name
from journal import JOURNAL, short

mu = pymupdf.mupdf
FONTS = FontBook()
LOCK = threading.RLock()  # MuPDF нельзя вызывать из нескольких потоков сразу
HISTORY_LIMIT = 400 * 1024 * 1024
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


class EditError(Exception):
    """Ошибка, которую можно показать пользователю как есть."""
    logged = False  # уже записана в журнал


# Почему видимый текст не меняется. Показываем пользователю и пишем в журнал.
WHY = {
    "field": "Это {name}, а не текст страницы. Значения полей редактор пока не меняет.",
    "annot": "Это {name} поверх страницы, а не её текст. Такие вставки редактор пока не меняет.",
    "covered": "Эти буквы закрыты картинкой или заливкой, а видите вы то, что сверху. Так устроены распознанные сканы: правка букв под картинкой ничего не изменит.",
    "lost": "Буквы видны, но в содержимом страницы их нет, вырезать нечего.",
    "clip": "Буквы здесь служат трафаретом для заливки или картинки. Такой текст редактор не меняет.",
    "vertical": "Вертикальное письмо редактор не меняет.",
    "scan": "Это скан: видна картинка, а распознанный текст лежит под ней невидимым слоем. Букв на картинке нет, только точки.",
    "image": "Здесь картинка. Если на ней есть текст, это точки, а не буквы: менять нечего.",
    "curves": "Здесь рисунок из линий. Если это текст, его перевели в кривые: букв в файле нет, остались только контуры.",
    "hidden": "Здесь невидимый текст: на странице его не видно, поэтому он не выделяется.",
    "shape": "Здесь фон или линия, а не текст.",
    "empty": "В этом месте страницы ничего нет.",
}
UNREADABLE = "Файл не сообщает, какие это буквы: в шрифте нет таблицы символов. Сотрите «�» и наберите надпись заново."


class PasswordNeeded(Exception):
    pass


# ---------------------------------------------------------------- модель страницы

@dataclass
class Style:
    font: str
    size: float          # вертикальный кегль
    hscale: float        # растяжение по ширине
    skew: float          # наклон искусственного курсива
    flip: int            # -1, если буквы отражены
    color: tuple
    alpha: float
    stroke: float        # толщина обводки у искусственного жирного, доля кегля
    rise: float          # надстрочный/подстрочный сдвиг, доля кегля
    bold: bool
    italic: bool
    serif: bool
    mono: bool
    spacing: float = 0.0  # разрядка, доля кегля
    pen: tuple = ()        # цвет обводки
    hollow: bool = False   # только контур, без заливки

    def key(self):
        return (self.font, round(self.size, 1), round(self.hscale, 2), round(self.skew, 2), self.flip, self.color,
                round(self.alpha, 2), round(self.stroke, 3), self.pen, self.hollow, round(self.rise, 2))


class Char:
    # own: буква найдена в содержимом страницы, её можно вырезать; z: очередь рисования;
    # src: номер поля или заметки в PageModel.extras, -1 у текста страницы.
    __slots__ = ("c", "x", "y", "u", "v", "w", "s", "own", "z", "src")

    def __init__(self, c, x, y, u, v, w, s, own=True, z=-1, src=-1):
        self.c, self.x, self.y, self.u, self.v, self.w, self.s, self.own, self.z, self.src = c, x, y, u, v, w, s, own, z, src


@dataclass
class Line:
    chars: list
    d: tuple
    v: float
    junk: list = field(default_factory=list)  # точки пробелов по краям и двойников

    @property
    def u0(self): return self.chars[0].u
    @property
    def u1(self): return self.chars[-1].u + self.chars[-1].w
    @property
    def text(self): return "".join(c.c for c in self.chars)


@dataclass
class TextObject:
    id: int
    lines: list
    d: tuple
    size: float
    style: int                 # основной стиль
    align: str = "left"
    leading: float = 0.0
    flat: list = field(default_factory=list)    # (буква, стиль, Char | None)
    starts: list = field(default_factory=list)  # индексы начала строк во flat
    lock: str = ""    # почему надпись нельзя менять: ключ WHY
    reason: str = ""  # то же словами

    @property
    def text(self): return "".join(f[0] for f in self.flat)
    @property
    def left(self): return min(l.u0 for l in (self.lines[1:] or self.lines))
    @property
    def u0(self): return min(l.u0 for l in self.lines)
    @property
    def u1(self): return max(l.u1 for l in self.lines)
    @property
    def top(self): return self.lines[0].v - 0.76 * self.size
    @property
    def bottom(self): return self.lines[-1].v + 0.22 * self.size


@dataclass
class PageModel:
    objects: list
    styles: list
    vedges: list   # вертикальные границы (x, y0, y1): рамки таблиц, плашки, картинки
    hedges: list   # горизонтальные (y, x0, x1)
    rect: tuple    # размер страницы без поворота
    hidden: int    # букв невидимого слоя (распознанный скан)
    stroked: bool = False  # есть обведённые буквы
    extras: list = field(default_factory=list)  # поля и заметки: (рамка, ключ WHY, причина, может ли содержать текст)
    ghosts: list = field(default_factory=list)  # текст, который не выделяется: (рамка, ключ WHY)
    images: list = field(default_factory=list)  # рамки картинок
    covers: list = field(default_factory=list)  # то, что может закрыть текст: (очередь рисования, рамка)
    shapes: list | None = None                  # фигуры, похожие на буквы в кривых; None — рисунок слишком большой


def page_matrix(page) -> pymupdf.Matrix:
    """Из координат PDF в координаты страницы без поворота."""
    box, ctm = mu.FzRect(mu.FzRect.Fixed_UNIT), mu.FzMatrix()
    mu.pdf_page_transform(pymupdf._as_pdf_page(page.this), box, ctm)
    return pymupdf.Matrix(ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f) * page.derotation_matrix


class _TextFilter(mu.PdfSanitizeFilterOptions2):
    """MuPDF вызывает text_filter для каждой буквы; единица в ответ значит «удалить»."""

    def __init__(self, fn):
        super().__init__()
        self.use_virtual_text_filter()
        self.fn, self.error = fn, None

    def text_filter(self, ctx, ucs, n, trm, ctm, bbox, *rest):
        try:
            a, b, c, d = (trm.a * ctm.a + trm.b * ctm.c, trm.a * ctm.b + trm.b * ctm.d,
                          trm.c * ctm.a + trm.d * ctm.c, trm.c * ctm.b + trm.d * ctm.d)
            e, f = trm.e * ctm.a + trm.f * ctm.c + ctm.e, trm.e * ctm.b + trm.f * ctm.d + ctm.f
            return 1 if self.fn(a, b, c, d, e, f, bbox.x1 - bbox.x0) else 0
        except Exception as err:  # исключение нельзя пускать внутрь C-кода
            self.error = err
            return 0


def filter_text(page, fn, update):
    opts = _TextFilter(fn)
    flt = pymupdf._make_PdfFilterOptions(recurse=1, instance_forms=int(update), no_update=int(not update), sanitize=1, sopts=opts)
    pdf_page = pymupdf._as_pdf_page(page.this)
    mu.pdf_filter_page_contents(pdf_page.doc(), pdf_page, flt)
    if opts.error:
        raise opts.error


class PointIndex:
    """Поиск точки с допуском: координаты из разных проходов MuPDF чуть расходятся."""

    def __init__(self, tol=0.12):
        self.tol, self.cells = tol, {}

    def add(self, x, y, value=True):
        self.cells.setdefault((math.floor(x / self.tol), math.floor(y / self.tol)), []).append((x, y, value))

    def find(self, x, y):
        cx, cy = math.floor(x / self.tol), math.floor(y / self.tol)
        best, dist = None, self.tol
        for i in (cx - 1, cx, cx + 1):
            for j in (cy - 1, cy, cy + 1):
                for px, py, value in self.cells.get((i, j), ()):
                    r = max(abs(px - x), abs(py - y))
                    if r <= dist:
                        best, dist = value, r
        return best


TOKEN = re.compile(rb"""\s+|%[^\r\n]*|\((?:[^()\\]|\\.|\((?:[^()\\]|\\.|\((?:[^()\\]|\\.)*\))*\))*\)
    |<<|>>|<[0-9A-Fa-f\s]*>|/[^\s()<>\[\]{}/%]*|\[|\]|[^\s()<>\[\]{}/%]+|.""", re.S | re.X)
STROKE_OPS = {b"w": "LW", b"J": "LC", b"j": "LJ", b"M": "ML", b"d": "D"}


def stroke_to_gs(data: bytes) -> tuple[bytes, dict]:
    """Заменяет «0.4 w» на «/PEgs… gs».

    Фильтр MuPDF забывает толщину линии у обведённых букв (так Word делает
    псевдожирный шрифт), а ссылку на графическое состояние сохраняет.
    """
    out, states, args, pos = [], {}, 0, 0  # args: сколько последних кусков out — операнды
    while pos < len(data):
        m = TOKEN.match(data, pos)
        tok, pos = m.group(), m.end()
        if tok in STROKE_OPS:
            value = b"".join(out[len(out) - args:]).strip().decode("latin-1")
            del out[len(out) - args:]
            args = 0
            if tok == b"d":
                value = f"[{value}]"
            name = states.setdefault(f"<</{STROKE_OPS[tok]} {value}>>", f"PEgs{len(states)}")
            out.append(f" /{name} gs ".encode())
            continue
        if tok == b"ID":  # встроенная картинка: двоичные данные до EI переносим как есть
            end = re.compile(rb"\sEI(?=[\s]|$)").search(data, pos)
            stop = end.end() if end else len(data)
            out.append(tok + data[pos:stop])
            pos, args = stop, 0
            continue
        out.append(tok)
        operand = tok[:1] in b"/([<>])+-.0123456789" or tok.isspace() or tok[:1] == b"%" or tok in (b"true", b"false", b"null")
        args = args + 1 if operand else 0
    return b"".join(out), {name: value for value, name in states.items()}


def protect_strokes(page):
    doc = page.parent
    data, states = stroke_to_gs(b"\n".join(doc.xref_stream(x) or b"" for x in page.get_contents()))
    if states:
        xref = doc.get_new_xref()
        doc.update_object(xref, "<<>>")
        doc.update_stream(xref, data)
        doc.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
        for name, value in states.items():
            add_resource(doc, page.xref, "ExtGState", name, value)
    for form in {x[0] for x in page.get_xobjects()}:
        data, states = stroke_to_gs(doc.xref_stream(form) or b"")
        if states and doc.xref_get_key(form, "Resources")[0] != "null":
            states = {n.replace("PEgs", f"PEgs{form}x"): (n, v) for n, v in states.items()}
            for name, (old, value) in states.items():
                data = data.replace(f" /{old} gs ".encode(), f" /{name} gs ".encode())
                add_resource(doc, form, "ExtGState", name, value)
            doc.update_stream(form, data)


def add_resource(doc, xref, kind, name, value):
    """Добавляет ресурс странице или форме, учитывая общие и унаследованные словари."""
    t, v = doc.xref_get_key(xref, "Resources")
    if t == "null":  # ресурсы унаследованы от родителя
        node = xref
        while t == "null":
            pt, pv = doc.xref_get_key(node, "Parent")
            if pt != "xref":
                break
            node = int(pv.split()[0])
            t, v = doc.xref_get_key(node, "Resources")
        doc.xref_set_key(xref, "Resources", v if t != "null" else "<<>>")
        t, v = doc.xref_get_key(xref, "Resources")
    owner, path = (int(v.split()[0]), "") if t == "xref" else (xref, "Resources/")
    t, v = doc.xref_get_key(owner, path + kind)
    if t == "xref":
        owner, path = int(v.split()[0]), ""
    else:
        if t == "null":
            doc.xref_set_key(owner, path + kind, "<<>>")
        path += kind + "/"
    doc.xref_set_key(owner, path + name, value)


TEXT_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP


def read_lines(page):
    """Строки страницы с настоящими буквами.

    К тексту бывает приложена подмена (ActualText). Букв в ней может быть меньше, чем
    напечатано, и лишние остались бы на странице. Берём её, только если сами буквы не читаются.
    """
    def read(flags):
        return [l for b in page.get_text("rawdict", flags=flags)["blocks"] for l in b.get("lines", ())]

    def unread(lines):
        return sum(ch["c"] == "\ufffd" for l in lines for s in l["spans"] for ch in s["chars"])

    lines = read(TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT)
    bad = unread(lines)
    if bad:
        other = read(TEXT_FLAGS)
        if unread(other) < bad:
            return other
    return lines


ANNOTS = {"FreeText": "текстовая заметка", "Stamp": "штамп", "Redact": "пометка на удаление"}
FIELDS = {"Text": "поле формы", "ComboBox": "список в форме", "ListBox": "список в форме", "Button": "кнопка формы",
          "CheckBox": "флажок формы", "RadioButton": "переключатель формы", "Signature": "поле подписи"}


def read_extras(page):
    """Поля форм и заметки: они нарисованы поверх страницы и хранятся отдельно от неё."""
    out = []
    try:
        for w in page.widgets():
            name = FIELDS.get(w.field_type_string, "поле формы") + (f" «{short(w.field_name, 40)}»" if w.field_name else "")
            out.append((tuple(w.rect), "field", WHY["field"].format(name=name), True))
        for a in page.annots():
            kind = a.type[1]
            if kind not in ("Link", "Popup"):
                marks = kind in ("Highlight", "Underline", "Squiggly", "StrikeOut")
                out.append((tuple(a.rect), "annot", WHY["annot"].format(name=ANNOTS.get(kind, f"заметка ({kind})")), not marks))
    except Exception as err:
        JOURNAL.add("warn", f"Не удалось прочитать поля и заметки: {type(err).__name__}: {err}")
    return out


def inside(rect, x, y, pad=0.0):
    return rect[0] - pad <= x <= rect[2] + pad and rect[1] - pad <= y <= rect[3] + pad


def build_model(page) -> PageModel:
    T = page_matrix(page)
    mats = PointIndex()
    ta, tb, tc, td, te, tf = T

    def collect(a, b, c, d, e, f, width):
        mats.add(e * ta + f * tc + te, e * tb + f * td + tf, (a, b, c, d, width))

    if page.get_xobjects():
        # Во вложенные формы MuPDF заходит, только когда переписывает страницу: читаем на копии.
        copy = pymupdf.open()
        copy.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        filter_text(copy[0], collect, update=True)
        copy.close()
    else:
        filter_text(page, collect, update=False)

    styles: list[Style] = []
    index: dict = {}
    segments: list[Line] = []
    hidden = 0
    ghosts = []
    content = read_lines(page)
    trace = page.get_texttrace()
    order = PointIndex()
    for span in trace:
        for _, _, (x, y), _ in span["chars"]:
            order.add(x, y, span["seqno"])
    extras = read_extras(page)
    pens, fills, stroked = PointIndex(), PointIndex(), any(s["type"] == 1 for s in trace)
    if stroked:
        for span in trace:
            for _, _, (x, y), _ in span["chars"]:
                if span["type"] == 1:
                    pens.add(x, y, (span["linewidth"] or 0.0, tuple(span["color"])))
                elif span["type"] == 0:
                    fills.add(x, y)
    for line in content:
        if line.get("wmode"):
            ghosts.append((line["bbox"], "vertical"))
            continue
        d = dx, dy = line["dir"]
        raw = []
        for span in line["spans"]:
            flags = span.get("char_flags", 16)
            if not flags & 48 or span.get("alpha", 255) == 0:
                hidden += len(span["chars"])
                ghosts.append((span["bbox"], "clip" if flags & 64 else "hidden"))
                continue
            for ch in span["chars"]:
                raw.append((span, ch))
        raw = _unspace(raw, d)
        if not raw:
            continue
        vs = [-ch["origin"][0] * dy + ch["origin"][1] * dx for _, ch in raw]
        base = statistics.median_low(vs)
        chars = []
        for (span, ch), v in zip(raw, vs):
            x, y = ch["origin"]
            m = mats.find(x, y)
            size, hscale, skew, flip = span["size"], 1.0, 0.0, 1
            if m:
                a, b, c, e, em = m
                h = math.hypot(a, b)
                if h > 1e-6:
                    ux, uy = a / h, b / h
                    height, lean = -c * uy + e * ux, c * ux + e * uy
                    if abs(height) > 1e-6:
                        size, flip = abs(height), 1 if height > 0 else -1
                        hscale, skew = h / size, lean / size
            rgb = span["color"]
            f = span["flags"]
            pen = pens.find(x, y) if stroked else None
            st = Style(span["font"], size, hscale, skew if abs(skew) > 0.01 else 0.0, flip,
                       ((rgb >> 16 & 255) / 255, (rgb >> 8 & 255) / 255, (rgb & 255) / 255),
                       span.get("alpha", 255) / 255, pen[0] / size if pen else 0.0,
                       (v - base) / size if abs(v - base) > 0.04 * size else 0.0,
                       bool(f & 16), bool(f & 2), bool(f & 4), bool(f & 8),
                       pen=pen[1] if pen else (), hollow=bool(pen and not fills.find(x, y)))
            k = st.key()
            if k not in index:
                index[k] = len(styles)
                styles.append(st)
            # Ширина буквы вдоль строки из рамки, повёрнутой вместе с текстом.
            bx0, by0, bx1, by1 = ch["bbox"]
            tall = (span["ascender"] - span["descender"]) * span["size"]
            if abs(dx) >= abs(dy):
                w = (bx1 - bx0 - tall * abs(dy)) / abs(dx)
            else:
                w = (by1 - by0 - tall * abs(dx)) / abs(dy)
            if m and em > 0:
                w = em * math.hypot(m[0], m[1])  # точная ширина из самого шрифта
            c = " " if ch["c"] in SPACES else ch["c"]
            src = -1
            if not m and extras:  # в содержимом страницы такой буквы нет: она из поля или заметки
                src = chars[-1].src if c == " " and chars else next(
                    (i for i, e in enumerate(extras) if e[3] and inside(e[0], x, y, 1)), -1)
            z = order.find(x, y)
            chars.append(Char(c, x, y, x * dx + y * dy, v, max(w, 0.0), index[k], bool(m), -1 if z is None else z, src))
        # Большие пустоты внутри строки означают разные колонки или ячейки.
        part = [chars[0]]
        for a, b in zip(chars, chars[1:]):
            if b.u - (a.u + a.w) > 1.6 * styles[a.s].size or b.u < a.u - styles[a.s].size or a.src != b.src:
                segments.append(Line(part, d, base))
                part = []
            part.append(b)
        segments.append(Line(part, d, base))

    lines = []
    for seg in segments:
        while seg.chars and seg.chars[0].c == " ":
            seg.junk.append(seg.chars.pop(0))
        while seg.chars and seg.chars[-1].c == " ":
            seg.junk.append(seg.chars.pop())
        if not seg.chars:
            continue
        twin = next((l for l in lines[-60:] if l.text == seg.text and l.chars[0].src == seg.chars[0].src and same_dir(l.d, seg.d) and abs(l.v - seg.v) < 0.15 * styles[seg.chars[0].s].size
                     and abs(l.u0 - seg.u0) < 0.15 * styles[seg.chars[0].s].size), None)
        if twin:  # та же надпись напечатана второй раз со сдвигом: тень или псевдожирность
            twin.junk += seg.junk + twin.chars
            twin.chars, twin.v, twin.d = seg.chars, seg.v, seg.d  # видна та, что напечатана последней
            continue
        lines.append(seg)

    _measure_spacing(lines, styles)
    vedges, hedges, shapes = _edges(page)
    rect = pymupdf.Rect(page.rect) * page.derotation_matrix
    drawn = page.get_bboxlog()
    images = [r for kind, r in drawn if kind in ("fill-image", "fill-imgmask")]
    covers = [(i, r) for i, (kind, r) in enumerate(drawn) if kind in ("fill-image", "fill-imgmask", "fill-path", "fill-shade")
              and (r[2] - r[0]) * (r[3] - r[1]) > 60]
    covers = sorted(covers, key=lambda c: (c[1][0] - c[1][2]) * (c[1][3] - c[1][1]))[:300]  # крупные вперёд
    model = PageModel([], styles, vedges, hedges, (rect.x0, rect.y0, rect.x1, rect.y1), hidden, stroked,
                      extras, ghosts, images, covers, shapes)
    model.objects = _group(lines, model)
    for o in model.objects:
        letters = [c for l in o.lines for c in l.chars if c.c != " "]
        if letters[0].src >= 0:
            _, o.lock, o.reason, _ = extras[letters[0].src]
        elif sum(not c.own for c in letters) > 0.5 * len(letters):
            o.lock, o.reason = "lost", WHY["lost"]
    return model


def maybe_covered(o, model):
    """Поверх большинства букв надписи потом нарисовано что-то ещё."""
    dx, dy = o.d
    letters = [c for l in o.lines for c in l.chars if c.c != " "]
    count = 0
    for c in letters:
        u, v = c.u + c.w / 2, c.v - 0.3 * o.size
        x, y = u * dx - v * dy, u * dy + v * dx
        count += any(i > c.z and inside(r, x, y) for i, r in model.covers)
    return count > 0.6 * len(letters)


def _unspace(raw, d):
    """В разрядке («С Л О В О») MuPDF сам дорисовывает пробелы между буквами. Убираем их."""
    fake = [bool(ch.get("synthetic")) for _, ch in raw]
    if sum(fake) < 3:
        return raw
    real = [i for i, f in enumerate(fake) if not f]
    pairs = [(a, b) for a, b in zip(real, real[1:]) if raw[a][1]["c"] not in SPACES + " " and raw[b][1]["c"] not in SPACES + " "]
    if not pairs or sum(b - a > 1 for a, b in pairs) < 0.6 * len(pairs):
        return raw

    def along(i): return raw[i][1]["origin"][0] * d[0] + raw[i][1]["origin"][1] * d[1]
    size = raw[0][0]["size"]
    usual = statistics.median(along(b) - along(a) for a, b in pairs)
    drop = {i for a, b in pairs if along(b) - along(a) < usual + 0.45 * size for i in range(a + 1, b)}
    return [r for i, r in enumerate(raw) if i not in drop]


def _measure_spacing(lines, styles):
    """Разрядка у каждой строки своя, поэтому строка с разрядкой получает отдельный стиль."""
    index: dict = {}
    for line in lines:
        gaps: dict[int, list] = {}
        for a, b in zip(line.chars, line.chars[1:]):
            if a.s == b.s and a.c != " " and b.c != " " and a.w > 0:
                gaps.setdefault(a.s, []).append((b.u - a.u - a.w) / styles[a.s].size)
        swap = {}
        for s, g in gaps.items():
            mid = round(statistics.median(g), 3)
            if len(g) >= 3 and abs(mid) > 0.008 and statistics.median(abs(x - mid) for x in g) < 0.02:
                key = (s, round(mid, 2))
                if key not in index:
                    index[key] = len(styles)
                    styles.append(replace(styles[s], spacing=mid))
                swap[s] = index[key]
        for c in line.chars:
            c.s = swap.get(c.s, c.s)


def _edges(page):
    vert, horiz, shapes = [], [], []

    def box(x0, y0, x1, y1):
        if y1 - y0 > 3:
            vert.extend([(x0, y0, y1), (x1, y0, y1)])
        if x1 - x0 > 3:
            horiz.extend([(y0, x0, x1), (y1, x0, x1)])

    try:
        if sum(len(page.parent.xref_stream_raw(x) or b"") for x in page.get_contents()) > 1_500_000:
            return vert, horiz, None  # огромный чертёж: разбор линий занял бы секунды
        for path in page.get_cdrawings():
            for item in path["items"]:
                if item[0] == "re":
                    box(*pymupdf.Rect(item[1]).normalize())
                elif item[0] == "l":
                    (ax, ay), (bx, by) = item[1], item[2]
                    if abs(ax - bx) < 0.5 or abs(ay - by) < 0.5:
                        box(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
            curved = sum(i[0] == "c" for i in path["items"])
            if curved:  # плашка со скруглёнными углами
                box(*path["rect"])
            x0, y0, x1, y1 = path["rect"]
            n = len(path["items"])
            if (n > 40 or n >= 6 and y1 - y0 < 80 and x1 - x0 < 120) and not (curved <= 8 and n <= 9 and n - curved >= 4):
                shapes.append((x0, y0, x1, y1))  # похоже на букву или слово контуром, а не на плашку
        rotation = page.derotation_matrix
        for img in page.get_image_info():
            box(*(pymupdf.Rect(img["bbox"]) * rotation if page.rotation else img["bbox"]))
    except Exception:
        pass  # без рамок правка работает, просто менее точно угадывает свободное место
    return vert, horiz, shapes


BULLET = re.compile(r"^\s*([•●▪◦‣·–—\-*]\s|\d{1,3}[.)]\s|[a-zа-я][.)]\s)", re.I)


def _group(lines, model) -> list[TextObject]:
    styles = model.styles

    def main_style(line):
        count: dict[int, int] = {}
        for c in line.chars:
            count[c.s] = count.get(c.s, 0) + 1
        return max(count, key=count.get)

    groups: list[dict] = []
    # Сверху вниз, а не в порядке записи в файле: исправленные строки дописаны в его конец.
    for line in sorted(lines, key=lambda l: (round(l.d[0], 2), round(l.d[1], 2), round(l.v, 1), l.u0)):
        s = main_style(line)
        size, st = styles[s].size, styles[s]
        home = None
        if not BULLET.match(line.text):
            for g in reversed(groups[-60:]):
                last, gs = g["lines"][-1], styles[g["style"]]
                gap = line.v - last.v
                if (line.chars[0].src != last.chars[0].src or not same_dir(line.d, last.d) or abs(gs.size - size) > 0.06 * size
                        or gs.bold != st.bold or gs.color != st.color or not 0.85 * size < gap < 1.8 * size):
                    continue
                if len(g["lines"]) > 1 and abs(gap - g["leading"]) > 0.12 * size:
                    continue
                if not _same_paragraph(g["lines"], line, size) or _edge_between(model, last, line):
                    continue
                home = g
                break
        if home:
            home["lines"].append(line)
            home["leading"] = (line.v - home["lines"][0].v) / (len(home["lines"]) - 1)
        else:
            groups.append({"lines": [line], "style": s, "leading": 1.2 * size})

    objects = []
    for g in groups:
        o = TextObject(len(objects), g["lines"], g["lines"][0].d, styles[g["style"]].size, g["style"], leading=g["leading"])
        for i, line in enumerate(o.lines):
            if i:
                prev = o.flat[-1][0]
                glued = prev == "\u00ad" or (prev == "-" and len(o.flat) > 1 and o.flat[-2][0].isalpha() and line.chars[0].c.isalpha())
                if not glued and not (_cjk(prev) and _cjk(line.chars[0].c)):
                    o.flat.append((" ", o.flat[-1][1], None))
            o.starts.append(len(o.flat))
            o.flat.extend((c.c, c.s, c) for c in line.chars)
        objects.append(o)
    for o in objects:
        o.align = _alignment(o, objects, model)
    return objects


def _cjk(c):
    return "\u3040" <= c <= "\u9fff" or "\uac00" <= c <= "\ud7a3"


def _same_paragraph(lines, new, size):
    last = lines[-1]
    left = min(l.u0 for l in (lines[1:] or lines))
    right = max(max(l.u1 for l in lines), new.u1)
    tol = 0.3 * size
    lefty = abs(new.u0 - left) < tol or (len(lines) == 1 and 0 < last.u0 - new.u0 < 5 * size)
    centered = abs((new.u0 + new.u1) - (last.u0 + last.u1)) / 2 < tol
    righty = abs(new.u1 - last.u1) < tol
    if not (lefty or centered or righty):
        return False
    # Если первое слово новой строки влезало в предыдущую, перенос был намеренным.
    word = new.chars[0].u
    for c in new.chars:
        if c.c == " ":
            break
        word = c.u + c.w
    room = right - (left if lefty else min(l.u0 for l in lines + [new])) - (last.u1 - (left if lefty else last.u0))
    return room < (word - new.u0) + 0.25 * size


def same_dir(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) < 0.004


def _axis(d):
    return min(abs(d[0]), abs(d[1])) < 0.001


def _local_edges(model, d):
    """Границы в координатах строки. Для наклонного текста рамки не учитываем."""
    if not _axis(d):
        return [], []
    dx, dy = round(d[0]), round(d[1])
    vert, horiz = [], []
    for x, a, b in model.vedges:
        if dy == 0:
            vert.append((x * dx, *sorted((a * dx, b * dx))))
        else:
            horiz.append((-x * dy, *sorted((a * dy, b * dy))))
    for y, a, b in model.hedges:
        if dy == 0:
            horiz.append((y * dx, *sorted((a * dx, b * dx))))
        else:
            vert.append((y * dy, *sorted((-a * dy, -b * dy))))
    return vert, horiz


def _edge_between(model, a, b):
    _, horiz = _local_edges(model, a.d)
    lo, hi = max(a.u0, b.u0), min(a.u1, b.u1)
    return any(a.v + 1 < v < b.v - 1 and x0 < hi and x1 > lo for v, x0, x1 in horiz)


def _alignment(o, objects, model):
    if len(o.lines) > 1:
        def spread(vals): return max(vals) - min(vals)
        tol = 0.2 * o.size
        rest = o.lines[1:]
        left = spread([l.u0 for l in rest]) < tol and o.lines[0].u0 - o.left > -tol
        if left and (len(o.lines) > 2 or abs(o.lines[0].u0 - o.left) < tol):
            return "justify" if len(o.lines) > 2 and spread([l.u1 for l in o.lines[:-1]]) < tol else "left"
        if spread([l.u1 for l in o.lines]) < tol:
            return "right"
        if spread([(l.u0 + l.u1) / 2 for l in o.lines]) < tol:
            return "center"
        return "left"
    # Одна строка: смотрим на соседей и на то, внутри чего она стоит.
    same = [p for p in objects if p is not o and same_dir(p.d, o.d)]
    tol = 0.12 * o.size + 0.4
    on_left = sum(abs(p.left - o.u0) < tol for p in same)
    on_right = sum(abs(p.u1 - o.u1) < tol for p in same)
    left, right = _walls(o, model)
    mid = (o.u0 + o.u1) / 2
    if left is not None and right is not None and abs((left + right) / 2 - mid) < 0.15 * o.size and o.u0 - left > 1.2 * o.size:
        return "center"
    number = bool(re.fullmatch(r"[\d\s.,+\-–−%()₽$€]+", o.text))  # числа в столбце чаще прижаты вправо
    if on_right and (on_right > on_left or number and on_right == on_left):
        return "right"
    if on_left:
        return "left"
    page0, page1 = _page_span(model, o.d)
    return "center" if abs((page0 + page1) / 2 - mid) < 0.25 * o.size and _axis(o.d) else "left"


def _walls(o, model):
    vert, _ = _local_edges(model, o.d)
    near = [x for x, a, b in vert if a < o.lines[0].v - 0.2 * o.size and b > o.lines[0].v - 0.5 * o.size]
    return max((x for x in near if x <= o.u0 + 1), default=None), min((x for x in near if x >= o.u1 - 1), default=None)


def _page_span(model, d):
    x0, y0, x1, y1 = model.rect
    us = [x * d[0] + y * d[1] for x in (x0, x1) for y in (y0, y1)]
    return min(us), max(us)


def free_space(o, model):
    """Докуда надпись может расти: (левая граница, правая, нижняя)."""
    x0, y0, x1, y1 = model.rect
    dx, dy = o.d
    if not _axis(o.d):
        # Наклонная строка: идём вдоль неё до края страницы, вниз не растём.
        px, py = o.lines[0].chars[0].x, o.lines[0].chars[0].y
        reach = min([(x1 - px) / dx if dx > 0 else (x0 - px) / dx if dx < 0 else 1e9,
                     (y1 - py) / dy if dy > 0 else (y0 - py) / dy if dy < 0 else 1e9])
        return o.u0, max(o.u0 + reach - 0.5 * o.size, o.u1), o.bottom
    page0, page1 = _page_span(model, o.d)
    vs = [-x * dy + y * dx for x in (x0, x1) for y in (y0, y1)]
    same = [p for p in model.objects if same_dir(p.d, o.d)]
    margin = min(max(min(p.u0 for p in same) - page0, 12), 60)
    left = min(page0 + margin, o.u0)
    right = max(page1 - margin, max(p.u1 for p in same))
    wall0, wall1 = _walls(o, model)
    if wall0 is not None:
        left = max(left, min(wall0 + 0.3 * o.size, o.u0))
    if wall1 is not None:
        right = min(right, max(wall1 - 0.3 * o.size, o.u1))
    for p in same:
        if p is o or p.bottom <= o.top or p.top >= o.bottom:
            continue
        if p.u0 >= o.u1 - 1:
            right = min(right, max(p.u0 - 0.6 * o.size, o.u1))
        if p.u1 <= o.u0 + 1:
            left = max(left, min(p.u1 + 0.6 * o.size, o.u0))
    bottom = max(vs) - 12
    lo, hi = (o.u0, max(o.u1, right if len(o.lines) == 1 else o.u1))
    last = o.lines[-1].v
    _, horiz = _local_edges(model, o.d)
    for v, a, b in horiz:
        if v > last + 0.1 * o.size and a < hi and b > lo:
            bottom = min(bottom, v - 0.1 * o.size)
    for p in same:
        if p is not o and p.top > last - 0.3 * o.size and p.u0 < hi and p.u1 > lo:
            bottom = min(bottom, p.top - 0.1 * p.size)
    return left, right, max(bottom, o.bottom)


# ---------------------------------------------------------------- вёрстка нового текста

@dataclass
class Glyphs:
    """Чем печатать буквы одного стиля."""
    table: dict            # буква -> (PdfFace, hex | None, ширина)
    replaced: str = ""     # имя шрифта-замены, если родной не подошёл


@dataclass
class Plan:
    obj: TextObject
    remove: list           # старые буквы (Char), которые надо вырезать
    ops: list              # (стиль, face, u, v, [(hex, ширина, шаг)], масштаб)
    expect: list           # (буква, u, v) для проверки
    notices: list


BREAK_AFTER = re.compile(r"[-\u2010\u2013\u2014/]")
_TEXT_MAP = str.maketrans({**dict.fromkeys(SPACES, " "), "\r": None})


def _requested_text(runs):
    return "".join(t for t, _ in runs).translate(_TEXT_MAP).rstrip(" \n")


def _inherit_styles(old: list[tuple[str, int]], new: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Браузер может удалить span вместе с выделенным текстом при вводе или вставке."""
    if not new or len({s for _, s in old}) < 2:
        return new
    a = 0
    while a < min(len(old), len(new)) and old[a][0] == new[a][0]:
        a += 1
    b, end = len(old), len(new)
    while b > a and end > a and old[b - 1][0] == new[end - 1][0]:
        b -= 1
        end -= 1
    if a == b == end:
        return new
    # Совпавшие края сохраняют оформление. Если заменяли один стиль,
    # наследуем его, даже когда выделение захватило пробел соседнего стиля.
    middle = new[a:end]
    styles = {s for c, s in old[a:b] if not c.isspace()}
    if len({s for c, s in middle if not c.isspace()}) == 1:
        if len(styles) == 1:
            style = styles.pop()
            middle = [(c, style) for c, _ in middle]
        elif len(styles) > 1:
            # В замене нескольких слов без разметки переносим стили по словам,
            # если каждому слову соответствует одно новое.
            before = list(re.finditer(r"\S+|\s+", "".join(c for c, _ in old[a:b])))
            after = list(re.finditer(r"\S+|\s+", "".join(c for c, _ in middle)))
            if len(before) == len(after) and before[0].group().isspace() == after[0].group().isspace():
                for src, dst in zip(before, after):
                    word = {s for _, s in old[a + src.start():a + src.end()]}
                    if len(word) == 1:
                        style = word.pop()
                        middle[dst.start():dst.end()] = [(c, style) for c in dst.group()]
    return old[:a] + middle + old[b:]


def make_plan(model, o, runs, glyphs_for, align=None, size=None) -> Plan:
    styles = model.styles
    new = [(c, s if 0 <= s < len(styles) else o.style)
           for t, s in runs for c in t.translate(_TEXT_MAP)]
    while new and new[-1][0] in " \n":
        new.pop()
    old = [(c, s) for c, s, _ in o.flat]
    new = _inherit_styles(old, new)
    head = 0
    while head < min(len(new), len(old)) and new[head] == old[head]:
        head += 1
    tail = 0
    while tail < min(len(new), len(old)) - head and new[-1 - tail] == old[-1 - tail]:
        tail += 1
    shift = len(new) - len(old)

    def origin(i):  # номер этой буквы в старом тексте, если она не менялась
        return i if i < head else i - shift if i >= len(new) - tail else -1

    align = align or o.align
    factor = size / o.size if size else 1.0
    notices: list[str] = []
    table: dict[int, Glyphs] = {}
    for s in {s for _, s in new}:
        table[s] = glyphs_for(styles[s], {c for c, t in new if t == s and c != "\n"})
        if table[s].replaced:
            notices.append(f"В шрифте «{pretty(styles[s].font)}» нет части букв, взял похожий: {table[s].replaced}.")
    swapped = any(g.replaced for g in table.values())
    starts = {f: i for i, f in enumerate(o.starts)}
    ends = [o.starts[i] + len(l.chars) for i, l in enumerate(o.lines)]

    def natural(i, k):
        c, s = new[i]
        st = styles[s]
        return (table[s].table[c][2] * st.hscale + st.spacing) * st.size * k

    def advance(i, k):
        j = origin(i)
        if j >= 0 and not swapped and new[i][0] != " " and i + 1 < len(new) and origin(i + 1) == j + 1:
            a, b = o.flat[j][2], o.flat[j + 1][2]
            if a and b and abs(a.v - b.v) < 0.3 * o.size and b.u > a.u:
                return (b.u - a.u) * k
        return natural(i, k)

    def break_lines(width, k, keep):
        """Режет текст на строки. Нетронутые старые строки сохраняет как были."""
        rows, i, n = [], 0, len(new)
        while i < n:
            limit = width - (indent if not rows else 0)
            j = origin(i)
            if keep and j in starts:
                end = ends[starts[j]]
                stop = i + end - j
                # Совпадения краёв недостаточно: внутри могла измениться дата той же длины.
                if stop <= n and new[i:stop] == old[j:end] and (
                        stop == n or new[stop][0] == "\n" or origin(stop) == end):
                    rows.append((i, stop, starts[j], stop == n or new[stop][0] == "\n"))
                    i = stop + (1 if stop < n and new[stop][0] in " \n" else 0)
                    continue
            x, p, cut = 0.0, i, None
            while p < n and new[p][0] != "\n":
                step = advance(p, k)
                if new[p][0] == " ":
                    cut = (p, p + 1)
                elif x + natural(p, k) > limit + 0.02 * o.size and p > i:
                    break
                x += step
                p += 1
                if BREAK_AFTER.match(new[p - 1][0]) and p < n and new[p][0] not in " \n" and p - 2 >= i and new[p - 2][0] != " " and x <= limit:
                    cut = (p, p)
            if p >= n or new[p][0] == "\n":
                rows.append((i, p, None, True))
                i = p + 1
                if p < n and p + 1 >= n:
                    break
            elif cut and cut[0] > i:
                rows.append((i, cut[0], None, False))
                i = cut[1]
                while i < n and new[i][0] == " ":
                    i += 1
            else:
                rows.append((i, p, None, False))  # слово длиннее строки: режем по буквам
                i = p
        return rows

    def width_of(a, b, k):
        while b > a and new[b - 1][0] == " ":
            b -= 1
        return sum(advance(i, k) for i in range(a, b - 1)) + (natural(b - 1, k) if b > a else 0)

    left, right, floor = free_space(o, model)
    single = len(o.lines) == 1
    indent = o.lines[0].u0 - o.left if not single and align in ("left", "justify") else 0.0
    if single:
        mid = (o.u0 + o.u1) / 2
        room = {"left": right - o.u0, "justify": right - o.u0, "right": o.u1 - left, "center": 2 * min(mid - left, right - mid)}[align]
        room = max(room, o.u1 - o.u0)
    else:
        room = o.u1 - o.left
    can_wrap = _axis(o.d)
    keep = factor == 1.0 and align == o.align and not swapped

    # Сначала как есть, потом теснее строки, потом мельче кегль.
    if size:
        attempts = [(factor, 1.0)]
    else:
        attempts = [(1.0, 1.0), (1.0, 0.95), (1.0, 0.9)] + [(1 - 0.03 * i, 0.92) for i in range(1, 17)]
    rows, k, tight, fits, first = [], factor, 1.0, False, o.lines[0].v
    for k, tight in attempts:
        exact = keep and k == 1.0 and tight == 1.0
        rows = break_lines(room if can_wrap else 1e9, k, exact)
        lead = o.leading * k * tight
        first = o.lines[0].v - (0.72 * o.size * (1 - k) if len(rows) > 1 and not size else 0)
        low = first + (len(rows) - 1) * lead + 0.22 * o.size * k
        if len(rows) <= len(o.lines):
            low = min(low, o.bottom)
        wide = max((width_of(a, b, k) for a, b, *_ in rows), default=0)
        broken = any(not hard and b < len(new) and new[b][0] != " " and not BREAK_AFTER.match(new[b - 1][0]) for a, b, _, hard in rows)
        fits = low <= floor + 0.02 * o.size and wide <= room + 0.15 * o.size and not broken
        if fits:
            break
    if fits and k < 1 and not size:
        notices.append(f"Текст длиннее места: кегль уменьшен с {o.size:.4g} до {o.size * k:.3g}.")
    if not fits and new:
        notices.append("Новый текст не помещается и может заходить на соседние элементы.")

    exact = keep and k == 1.0 and tight == 1.0
    lead = o.leading * k * tight
    plan = Plan(o, [], [], [], notices)
    kept = set()
    for n, (a, b, was, hard) in enumerate(rows):
        while b > a and new[b - 1][0] == " ":
            b -= 1
        last_changed = align == "justify" and was is not None and hard != (was == len(o.lines) - 1)
        if exact and was == n and not last_changed:
            kept.add(n)
            continue
        v = o.lines[n].v if exact and n < len(o.lines) else (o.lines[-1].v + (n - len(o.lines) + 1) * lead if exact else first + n * lead)
        w = width_of(a, b, k)
        extra = 0.0
        if align == "right":
            u = o.u1 - w
        elif align == "center":
            u = (o.u0 + o.u1) / 2 - w / 2
        else:
            u = o.lines[0].u0 if n == 0 else o.left
            gaps = sum(new[i][0] == " " for i in range(a, b))
            if align == "justify" and not hard and gaps:
                extra = (room - (indent if n == 0 else 0) - w) / gaps
                extra = max(min(extra, 1.5 * o.size), -0.15 * o.size)
        run = None
        for i in range(a, b):
            c, s = new[i]
            face, code, em = table[s].table[c]
            step = advance(i, k) + (extra if c == " " else 0)
            if run is None or run[0] != s or run[1] is not face:
                run = (s, face, u, v, [], k)
                plan.ops.append(run)
            run[4].append((code, em, step))
            if code and c != " ":
                plan.expect.append((c, u, v + styles[s].rise * styles[s].size * k))
            u += step
    for i, line in enumerate(o.lines):
        if i not in kept:
            plan.remove += line.chars + line.junk
    return plan


def pretty(font):
    return re.sub(r"^[A-Z]{6}\+", "", font).replace("#20", " ") or "без имени"


# ---------------------------------------------------------------- документ

class Document:
    numbers = itertools.count(1)

    def __init__(self, data: bytes, name: str, password: str = ""):
        self.name, self.password = name, password
        self.no = next(self.numbers)
        self.reported: set[int] = set()  # страницы, о которых уже есть запись в журнале
        self.trace: list[str] = []       # подробности текущей правки
        self.history: list[tuple[bytes, list[int]]] = [(data, [])]
        self.pos = 0
        self.saved_pos = 0
        self.epoch = 0  # растёт, когда документ перечитан и номера шрифтов могли сдвинуться
        self._open(data)
        if not self.doc.is_pdf:
            raise EditError("Это не PDF. Откройте файл с расширением .pdf.")
        if not len(self.doc):
            raise EditError("В этом PDF нет страниц.")
        self.revs = [0] * len(self.doc)
        self.signed = self.doc.get_sigflags() > 0
        meta = self.doc.metadata or {}
        self.log("info", f"Открыт документ: страниц {len(self.doc)}, {len(data) / 1024:.0f} КБ.",
                 [f"Чем сделан: {short(meta.get('producer') or 'не указано', 80)}; программа: {short(meta.get('creator') or 'не указана', 80)}; {meta.get('format')}"]
                 + (["Есть электронная подпись: после правки она станет недействительной."] if self.signed else []))

    def _open(self, data):
        try:
            doc = pymupdf.open(stream=data, filetype="pdf")
        except Exception:
            raise EditError("Не удалось открыть файл: он повреждён или это не PDF.") from None
        if doc.needs_pass and not doc.authenticate(self.password):
            raise PasswordNeeded()
        self.doc = doc
        self.epoch += 1
        self.models: dict[int, PageModel] = {}
        self.faces: dict[int, PdfFace] = {}
        self.embedded: dict[tuple, list] = {}

    def log(self, level, text, details=(), page=None):
        JOURNAL.add(level, text, details, self, page)

    # --- чтение

    def model(self, pno) -> PageModel:
        if pno not in self.models:
            model = build_model(self.doc[pno])
            try:
                self._lock_covered(pno, model)
            except Exception as err:  # проверка лишь предупреждает, правке она не нужна
                self.log("warn", f"Не удалось проверить, не закрыт ли текст картинкой: {type(err).__name__}: {err}", page=pno)
            self.models[pno] = model
        return self.models[pno]

    def _lock_covered(self, pno, model):
        """Находит надписи, которых не видно под картинкой: убираем буквы и смотрим, изменилась ли страница."""
        doubtful = [o for o in model.objects if not o.lock and maybe_covered(o, model)]
        if not doubtful:
            return
        doc = pymupdf.open()
        doc.insert_pdf(self.doc, from_page=pno, to_page=pno)
        try:
            page = doc[0]
            zoom = min(1.5, math.sqrt(4e6 / max(page.rect.width * page.rect.height, 1)))
            view = pymupdf.Matrix(zoom, zoom)
            a = page.get_pixmap(matrix=view, alpha=False)
            self._erase(page, [c for o in doubtful for l in o.lines for c in l.chars + l.junk], model.stroked)
            page = doc[0]
            b = page.get_pixmap(matrix=view, alpha=False)
            for o in doubtful:
                dx, dy = o.d
                r = (pymupdf.Rect(o.u0, o.top, o.u1, o.bottom) * (pymupdf.Matrix(dx, dy, -dy, dx, 0, 0) * page.rotation_matrix * view)).irect
                x0, x1 = max(r.x0, 0) * a.n, min(r.x1, a.width) * a.n
                rows = range(max(r.y0, 0) * a.stride, min(r.y1, a.height) * a.stride, a.stride)
                if x1 > x0 and all(a.samples_mv[y + x0:y + x1] == b.samples_mv[y + x0:y + x1] for y in rows):
                    o.lock, o.reason = "covered", WHY["covered"]
        finally:
            doc.close()

    def _report(self, pno, model):
        """Запись в журнал при первом показе страницы: что на ней меняется, а что нет и почему."""
        if pno in self.reported:
            return
        self.reported.add(pno)
        page, locked = self.doc[pno], [o for o in model.objects if o.lock]
        free = len(model.objects) - len(locked)
        details = [f"Не меняется «{short(o.text)}». {o.reason}" for o in locked[:40]]
        if len(locked) > 40:
            details.append(f"…и ещё {len(locked) - 40} таких надписей.")
        area = (model.rect[2] - model.rect[0]) * (model.rect[3] - model.rect[1]) or 1
        if model.images:
            big = max((r[2] - r[0]) * (r[3] - r[1]) for r in model.images) / area
            details.append(f"Картинок: {len(model.images)}, самая большая занимает {min(big, 1):.0%} страницы. Текст внутри картинок не меняется.")
        if model.hidden:
            details.append(f"Невидимых букв: {model.hidden}. " + (WHY["clip"] if any(k == "clip" for _, k in model.ghosts) else "Обычно это распознанный слой под сканом."))
        if any(k == "vertical" for _, k in model.ghosts):
            details.append(WHY["vertical"])
        if model.shapes is None:
            details.append("На странице очень большой рисунок из линий, фигуры в нём не разобраны.")
        elif len(model.shapes) > 5:
            details.append(f"Фигур, похожих на буквы в кривых: {len(model.shapes)}. Если текст рядом не выделяется, скорее всего, он переведён в кривые.")
        unread = sum("\ufffd" in o.text for o in model.objects)
        if unread:
            details.append(f"Нечитаемых надписей: {unread}. {UNREADABLE}")
        fonts = {pretty(f[3]): f"{pretty(f[3])} ({f[2]}, {'не встроен' if f[1] == 'n/a' else 'встроен'})" for f in page.get_fonts(full=True)}
        if fonts:
            details.append("Шрифты: " + ", ".join(list(fonts.values())[:15]) + ("…" if len(fonts) > 15 else "") + ".")
        problem = locked or unread or model.hidden or not model.objects or model.shapes is None or len(model.shapes) > 5
        self.log("warn" if problem else "info", f"Надписей {len(model.objects)}, можно менять {free}.", details, pno)

    def why(self, pno, x, y):
        """Объясняет щелчок мимо надписей: что лежит в этой точке показанной страницы."""
        page, model = self.doc[pno], self.model(pno)
        p = pymupdf.Point(x, y) * page.derotation_matrix
        kind, reason, text = self._under(page, model, p.x, p.y)
        self.log("info" if kind in ("empty", "shape", "text") else "warn",
                 f"Щелчок в точке {x:.0f}, {y:.0f}" + (f", «{short(text)}»" if text else "") + f". {reason}", page=pno)
        return {"kind": kind, "reason": reason}

    def _under(self, page, model, x, y):
        for o in reversed(model.objects):
            dx, dy = o.d
            if o.u0 - 1 <= x * dx + y * dy <= o.u1 + 1 and o.top - 1 <= y * dx - x * dy <= o.bottom + 1:
                return (o.lock, o.reason, o.text) if o.lock else ("text", "Эта надпись меняется.", o.text)
        for rect, kind, reason, _ in reversed(model.extras):
            if inside(rect, x, y):
                return kind, reason, ""
        image = any(inside(r, x, y) for r in model.images)
        ghost = next((k for r, k in model.ghosts if inside(r, x, y, 1)), None)
        if ghost:
            ghost = "scan" if ghost == "hidden" and image else ghost
            return ghost, WHY[ghost], ""
        shapes = model.shapes
        drawn = [r for kind, r in page.get_bboxlog() if kind in ("fill-path", "stroke-path", "fill-shade")]
        if shapes is None:  # большой рисунок: судим по размеру фигур
            shapes = [r for r in drawn if 2 < r[3] - r[1] < 80 and r[2] - r[0] < 120]
        kind = "curves" if any(inside(r, x, y, 2) for r in shapes) else "image" if image else "shape" if any(inside(r, x, y) for r in drawn) else "empty"
        return kind, WHY[kind], ""

    def info(self):
        pages = []
        for i, page in enumerate(self.doc):
            pages.append({"w": page.rect.width, "h": page.rect.height, "rev": self.revs[i]})
        return {"name": self.name, "pages": pages, "signed": self.signed, **self.state()}

    def state(self):
        return {"canUndo": self.pos > 0, "canRedo": self.pos < len(self.history) - 1, "dirty": self.pos != self.saved_pos}

    def describe(self, pno):
        """Модель страницы для интерфейса."""
        model, page = self.model(pno), self.doc[pno]
        self._report(pno, model)
        rot = page.rotation_matrix
        out = []
        for o in model.objects:
            dx, dy = o.d
            m = pymupdf.Matrix(dx, dy, -dy, dx, 0, 0) * rot
            runs: list[list] = []
            for c, s, _ in o.flat:
                if runs and runs[-1][1] == s:
                    runs[-1][0] += c
                else:
                    runs.append([c, s])
            out.append({"id": o.id, "m": [round(x, 5) for x in m], "box": [round(x, 2) for x in (o.u0, o.top, o.u1, o.bottom)],
                        "lines": [[round(l.u0, 2), round(l.v, 2), round(l.u1, 2)] for l in o.lines],
                        "left": round(o.left, 2), "size": round(o.size, 2), "leading": round(o.leading, 2), "align": o.align,
                        "style": o.style, "runs": runs, "room": round(free_space(o, model)[1], 2),
                        "lock": o.reason, "note": UNREADABLE if "\ufffd" in o.text else ""})
        scan = all(o.lock == "covered" for o in model.objects)  # в том числе когда надписей нет совсем
        note = "" if not scan else "На этой странице скан с распознанным текстом: видна картинка, менять в ней нечего." if (
            model.objects or model.hidden and model.images) else "На этой странице нет текста: это картинка или скан, править нечего."
        return {"page": pno, "rev": self.revs[pno], "epoch": self.epoch, "objects": out, "scan": scan, "scanNote": note,
                "styles": [self._css(pno, s) for s in model.styles]}

    def _css(self, pno, st: Style):
        face = FONTS.similar(st.font, st.bold, st.italic, st.serif, st.mono)
        return {"fonts": self._same_name(pno, st.font), "family": face.family if face else "Arial",
                "generic": "monospace" if st.mono else "serif" if st.serif else "sans-serif",
                "bold": bool(face and face.bold), "italic": bool(face and face.italic), "size": round(st.size, 2),
                "color": "rgb({} {} {} / {})".format(*(round(c * 255) for c in st.color), round(st.alpha, 2)),
                "spacing": round(st.spacing * st.size, 3), "rise": round(st.rise * st.size, 2), "name": pretty(st.font)}

    def render(self, pno, scale, hide=None) -> bytes:
        page, doc = self.doc[pno], None
        area = page.rect.width * page.rect.height * scale * scale
        scale *= min(1, math.sqrt(24e6 / area))
        if hide is not None:
            o = self._object(pno, hide)
            doc = pymupdf.open()
            doc.insert_pdf(self.doc, from_page=pno, to_page=pno)
            page = doc[0]
            self._erase(page, [c for l in o.lines for c in l.chars + l.junk], self.model(pno).stroked)
            page = doc[0]
        data = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).tobytes("png")
        if doc:
            doc.close()
        return data

    def webfont(self, xref):
        return self._face(xref).webfont(self.doc)

    def _object(self, pno, oid) -> TextObject:
        objects = self.model(pno).objects
        if not 0 <= oid < len(objects):
            raise EditError("Страница изменилась, выберите надпись ещё раз.")
        return objects[oid]

    # --- шрифты

    def _face(self, xref) -> PdfFace:
        if xref not in self.faces:
            self.faces[xref] = PdfFace(self.doc, xref, "")
        return self.faces[xref]

    def _same_name(self, pno, name) -> list[int]:
        want = clean_name(name)[:28]
        return [f[0] for f in self.doc[pno].get_fonts(full=True) if f[0] and clean_name(f[3])[:28] == want]

    def _embed(self, sysface: SysFace, chars: set) -> PdfFace:
        for face in self.embedded.get(sysface.key, []):
            if all(face.get(c) for c in chars):
                return face
        want = "".join(sorted({c for c in BASIC if sysface.has(c)} | chars))
        page = self.doc[0]
        name = f"PEn{self.doc.xref_length()}"
        xref = page.insert_font(fontname=name, fontbuffer=sysface.subset(want))
        base = "PDFEDT+" + (sysface.ps or sysface.full).replace(" ", "")
        doc = self.doc
        doc.xref_set_key(xref, "BaseFont", "/" + base)
        kid = int(re.search(r"(\d+) 0 R", doc.xref_get_key(xref, "DescendantFonts")[1]).group(1))
        if doc.xref_object(kid).lstrip().startswith("["):
            kid = int(re.search(r"(\d+) 0 R", doc.xref_object(kid)).group(1))
        doc.xref_set_key(kid, "BaseFont", "/" + base)
        kind, ref = doc.xref_get_key(kid, "FontDescriptor")
        if kind == "xref":
            doc.xref_set_key(int(ref.split()[0]), "FontName", "/" + base)
        face = self._face(xref)
        self.embedded.setdefault(sysface.key, []).append(face)
        return face

    def glyphs_for(self, pno, st: Style, chars: set, force_system=False) -> Glyphs:
        """Решает, каким шрифтом печатать: родным из PDF, таким же системным или похожим."""
        table: dict = {}
        native = [] if force_system else [self._face(x) for x in self._same_name(pno, st.font)]
        for c in chars:
            for face in native:
                hit = face.get(c)
                if hit:
                    table[c] = (face, hit[0], hit[1])
                    break
        missing = {c for c in chars if c not in table}
        self.trace.append(f"Шрифт «{pretty(st.font)}»: " + (
            "печатаю системным, родной не подошёл" if force_system else "в PDF не найден" if not native else
            "все буквы есть в самом PDF" if missing <= {" "} else f"в PDF нет букв «{''.join(sorted(missing - {' '}))}»"))
        if missing <= {" "}:
            for c in missing:  # пробела в шрифте нет: просто сдвигаемся
                table[c] = (next(iter(table.values()))[0] if table else self._face(0), None, 0.26)
            return Glyphs(table)

        main = FONTS.similar(st.font, st.bold, st.italic, st.serif, st.mono)
        if main is None:
            raise EditError("Не нашёл в браузере ни одного шрифта.")
        exact = main is FONTS.exact(st.font)
        self.trace[-1] += f", беру {'такой же' if exact else 'похожий'} из доступных шрифтов: {main.full}"
        solid = {c for c in missing if main.has(c)}
        replaced = ""
        if not exact and any(c.isalnum() for c in solid):
            # Сохраняем родные глифы и начертание, дополняем только недостающие.
            replaced = main.full
        if solid:
            face = self._embed(main, solid)
            for c in solid:
                hit = face.get(c)
                if hit:
                    table[c] = (face, hit[0], hit[1])
        for c in [c for c in chars if c not in table]:
            other = FONTS.covering(c, main.bold, main.italic)
            hit = other and self._embed(other, {c}).get(c)
            if not hit:
                raise EditError(f"Ни в одном доступном шрифте нет символа «{c}» (U+{ord(c):04X}). Добавьте нужный шрифт или уберите символ.")
            self.trace.append(f"Символ «{c}» взят из шрифта {other.full}")
            table[c] = (self._embed(other, {c}), hit[0], hit[1])
        return Glyphs(table, replaced)

    # --- правка

    @staticmethod
    def _erase(page, chars, stroked):
        """Вырезает буквы и возвращает те, которых на странице не нашлось, хотя раньше они были."""
        if stroked:
            protect_strokes(page)
            page = page.parent[page.number]
        ta, tb, tc, td, te, tf = page_matrix(page)
        spots, gone = PointIndex(), PointIndex()
        for ch in chars:
            spots.add(ch.x, ch.y)

        def match(a, b, c, d, e, f, width):
            x, y = e * ta + f * tc + te, e * tb + f * td + tf
            hit = spots.find(x, y) is not None
            if hit:
                gone.add(x, y)
            return hit

        filter_text(page, match, update=True)
        return [ch for ch in chars if ch.own and ch.c != " " and not gone.find(ch.x, ch.y)]

    def _draw(self, page, model, plan):
        T = ~page_matrix(page)
        dx, dy = plan.obj.d
        out = []
        for s, face, u, v, glyphs, k in plan.ops:
            st = model.styles[s]
            v += st.rise * st.size * k
            p = pymupdf.Point(u * dx - v * dy, u * dy + v * dx) * T
            ax = pymupdf.Point(dx, dy) * pymupdf.Matrix(T.a, T.b, T.c, T.d, 0, 0)
            n = math.hypot(ax.x, ax.y)
            cx, cy = ax.x / n, ax.y / n
            size = st.size * k * n / 1.0
            row, hexes = [], ""
            for code, em, step in glyphs:
                hexes += code or ""
                adj = -(step / (st.size * k * st.hscale) - (em if code else 0)) * 1000
                if abs(adj) > 0.4:
                    row.append((f"<{hexes}>" if hexes else "") + f"{adj:.1f}")
                    hexes = ""
            if hexes:
                row.append(f"<{hexes}>")
            if not any("<" in r for r in row):
                continue
            add_resource(self.doc, page.xref, "Font", f"PEx{face.xref}", f"{face.xref} 0 R")
            rgb = "{:.4g} {:.4g} {:.4g}".format(*st.color)
            tm = (st.hscale * cx, st.hscale * cy, st.skew * cx - st.flip * cy, st.skew * cy + st.flip * cx, p.x, p.y)
            gs = ""
            if st.alpha < 0.999:
                gs = f"PEa{round(st.alpha * 255)}"
                add_resource(self.doc, page.xref, "ExtGState", gs, f"<</ca {st.alpha:.3f}/CA {st.alpha:.3f}>>")
                gs = f"/{gs} gs "
            pen = ""
            if st.pen:
                edge = " ".join(f"{x:.4g}" for x in (st.pen if len(st.pen) == 3 else st.color))
                pen = f"{edge} RG {size * st.stroke:.3f} w {1 if st.hollow else 2} Tr "
            out.append(f"q {gs}{rgb} rg BT {pen}/PEx{face.xref} {size:.4f} Tf " + " ".join(f"{x:.5f}" for x in tm)
                       + f" Tm [{' '.join(row)}] TJ ET Q")
        if out:
            page.wrap_contents()
            pymupdf.TOOLS._insert_contents(page, ("\n" + "\n".join(out) + "\n").encode(), 1)

    def _apply(self, pno, edits, force_system=False):
        """Возвращает планы, ненапечатавшиеся новые буквы и неисчезнувшие старые."""
        model = self.model(pno)
        page = self.doc[pno]
        plans = [make_plan(model, self._object(pno, e["id"]), e["runs"],
                           lambda st, chars: self.glyphs_for(pno, st, chars, force_system), e.get("align"), e.get("size"))
                 for e in edits]
        for e, plan in zip(edits, plans):
            if not plan.remove and not plan.ops and _requested_text(e["runs"]) != plan.obj.text:
                raise EditError("Не удалось применить замену. Документ не изменён.")
        chars = [c for plan in plans for c in plan.remove]
        missed = self._erase(page, chars, model.stroked) if chars else []
        for plan in plans:
            self._draw(self.doc[pno], model, plan)
        self.models.pop(pno, None)
        bad, left = self._mismatch(pno, plans)
        self.trace.append(f"Вырезано букв: {sum(c.c != ' ' for c in chars) - len(missed)}, напечатано: {sum(len(p.expect) for p in plans)}")
        return plans, bad, list({(c.x, c.y): c for c in missed + left}.values())

    def _mismatch(self, pno, plans):
        """Читает страницу заново: каких новых букв на месте нет и какие старые остались."""
        seen: dict = {}
        for line in read_lines(self.doc[pno]):
            if line.get("wmode"):
                continue
            for span in line["spans"]:
                for ch in span["chars"]:
                    seen.setdefault((round(ch["origin"][0]), round(ch["origin"][1])), []).append(ch)

        def near(x, y, r):
            return [ch["c"] for i in (-1, 0, 1) for j in (-1, 0, 1) for ch in seen.get((round(x) + i, round(y) + j), ())
                    if abs(ch["origin"][0] - x) < r and abs(ch["origin"][1] - y) < r]

        rect = pymupdf.Rect(self.doc[pno].rect) * self.doc[pno].derotation_matrix
        bad, left = [], []
        for plan in plans:
            dx, dy = plan.obj.d
            typed = PointIndex(1.0)
            for c, u, v in plan.expect:
                x, y = u * dx - v * dy, u * dy + v * dx
                typed.add(x, y)
                if not (rect.x0 < x < rect.x1 and rect.y0 < y < rect.y1):
                    continue  # за краем страницы: текст там и не должен читаться
                got = near(x, y, 0.6)
                if not any(n == c or {n, c} <= set("-\u00ad\u2010\u2011") for n in got):
                    bad.append((c, x, y, "".join(got)))
            left += [ch for ch in plan.remove if ch.own and ch.c != " " and not typed.find(ch.x, ch.y) and ch.c in near(ch.x, ch.y, 0.1)]
        return bad, left

    def edit(self, pno, edits):
        """Правит надписи одной страницы. Неудачная правка документ не меняет."""
        notices = self._edit_page(pno, edits)
        if notices is None:
            return []
        self._commit([pno])
        return notices

    def _edit_page(self, pno, edits):
        self.trace, began, what = [], time.time(), "Правка"
        try:
            names = []
            for e in edits:
                o = self._object(pno, e["id"])
                names.append(f"«{short(o.text)}» → «{short(''.join(t for t, _ in e['runs']))}»")
                what = "; ".join(names[:5]) + (f" и ещё {len(names) - 5}" if len(names) > 5 else "")
                if o.lock:
                    raise EditError(o.reason)
            plans, bad, left = self._apply(pno, edits)
            if bad and not left:  # родной шрифт подвёл: печатаем системным
                self._note_bad(bad)
                self._rollback()
                plans, bad, left = self._apply(pno, edits, force_system=True)
            if left:
                self.trace.append("Остались на странице: " + ", ".join(f"«{c.c}» ({c.x:.0f}, {c.y:.0f})" for c in left[:12]))
                raise EditError("Старые буквы не удалось вырезать, новый текст лёг бы поверх них. Документ не изменён.")
            if bad:
                self._note_bad(bad)
                raise EditError("Не получилось надёжно вписать этот текст. Документ не изменён.")
        except EditError as err:
            self._rollback()
            err.logged = True
            self.log("error", f"{what}: не изменено. {err}", self.trace, pno)
            raise
        except Exception as err:
            self._rollback()
            self.log("error", f"{what}: не изменено, сбой {type(err).__name__}: {err}",
                     self.trace + traceback.format_exc().strip().splitlines()[-6:], pno)
            fail = EditError(f"Правка не удалась, документ не изменён ({type(err).__name__}).")
            fail.logged = True
            raise fail from err
        if not any(p.remove or p.ops for p in plans):
            self.log("info", "Правка без изменений.", page=pno)
            return None
        notices = list(dict.fromkeys(n for p in plans for n in p.notices))
        self.log("ok", f"{what}: изменено.", list(dict.fromkeys(self.trace)) + notices + [f"Заняло {time.time() - began:.2f} с"], pno)
        return notices

    def _note_bad(self, bad):
        self.trace.append("Напечатались неверно: " + ", ".join(
            f"«{c}» ({x:.0f}, {y:.0f}), читается {f'«{got}»' if got else 'пусто'}" for c, x, y, got in bad[:12]))

    def _rollback(self):
        self._open(self.history[self.pos][0])

    def _commit(self, pages):
        data = self.doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP)
        del self.history[self.pos + 1:]
        if self.saved_pos > self.pos:
            self.saved_pos = -1
        self.history.append((data, pages))
        self.pos += 1
        for p in pages:
            self.revs[p] += 1
        while len(self.history) > 2 and sum(len(h[0]) for h in self.history) > HISTORY_LIMIT:
            self.history.pop(0)
            self.pos -= 1
            self.saved_pos = max(self.saved_pos - 1, -1)

    def step(self, delta):
        """Отмена (-1) и повтор (+1)."""
        target = self.pos + delta
        if not 0 <= target < len(self.history):
            return []
        pages = self.history[max(self.pos, target)][1]
        self.pos = target
        self._rollback()
        self.log("info", ("Отмена" if delta < 0 else "Повтор") + " правки на стр. " + ", ".join(str(p + 1) for p in pages))
        for p in pages:
            self.revs[p] += 1
        return pages

    def replace_all(self, find, repl, case=False, dry=False):
        find = re.sub(r"\s+", " ", find)
        repl = repl.translate(_TEXT_MAP)
        if not find.strip():
            raise EditError("Введите, что искать.")
        pattern = re.compile(re.escape(find), 0 if case else re.I)
        total, locked, pages, notices = 0, 0, [], []
        start = self.history[self.pos][0]
        for pno in range(len(self.doc)):
            page = self.doc[pno]
            quick = page.get_text(flags=TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT) + page.get_text(flags=TEXT_FLAGS)
            quick = re.sub(r"[\s\u00ad]+", "", quick).lower()
            if re.sub(r"[\s\u00ad]+", "", find).lower() not in quick:
                continue
            edits, page_count = [], 0
            for o in self.model(pno).objects:
                hits = [m for m in pattern.finditer(o.text) if dry or m.group() != repl]
                if not hits:
                    continue
                if o.lock:
                    locked += len(hits)
                    if not dry:
                        self.log("warn", f"Замена пропустила «{short(o.text)}». {o.reason}", page=pno)
                    continue
                if dry:
                    total += len(hits)
                    continue
                runs, at = [], 0
                for m in hits:
                    runs += [(c, s) for c, s, _ in o.flat[at:m.start()]]
                    old = [(c, s) for c, s, _ in o.flat[m.start():m.end()]]
                    runs += _inherit_styles(old, [(c, old[0][1]) for c in repl])
                    at = m.end()
                runs += [(c, s) for c, s, _ in o.flat[at:]]
                if _requested_text(runs) != o.text:
                    edits.append({"id": o.id, "runs": runs})
                    page_count += len(hits)
            if edits:
                try:
                    result = self._edit_page(pno, edits)
                    if result is None:
                        continue
                    notices += result
                    total += page_count
                except EditError:
                    self.history[self.pos] = (start, self.history[self.pos][1])
                    self._open(start)
                    raise
                # Промежуточное состояние, чтобы сбой на следующей странице не потерял эту.
                self.history[self.pos] = (self.doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_KEEP), self.history[self.pos][1])
                pages.append(pno)
        if pages:
            self.history[self.pos] = (start, self.history[self.pos][1])
            self._commit(pages)
        if not dry:
            self.log("ok" if total else "warn", f"Замена «{short(find)}» → «{short(repl)}»: заменено {total}, пропущено {locked}.")
            if locked:
                notices.append(f"Пропущено: {locked}. Эти места менять нельзя, причины в журнале.")
        return {"count": total, "locked": locked, "pages": pages, "notices": list(dict.fromkeys(notices))}

    def export(self) -> bytes:
        return self.doc.tobytes(garbage=3, deflate=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
