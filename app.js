"use strict";
const $ = (s) => document.querySelector(s);
const PT = 96 / 72; // пикселей в пункте при масштабе 100%
let doc = null;     // { id, name, pages: [{ w, h, rev, el, img, layer, model }] }
let zoom = 1;       // пикселей на пункт
let edit = null;    // открытое поле ввода
let busy = false;

let toastTimer;
function toast(lines) {
  lines = [].concat(lines).filter(Boolean);
  if (!lines.length) return;
  $("#toast").replaceChildren(...lines.map((t) => Object.assign(document.createElement("p"), { textContent: t })));
  $("#toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("#toast").hidden = true), 5000 + 2000 * lines.length);
}

async function guard(work) {
  if (busy) return;
  busy = true;
  document.body.classList.add("busy");
  try { return await work(); } catch (e) {
    toast(e.message);
    note("error", `Сбой в окне: ${e.message}`);
  } finally {
    busy = false;
    document.body.classList.remove("busy");
    journal();
  }
}

// ---------- журнал

function note(level, text, page) {
  if (doc) api(`doc/${doc.id}/note`, { level, text, page: page?.n }).then(journal).catch(() => {});
}

let entries = [];
async function journal() {
  if (!doc || $("#journal").hidden) return;
  try {
    const r = await api(`doc/${doc.id}/log`);
    entries = r.entries;
    $("#log-file").textContent = r.file;
  } catch (e) {
    entries = [];
    $("#log-file").textContent = e.message;
  }
  drawJournal();
}

const LEVELS = { info: "", ok: "Готово", warn: "Внимание", error: "Ошибка" };
function drawJournal() {
  const make = (tag, text, cls = "") => Object.assign(document.createElement(tag), { textContent: text, className: cls });
  const list = $("#log-list"), bad = $("#log-bad").checked;
  const shown = entries.filter((e) => !bad || e.level === "warn" || e.level === "error");
  list.replaceChildren(...shown.reverse().map((e) => {
    const li = make("li", "", e.level), head = make("small", `${e.time}${e.page ? ` · стр. ${e.page}` : ""}${LEVELS[e.level] ? " · " : ""}`);
    if (LEVELS[e.level]) head.append(make("b", LEVELS[e.level]));
    li.append(head, e.text);
    if (e.details.length) { const ul = make("ul", ""); ul.append(...e.details.map((d) => make("li", d))); ul.querySelectorAll("li").forEach((x) => (x.style.cssText = "padding:0;border:0")); li.append(ul); }
    return li;
  }));
  if (!shown.length) list.append(make("li", bad ? "Проблем нет." : "Записей пока нет."));
}

let wide = null; // масштаб до открытия журнала, если из-за него страницу пришлось сузить
function toggleJournal(on) {
  $("#journal").hidden = !on;
  $("#log").setAttribute("aria-expanded", on);
  const fits = Math.max(...doc.pages.map((p) => p.w)) * zoom <= $("#view").clientWidth - 24;
  if (on && !fits) { const was = zoom; fitWidth(); wide = { was, now: zoom }; }
  else if (!on && wide) { if (zoom === wide.now) setZoom(wide.was); wide = null; }
  if (on) journal();
  placeTools();
}

async function copyJournal(download = false) {
  const text = [doc.name, ...entries.map((e) => [`${e.time} ${LEVELS[e.level]}${e.page ? ` стр. ${e.page}:` : ""} ${e.text}`.replace(/  +/g, " "), ...e.details.map((d) => "    " + d)].join("\n"))].join("\n");
  if (download) {
    const link = Object.assign(document.createElement("a"), {download: "Журнал PDF.txt",
      href: URL.createObjectURL(new Blob([text], {type:"text/plain;charset=utf-8"}))});
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    return;
  }
  try { await navigator.clipboard.writeText(text); toast("Журнал скопирован."); }
  catch { toast("Браузер не дал скопировать. Нажмите «Скачать»."); }
}

// Щёлкнули туда, где ничего не редактируется: спрашиваем у движка, что там лежит.
async function why(page, at) {
  const box = page.el.getBoundingClientRect();
  try {
    const r = await api(`doc/${doc.id}/why/${page.n}`, { x: (at.x - box.left) / zoom, y: (at.y - box.top) / zoom });
    if (!["empty", "shape", "text"].includes(r.kind)) toast(r.reason);
  } catch { /* причина не критична */ }
  journal();
}

function ask(text, yes, password) {
  const d = $("#ask");
  $("#ask-text").textContent = text;
  $("#ask-yes").textContent = yes;
  $("#pass").hidden = !password;
  $("#pass").value = "";
  d.returnValue = "no";
  d.showModal();
  if (password) $("#pass").focus();
  return new Promise((ok) => d.addEventListener("close", () => ok(d.returnValue === "yes" ? (password ? $("#pass").value : true) : null), { once: true }));
}

// ---------- открытие и страницы

async function openFile(file) {
  if (!file || busy) return;
  if (edit) await commit();
  if (edit) return;
  if (doc?.dirty && !(await ask("В текущем документе есть несохранённые правки. Открыть другой файл без сохранения?", "Открыть"))) return;
  $("#open2").disabled = true;
  await guard(async () => {
    let password = "", text = "Файл защищён паролем. Введите пароль, чтобы открыть его.";
    for (;;) {
      try {
        const info = await api("open", {name: file.name, password}, file);
        if (doc) api(`doc/${doc.id}/close`, {}).catch(() => {});
        show(info);
        return;
      } catch (e) {
        if (!e.password) throw e;
        password = await ask(text, "Открыть", true);
        if (password === null) return;
        text = "Пароль не подошёл. Попробуйте ещё раз.";
      }
    }
  });
  $("#open2").disabled = false;
  $("#pass").value = "";
}

const watcher = new IntersectionObserver((entries) => {
  for (const e of entries) {
    const page = doc?.pages[+e.target.dataset.n];
    if (!page || page.el !== e.target) continue;
    page.near = e.isIntersecting;
    if (page.near) load(page);
    else if (page !== edit?.page) releasePage(page);
  }
}, { root: $("#view"), rootMargin: "900px 0px" });

function show(info) {
  closeField();
  watcher.disconnect();
  doc?.pages.forEach(page => releasePage(page));
  doc = info;
  for (const face of document.fonts) if (face.family.startsWith("pe-")) document.fonts.delete(face);
  fonts.clear();
  entries = [];
  $("#log-list").replaceChildren();
  $("#replace").hidden = true;
  $("#what").value = $("#with").value = "";
  document.title = info.name + " — PDF-редактор";
  document.body.classList.remove("empty");
  $("#name").textContent = $("#name").title = info.name;
  $("#pages").replaceChildren(...doc.pages.map((p, n) => {
    p.n = n;
    p.el = Object.assign(document.createElement("div"), { className: "page" });
    p.el.dataset.n = n;
    p.img = Object.assign(new Image(), { alt: `Страница ${n + 1}`, draggable: false });
    p.layer = Object.assign(document.createElement("div"), { className: "layer" });
    p.el.append(p.img, p.layer);
    return p.el;
  }));
  fitWidth();
  $("#view").scrollTop = 0;
  doc.pages.forEach((p) => watcher.observe(p.el));
  state(info);
  journal();
  if (info.signed) toast("Документ подписан электронной подписью. После правки текста подпись станет недействительной.");
}

function state(s) {
  Object.assign(doc, { canUndo: s.canUndo, canRedo: s.canRedo, dirty: s.dirty });
  $("#undo").disabled = !s.canUndo;
  $("#redo").disabled = !s.canRedo;
  $("#name").textContent = doc.name + (s.dirty ? " · есть несохранённые правки" : "");
}

function imageURL(page, hide) {
  const scale = Math.min(zoom * (window.devicePixelRatio || 1), 8).toFixed(3);
  return `doc/${doc.id}/image/${page.n}?scale=${scale}&rev=${page.rev}` + (hide === undefined ? "" : `&hide=${hide}`);
}

async function preload(key) {
  const bytes = await api(key);
  const url = URL.createObjectURL(new Blob([bytes], {type:"image/png"}));
  const img = new Image();
  img.src = url;
  try { await img.decode(); }
  catch { URL.revokeObjectURL(url); throw new Error("Не удалось показать страницу."); }
  return {url, key};
}

function releasePage(page) {
  if (page.url) URL.revokeObjectURL(page.url);
  page.img.removeAttribute("src");
  page.url = page.shown = null;
}

function display(page, image) {
  if (page.url) URL.revokeObjectURL(page.url);
  page.shown = image.key;
  page.img.src = page.url = image.url;
}

async function load(page) {
  const url = imageURL(page, edit?.page === page ? edit.o.id : undefined);
  const id = doc.id;
  if (page.shown !== url) {
    page.shown = url;
    preload(url).then(image => {
      if (page.shown === image.key) display(page, image);
      else URL.revokeObjectURL(image.url);
    }).catch(e => { if (page.shown === url) { page.shown = null; toast(e.message); } });
  }
  if (page.model?.rev !== page.rev) {
    try {
      const model = await api(`doc/${id}/page/${page.n}`);
      if (doc.id === id && model.rev === page.rev) { page.model = model; drawItems(page); journal(); }
    } catch (e) { toast(e.message); }
  }
}

function drawItems(page) {
  const { objects, scan, scanNote } = page.model;
  page.layer.replaceChildren(...objects.map((o) => {
    const el = document.createElement("div");
    const [x0, y0, x1, y1] = o.box;
    el.className = o.lock ? "item locked" : "item";
    el.title = o.lock || "";
    el.tabIndex = 0;
    el.setAttribute("role", "button");
    el.setAttribute("aria-label", (o.lock ? "Не меняется: " : "Изменить: ") + o.runs.map((r) => r[0]).join(""));
    el.dataset.id = o.id;
    el.style.cssText = `transform:matrix(${o.m}) translate(${x0}px,${y0}px);width:${Math.max(x1 - x0, 3)}px;height:${y1 - y0}px`;
    return el;
  }));
  page.el.querySelector(".scan")?.remove();
  page.el.classList.toggle("has-note", scan);
  if (scan) page.el.append(Object.assign(document.createElement("div"), { className: "scan", textContent: scanNote || "На этой странице нет текста: это картинка или скан, править нечего." }));
}

async function refresh(pages, revs) {
  doc.pages.forEach((p, i) => (p.rev = revs[i]));
  await Promise.all(pages.map(async (n) => {
    const page = doc.pages[n];
    if (!page.near) return;
    const url = imageURL(page);
    const [model, image] = await Promise.all([api(`doc/${doc.id}/page/${n}`), preload(url)]);
    display(page, image);
    page.model = model;
    if (edit?.page === page) closeField();
    drawItems(page);
  }));
}

// ---------- масштаб

function setZoom(z, anchor) {
  const view = $("#view");
  const old = zoom;
  zoom = Math.min(Math.max(z, 0.2 * PT), 6 * PT);
  const box = view.getBoundingClientRect();
  const ax = anchor ? anchor.x - box.left : box.width / 2, ay = anchor ? anchor.y - box.top : box.height / 2;
  const k = zoom / old, sx = view.scrollLeft, sy = view.scrollTop;
  for (const p of doc.pages) {
    p.el.style.width = p.w * zoom + "px";
    p.el.style.height = p.h * zoom + "px";
    p.layer.style.transform = `scale(${zoom})`;
    p.layer.style.setProperty("--z", zoom);
  }
  view.scrollLeft = (sx + ax) * k - ax;
  view.scrollTop = (sy + ay) * k - ay;
  $("#fit").textContent = Math.round((zoom / PT) * 100) + "%";
  clearTimeout(setZoom.timer);
  setZoom.timer = setTimeout(() => doc.pages.filter((p) => p.near).forEach(load), 180);
  if (edit) layoutField();
}

function fitWidth() {
  const widest = Math.max(...doc.pages.map((p) => p.w));
  setZoom(Math.min(($("#view").clientWidth - 64) / widest, 1.5 * PT));
}

// ---------- поле ввода поверх страницы

const fonts = new Map();
function loadFont(xref, epoch) {
  const name = `pe-${epoch}-${xref}`;
  if (!fonts.has(doc.id + name)) {
    fonts.set(doc.id + name, api(`doc/${doc.id}/font/${xref}`).then(async bytes => {
      if (bytes.byteLength) document.fonts.add(await new FontFace(name, bytes).load());
    }).catch(() => {}));
  }
  return fonts.get(doc.id + name);
}

function css(style, epoch, k) {
  const family = [...style.fonts.map((x) => `"pe-${epoch}-${x}"`), `"${style.family}"`, style.generic].join(",");
  return { fontFamily: family, fontWeight: style.bold ? 700 : 400, fontStyle: style.italic ? "italic" : "normal", color: style.color,
    fontSize: style.size * k + "px", letterSpacing: style.spacing * k + "px" };
}

// Расстояние от верха строки до линии, на которой стоят буквы. Меряем в том же размере,
// в каком рисуем: Chrome округляет высоту шрифта до целых пикселей.
function baseline(look, lineHeight) {
  const box = document.createElement("div"), dot = document.createElement("span");
  box.className = "field";
  Object.assign(box.style, look, { visibility: "hidden", whiteSpace: "pre", left: 0, top: 0, lineHeight: lineHeight + "px" });
  dot.style.cssText = "display:inline-block;width:1px;height:0";
  box.append("Ag", dot);
  document.body.append(box);
  const y = dot.getBoundingClientRect().bottom - box.getBoundingClientRect().top;
  box.remove();
  return y;
}

async function openField(page, id, point) {
  const model = page.model, o = model?.objects[id];
  if (!o || o.lock || edit) return;
  await guard(async () => {
    const used = new Set(o.runs.flatMap((r) => model.styles[r[1]].fonts));
    const [clean] = await Promise.all([preload(imageURL(page, id)), ...[...used].map((x) => loadFont(x, model.epoch))]);
    display(page, clean); // страница без этой надписи
    const wrap = Object.assign(document.createElement("div"), { className: "wrap" });
    const field = Object.assign(document.createElement("div"), { className: "field", spellcheck: false });
    field.setAttribute("role", "textbox");
    field.setAttribute("aria-multiline", "true");
    field.setAttribute("aria-label", "Текст надписи");
    try { field.contentEditable = "plaintext-only"; } catch { field.contentEditable = "true"; }
    for (const [text, s] of o.runs) {
      const span = document.createElement("span");
      span.dataset.s = s;
      span.textContent = text;
      field.append(span);
    }
    wrap.append(field);
    page.el.append(wrap);
    page.layer.querySelector(`.item[data-id="${id}"]`).style.visibility = "hidden";
    document.body.classList.add("editing");
    edit = { page, model, o, field, wrap, align: o.align, size: o.size, was: JSON.stringify(readRuns(field, o.style)) };
    $("#size").value = +o.size.toFixed(1);
    $("#font").textContent = $("#font").title = model.styles[o.style].name;
    $("#tools").hidden = false;
    layoutField();
    field.focus({ preventScroll: true });
    caret(field, point);
    toast(o.note);
  });
}

function activate(item, at) {
  const page = doc.pages[+item.closest(".page").dataset.n];
  if (!item.classList.contains("locked")) return openField(page, +item.dataset.id, at);
  const r = item.getBoundingClientRect();
  why(page, at || { x: r.left + r.width / 2, y: r.top + r.height / 2 });
}

function layoutField() {
  const { o, model, field, wrap, align, size } = edit;
  const k = (size / o.size) * zoom, many = o.lines.length > 1, main = model.styles[o.style];
  const lead = o.leading * k, look = css(main, model.epoch, k);
  const [a, b, c, d, e, f] = o.m;
  wrap.style.transform = `matrix(${a},${b},${c},${d},${e * zoom},${f * zoom})`; // вдоль строки, но в экранных пикселях
  Object.assign(field.style, look, { lineHeight: lead + "px", textAlign: align });
  for (const span of field.querySelectorAll("[data-s]")) {
    const st = model.styles[span.dataset.s];
    Object.assign(span.style, css(st, model.epoch, k), { lineHeight: 0, position: st.rise ? "relative" : "", top: st.rise * k + "px" });
  }
  field.style.top = o.lines[0][1] * zoom - baseline(look, lead) + "px";
  const [x0, , x1] = o.box;
  if (many) {
    Object.assign(field.style, { left: o.left * zoom + "px", width: (x1 - o.left + 0.12 * o.size) * zoom + "px", whiteSpace: "pre-wrap", transform: "",
      textIndent: align === "left" || align === "justify" ? (o.lines[0][0] - o.left) * zoom + "px" : 0 });
  } else {
    const at = align === "center" ? (x0 + x1) / 2 : align === "right" ? x1 : x0;
    const shift = align === "center" ? "translateX(-50%)" : align === "right" ? "translateX(-100%)" : "";
    const room = align === "center" ? 2 * (o.room - at) : align === "right" ? x1 : o.room - x0;
    Object.assign(field.style, { left: at * zoom + "px", width: "max-content", maxWidth: Math.max(room, x1 - x0) * zoom + 2 + "px", whiteSpace: "pre-wrap", transform: shift });
  }
  for (const b of $("#aligns").children) {
    b.setAttribute("aria-pressed", b.dataset.align === align);
    b.hidden = b.dataset.align === "justify" && !many;
  }
  placeTools();
}

function placeTools() {
  if (!edit) return;
  const tools = $("#tools"), r = edit.field.getBoundingClientRect(), top = $("#view").getBoundingClientRect().top;
  const w = tools.offsetWidth, h = tools.offsetHeight;
  let y = r.top - h - 14;
  if (y < top + 6) y = r.bottom + 14;
  tools.style.left = Math.min(Math.max(r.left, 8), innerWidth - w - 8) + "px";
  tools.style.top = Math.min(Math.max(y, top + 6), innerHeight - h - 8) + "px";
}

function caret(field, point) {
  const sel = getSelection();
  let range = null;
  if (point) {
    if (document.caretPositionFromPoint) {
      const p = document.caretPositionFromPoint(point.x, point.y);
      if (p) { range = document.createRange(); range.setStart(p.offsetNode, p.offset); }
    } else range = document.caretRangeFromPoint?.(point.x, point.y);
  }
  if (!range || !field.contains(range.startContainer)) {
    range = document.createRange();
    range.selectNodeContents(field); // открыли с клавиатуры: выделяем всё
    if (point) range.collapse(false);
  }
  sel.removeAllRanges();
  sel.addRange(range);
}

function readRuns(field, fallback) {
  const runs = [];
  let last = fallback;
  const add = (t, s) => { if (t) runs.length && runs.at(-1)[1] === s ? (runs.at(-1)[0] += t) : runs.push([t, s]); };
  (function walk(node) {
    for (const n of node.childNodes) {
      if (n.nodeType === 3) {
        const host = n.parentElement.closest("[data-s]");
        if (host) last = +host.dataset.s;
        add(n.data.replace(/\u200b/g, ""), last);
      } else if (n.nodeName === "BR") add("\n", last);
      else {
        if (n.nodeName === "DIV" && runs.length && !runs.at(-1)[0].endsWith("\n")) add("\n", last);
        walk(n);
      }
    }
  })(field);
  return runs;
}

function closeField() {
  if (!edit) return;
  edit.wrap.remove();
  edit.page.layer.querySelectorAll(".item").forEach((i) => (i.style.visibility = ""));
  edit = null;
  $("#tools").hidden = true;
  document.body.classList.remove("editing");
}

function cancel() {
  const page = edit?.page;
  if (!page || busy) return;
  closeField();
  load(page);
}

async function commit() {
  if (!edit || busy) return;
  const { page, o, field, align, size, was } = edit;
  const runs = readRuns(field, o.style), sized = Math.abs(size - o.size) > 0.04;
  if (JSON.stringify(runs) === was && align === o.align && !sized) {
    note("info", `Поле «${o.runs.map((r) => r[0]).join("").slice(0, 60)}» закрыто без изменений.`, page);
    return cancel();
  }
  await guard(async () => {
    const r = await api(`doc/${doc.id}/edit`, { page: page.n, id: o.id, runs, align, size: sized ? size : null });
    await refresh(r.pages, r.revs);
    closeField();
    state(r);
    toast(r.notices);
  });
}

// ---------- отмена, замена, сохранение

async function step(what) {
  if (edit) return cancel();
  if (!doc || !(what === "undo" ? doc.canUndo : doc.canRedo)) return;
  await guard(async () => {
    const r = await api(`doc/${doc.id}/${what}`, {});
    state(r);
    await refresh(r.pages, r.revs);
    if (r.pages.length && !r.pages.some((n) => doc.pages[n].near)) doc.pages[r.pages[0]].el.scrollIntoView({ block: "start" });
    count();
  });
}

let countTimer;
function count() {
  clearTimeout(countTimer);
  const find = $("#what").value;
  $("#go").disabled = true;
  $("#count").textContent = "";
  if ($("#replace").hidden || !find.trim()) return;
  countTimer = setTimeout(async () => {
    try {
      const r = await api(`doc/${doc.id}/replace`, { find, case: $("#case").checked, dry: true });
      if (find !== $("#what").value) return;
      $("#count").textContent = (r.count ? `Найдено: ${r.count}` : r.locked ? "" : "Не найдено") + (r.locked ? ` Нельзя изменить: ${r.locked}` : "");
      $("#go").disabled = !r.count;
    } catch (e) { $("#count").textContent = e.message; }
  }, 250);
}

function toggleReplace(on) {
  $("#replace").hidden = !on;
  if (on) { $("#what").focus(); $("#what").select(); count(); }
}

async function replaceAll() {
  await guard(async () => {
    const r = await api(`doc/${doc.id}/replace`, { find: $("#what").value, replace: $("#with").value, case: $("#case").checked });
    state(r);
    await refresh(r.pages, r.revs);
    toast([`Заменено: ${r.count}. Отменить можно через Ctrl+Z.`, ...r.notices]);
    document.activeElement?.blur(); // чтобы Ctrl+Z отменял замену, а не набор в поле
  });
  count();
}

// В Safari на iOS переход по blob: может заменить вкладку редактора.
// iPad с настольной версией сайта представляется как Mac с сенсорным экраном.
const appleMobile = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

function exportOnIOS(file) {
  const dialog = $("#ios-export"), share = $("#export-share"), hint = $("#export-hint");
  const download = $("#export-download"), view = $("#export-view"), confirm = $("#export-confirm");
  const data = {files: [file]};
  let supported = typeof navigator.share === "function";
  try { supported = supported && (!navigator.canShare || navigator.canShare(data)); }
  catch { supported = false; }

  $("#export-name").textContent = file.name;
  share.hidden = !supported;
  share.disabled = false;
  confirm.hidden = true;
  hint.textContent = supported
    ? "Нажмите «Поделиться», выберите «Сохранить в Файлы», затем папку и «Сохранить»."
    : "Скачайте PDF или откройте его в новой вкладке. В Safari нажмите «Поделиться» → «Сохранить в Файлы».";
  const url = URL.createObjectURL(file);
  download.href = view.href = url;
  download.download = file.name;
  download.onclick = view.onclick = () => {
    hint.textContent = "Если открылся просмотр PDF, нажмите «Поделиться» → «Сохранить в Файлы». Подтвердите сохранение, когда файл появится в выбранной папке.";
    confirm.hidden = false;
  };
  share.onclick = async () => {
    share.disabled = true;
    try {
      // Вызываем прямо в обработчике нажатия. Подготовка PDF в воркере уже закончена.
      await navigator.share(data);
      dialog.close("shared");
    } catch (e) {
      hint.textContent = e.name === "AbortError"
        ? "Сохранение отменено. Можно повторить попытку или вернуться в редактор."
        : "Не удалось открыть меню. Скачайте PDF или откройте его в новой вкладке и сохраните через меню Safari.";
    } finally { share.disabled = false; }
  };
  confirm.onclick = () => dialog.close("confirmed");
  $("#export-cancel").onclick = () => dialog.close("cancel");
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise(resolve => dialog.addEventListener("close", () => {
    share.onclick = download.onclick = view.onclick = null;
    download.removeAttribute("href");
    view.removeAttribute("href");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    resolve(dialog.returnValue);
  }, {once: true}));
}

async function save() {
  if (!doc || busy) return;
  if (edit) await commit();
  if (edit) return;
  const name = doc.name.replace(/\.pdf$/i, "") + " (изменён).pdf";
  let target = null;
  if (!appleMobile && window.showSaveFilePicker) {
    try {
      target = await showSaveFilePicker({ suggestedName: name, types: [{ description: "PDF", accept: { "application/pdf": [".pdf"] } }] });
    } catch (e) { if (e.name === "AbortError") return; } // иначе сохраняем обычной загрузкой
  }
  await guard(async () => {
    const blob = new File([await api(`doc/${doc.id}/file`)], name, {type: "application/pdf"});
    let message;
    if (appleMobile) {
      const result = await exportOnIOS(blob);
      if (result === "cancel") return;
      message = result === "shared" ? "PDF передан через меню «Поделиться»." : "Сохранение подтверждено.";
    } else if (target) {
      const w = await target.createWritable();
      await w.write(blob);
      await w.close();
      message = `Сохранено: ${target.name}`;
    } else {
      const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(blob), download: name });
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 60000);
      message = `Начата загрузка файла «${name}».`;
    }
    state(await api(`doc/${doc.id}/saved`, {}));
    toast(message);
  });
}

// ---------- события

const pick = () => $("#file").click();
$("#open").onclick = $("#open2").onclick = pick;
$("#file").onchange = (e) => { openFile(e.target.files[0]); e.target.value = ""; };
$("#undo").onclick = () => step("undo");
$("#redo").onclick = () => step("redo");
$("#in").onclick = () => setZoom(zoom * 1.2);
$("#out").onclick = () => setZoom(zoom / 1.2);
$("#fit").onclick = fitWidth;
$("#save").onclick = save;
$("#find").onclick = () => toggleReplace($("#replace").hidden);
$("#close-replace").onclick = () => toggleReplace(false);
$("#log").onclick = () => toggleJournal($("#journal").hidden);
$("#log-close").onclick = () => toggleJournal(false);
$("#log-copy").onclick = () => copyJournal();
$("#log-save").onclick = () => copyJournal(true);
$("#font-add").onclick = () => $("#font-file").click();
$("#font-file").onchange = async e => {
  const files = [...e.target.files];
  e.target.value = "";
  if (edit) await commit();
  if (edit || !files.length) return;
  await guard(async () => {
    for (const file of files) {
      const f = await api("addfont", {}, file);
      const face = new FontFace(f.family, await file.arrayBuffer(), {
        weight: f.bold ? "700" : "400", style: f.italic ? "italic" : "normal"
      });
      await face.load().then(font => document.fonts.add(font)).catch(() => {});
    }
    for (const p of doc.pages) { p.model = null; if (p.near) load(p); }
    toast("Добавлено шрифтов на время работы вкладки — " + files.length);
  });
};
$("#log-bad").onchange = drawJournal;
$("#what").oninput = $("#case").onchange = count;
$("#replace").onsubmit = (e) => { e.preventDefault(); if (!$("#go").disabled) replaceAll(); };
$("#done").onclick = commit;
$("#ask-no").onclick = () => $("#ask").close("no");
$("#cancel").onclick = cancel;
$("#toast").onclick = () => ($("#toast").hidden = true);

$("#aligns").onmousedown = (e) => e.preventDefault(); // не теряем курсор в поле
$("#aligns").onclick = (e) => {
  const b = e.target.closest("[data-align]");
  if (b && edit) { edit.align = b.dataset.align; layoutField(); }
};
$("#size").oninput = (e) => {
  const v = parseFloat(e.target.value);
  if (edit && v >= 1 && v <= 800) { edit.size = Math.abs(v - edit.o.size) < 0.06 ? edit.o.size : v; layoutField(); }
};

let closedAt = -1e9; // этот же щелчок только что закрыл поле
$("#pages").addEventListener("click", (e) => {
  const item = e.target.closest(".item"), host = e.target.closest(".page"), at = { x: e.clientX, y: e.clientY };
  if (!host || edit || busy || performance.now() - closedAt < 600) return;
  if (item) activate(item, at);
  else why(doc.pages[+host.dataset.n], at);
});

// Щелчок мимо поля применяет правку; если попали в другую надпись, сразу открываем её.
$("#view").addEventListener("pointerdown", async (e) => {
  if (!edit || edit.field.contains(e.target) || e.button) return;
  const view = $("#view").getBoundingClientRect();
  if (e.clientX > view.left + $("#view").clientWidth || e.clientY > view.top + $("#view").clientHeight) return; // полоса прокрутки
  e.preventDefault();
  const at = { x: e.clientX, y: e.clientY };
  closedAt = performance.now();
  await commit();
  if (edit) return;
  const item = document.elementFromPoint(at.x, at.y)?.closest?.(".item");
  if (item) activate(item, at);
});

document.addEventListener("input", (e) => { if (edit?.field === e.target) placeTools(); });
document.addEventListener("paste", (e) => {
  if (!edit?.field.contains(e.target)) return;
  e.preventDefault(); // вставляем только текст, без чужого оформления
  document.execCommand("insertText", false, e.clipboardData.getData("text/plain").replace(/\r\n?/g, "\n").replace(/\n+$/, ""));
});

document.addEventListener("keydown", (e) => {
  if ($("#ask").open || $("#ios-export").open || e.isComposing) return;
  const ctrl = e.ctrlKey || e.metaKey, typing = e.target.closest?.("input");
  if (edit && !ctrl && e.key === "Enter" && !e.shiftKey && !e.target.closest("button")) { e.preventDefault(); return commit(); }
  if (e.key === "Escape") return edit ? cancel() : toggleReplace(false);
  if (!edit && (e.key === "Enter" || e.key === " ") && e.target.classList?.contains("item")) {
    e.preventDefault();
    return activate(e.target);
  }
  if (!ctrl || !doc) return;
  // По коду клавиши, чтобы сочетания работали и в русской раскладке.
  if (e.code === "KeyS") { e.preventDefault(); save(); }
  else if (e.code === "KeyH" || e.code === "KeyF") { e.preventDefault(); if (!edit) toggleReplace(true); }
  else if (e.code === "KeyO") { e.preventDefault(); pick(); }
  else if (edit || typing) return;
  else if (e.code === "KeyZ") { e.preventDefault(); step(e.shiftKey ? "redo" : "undo"); }
  else if (e.code === "KeyY") { e.preventDefault(); step("redo"); }
});

$("#view").addEventListener("wheel", (e) => {
  if (!e.ctrlKey || !doc) return;
  e.preventDefault();
  setZoom(zoom * Math.exp(-e.deltaY * 0.0015), { x: e.clientX, y: e.clientY });
}, { passive: false });
$("#view").addEventListener("scroll", placeTools);
addEventListener("resize", placeTools);

let drags = 0;
addEventListener("dragenter", (e) => { if (e.dataTransfer?.types.includes("Files")) { drags++; $("#drop").hidden = false; } });
addEventListener("dragleave", () => { if (drags && !--drags) $("#drop").hidden = true; });
addEventListener("dragover", (e) => e.preventDefault());
addEventListener("drop", (e) => { e.preventDefault(); drags = 0; $("#drop").hidden = true; openFile(e.dataTransfer.files[0]); });
addEventListener("beforeunload", (e) => { if (doc?.dirty || edit) e.preventDefault(); });
addEventListener("error", (e) => { if (e.message) note("error", `Сбой в окне: ${e.message} (${e.lineno})`); });
addEventListener("unhandledrejection", (e) => note("error", `Сбой в окне: ${e.reason?.message || e.reason}`));
api("init").catch(e => toast(e.message));
