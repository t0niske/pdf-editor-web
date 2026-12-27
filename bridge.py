"""Точки входа для Web Worker. Все документы живут только в памяти этой вкладки."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from engine import Document, EditError, PasswordNeeded, FONTS
from journal import JOURNAL, short
from fontbook import _read_faces

documents = {}
FONTS.load()


def route(path, body, payload):
    if path == "open":
        doc = Document(bytes(payload.to_py()), body["name"], body["password"])
        key = str(doc.no)
        info = doc.info()
        documents[key] = doc
        return {"id": key, **info}
    if path == "addfont":
        # Пользовательские имена не используются как пути.
        file = Path("/fonts") / f"custom-{len(list(Path('/fonts').glob('custom-*')))}.ttf"
        file.write_bytes(bytes(payload.to_py()))
        faces = _read_faces(file)
        if not faces:
            file.unlink()
            raise EditError("Нужен статический шрифт TTF или OTF.")
        FONTS.reload()
        return {"family": faces[0][2], "bold": faces[0][6], "italic": faces[0][7]}

    url = urlsplit(path)
    _, key, action, *args = url.path.split("/")
    doc = documents.get(key)
    if not doc:
        raise EditError("Файл уже закрыт.")
    if action == "close":
        documents.pop(key).doc.close()
        JOURNAL.entries = type(JOURNAL.entries)(
            ((no, e) for no, e in JOURNAL.entries if no != doc.no), maxlen=JOURNAL.entries.maxlen)
        return {}
    if action == "page":
        return doc.describe(int(args[0]))
    if action == "image":
        query = parse_qs(url.query)
        hide = int(query["hide"][0]) if "hide" in query else None
        return doc.render(int(args[0]), float(query["scale"][0]), hide)
    if action == "font":
        return doc.webfont(int(args[0])) or b""
    if action == "file":
        return doc.export()
    if action == "why":
        return doc.why(int(args[0]), body["x"], body["y"])
    if action == "log":
        return {"entries": JOURNAL.of(doc), "file": "Журнал хранится в памяти до закрытия файла."}
    if action == "note":
        doc.log(body["level"], short(body["text"], 400), page=body.get("page"))
        return {}
    result = {"notices": []}
    if action == "edit":
        p = body["page"]
        result.update(pages=[p], notices=doc.edit(p, [body]))
    elif action == "replace":
        result = doc.replace_all(body["find"], body.get("replace", ""), body["case"], body.get("dry", False))
    elif action in ("undo", "redo"):
        result["pages"] = doc.step(-1 if action == "undo" else 1)
    elif action == "saved":
        doc.saved_pos = doc.pos
    else:
        raise EditError("Неизвестное действие.")
    return {**result, "revs": doc.revs, **doc.state()}


def dispatch(path, message, payload):
    try:
        result = route(path, json.loads(message), payload)
    except PasswordNeeded:
        result = {"password": True}
    except EditError as err:
        result = {"error": str(err)}
    return result if isinstance(result, bytes) else json.dumps(result, ensure_ascii=False)
