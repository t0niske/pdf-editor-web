"""Журнал: что редактор сделал с каждой надписью и почему не сделал. Пишется в папку logs и в панель «Журнал»."""
from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path

LABEL = {"info": "", "ok": "ГОТОВО ", "warn": "ВНИМАНИЕ ", "error": "ОШИБКА "}
KEEP = 30  # сколько последних файлов хранить


def short(text, n=60):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


class Journal:
    def __init__(self):
        self.entries: deque = deque(maxlen=3000)
        self.path: Path | None = None
        self.count = 0
        self.lock = threading.Lock()

    def open(self, folder: Path):
        """С этого момента записи идут и в файл. У каждого запуска файл свой."""
        try:
            folder.mkdir(exist_ok=True)
            for old in sorted(folder.glob("????-??-?? ??-??-??*.log"))[:-KEEP + 1]:
                old.unlink(missing_ok=True)
            path = folder / time.strftime("%Y-%m-%d %H-%M-%S.log")
            path.open("a", encoding="utf-8").close()
            self.path = path
        except OSError:
            self.path = None  # папка только для чтения: останется журнал в окне

    def add(self, level: str, text: str, details=(), doc=None, page: int | None = None):
        """doc — документ, к которому относится запись; page — номер страницы с нуля."""
        with self.lock:
            self.count += 1
            entry = {"n": self.count, "time": time.strftime("%H:%M:%S"), "level": level, "text": text,
                     "details": [str(d) for d in details], "page": None if page is None else page + 1}
            self.entries.append((doc.no if doc else None, entry))
            if self.path:
                where = (f"«{doc.name}» " if doc else "") + (f"стр. {page + 1}: " if page is not None else "")
                try:
                    with self.path.open("a", encoding="utf-8") as f:
                        f.write(f"{entry['time']} {LABEL[level]}{where}{text}\n" + "".join(f"         {d}\n" for d in entry["details"]))
                except OSError:
                    pass

    def of(self, doc):
        with self.lock:
            return [e for no, e in self.entries if no == doc.no]


JOURNAL = Journal()
