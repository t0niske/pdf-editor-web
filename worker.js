"use strict";
// Воркер получает только команды вкладки. Сеть нужна лишь для загрузки самого приложения.
const runtime = new URL("./runtime/", self.location.href).href;
const status = text => postMessage({status: text});
async function start() {
  status("Загружаем редактор…");
  importScripts(runtime + "pyodide.js");
  const files = ["engine.py", "fontbook.py", "journal.py", "bridge.py",
    "fonts/DejaVuSans.ttf", "fonts/DejaVuSans-Bold.ttf"];
  for (const family of ["Sans", "Serif", "Mono"]) {
    for (const weight of ["Regular", "Bold", "Italic", "BoldItalic"]) {
      files.push("fonts/Liberation" + family + "-" + weight + ".ttf");
    }
  }
  const assets = Promise.all(files.map(async name => {
    const r = await fetch(new URL(name, self.location.href));
    if (!r.ok) throw Error(name + " " + r.status);
    return new Uint8Array(await r.arrayBuffer());
  }));
  const [py, data] = await Promise.all([loadPyodide({indexURL: runtime}), assets]);
  status("Запускаем обработку PDF…");
  py.FS.mkdir("/fonts");
  files.forEach((name, i) => py.FS.writeFile(name.startsWith("fonts/") ? "/" + name : name, data[i]));
  // Используем те же шрифты в поле ввода, без повторного запроса к сайту.
  files.forEach((name, i) => {
    if (name.startsWith("fonts/")) postMessage({font: name, bytes: data[i].buffer}, [data[i].buffer]);
  });
  await py.loadPackage([runtime + "pymupdf-1.27.2.3-cp313-abi3-pyodide_2025_0_wasm32.whl",
    runtime + "fonttools-4.61.1-py3-none-any.whl"]);
  py.runPython("from bridge import dispatch");
  const dispatch = py.globals.get("dispatch");
  status("");
  return dispatch;
}

// Не запускаем две правки одного документа одновременно.
let queue = Promise.resolve();
let engine;
self.onmessage = ({data: {id, path, body, file}}) => {
  queue = queue.then(async () => {
    try {
      if (!engine) {
        try { engine = await start(); }
        catch (err) {
          console.error(err);
          status("Ошибка загрузки. Обновите страницу и попробуйте снова.");
          postMessage({id, error: "Не удалось запустить редактор. Проверьте соединение и обновите страницу."});
          return;
        }
      }
      if (path === "init") return postMessage({id, value: {}});
      const payload = file ? new Uint8Array(await file.arrayBuffer()) : null;
      const result = engine(path, JSON.stringify(body || {}), payload);
      if (typeof result === "string") {
        postMessage({id, value: JSON.parse(result)});
      } else {
        // Память WebAssembly может вырасти при следующем вызове. Передаём независимую копию.
        try {
          const view = result.getBuffer("u8");
          try {
            const value = view.data.slice().buffer;
            postMessage({id, value}, [value]);
          } finally { view.release(); }
        } finally { result.destroy(); }
      }
    } catch (err) {
      console.error(err);
      postMessage({id, error: "Не удалось выполнить действие. Подробности в журнале редактора."});
    }
  });
};
