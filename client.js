"use strict";
const processor = new Worker("./worker.js");
const pending = new Map();
let serial = 0, failed = false;

function api(path, body, file) {
  if (failed) return Promise.reject(new Error("Модуль PDF остановлен. Перезагрузите страницу."));
  return new Promise((resolve, reject) => {
    const id = ++serial;
    pending.set(id, {resolve, reject});
    processor.postMessage({id, path, body, file});
  });
}

processor.onmessage = ({data: {status, id, value, error, font, bytes}}) => {
  if (font) {
    const family = font.split("/")[1].split(/[-.]/)[0].replace(/^Liberation/, "Liberation ").replace("DejaVuSans", "DejaVu Sans");
    const face = new FontFace(family, bytes, {weight: font.includes("Bold") ? "700" : "400",
      style: font.includes("Italic") ? "italic" : "normal"});
    document.fonts.add(face);
    return;
  }
  if (status !== undefined) {
    document.querySelector("#status").textContent = status;
    return;
  }
  const operation = pending.get(id);
  if (!operation) return;
  pending.delete(id);
  if (value?.password) operation.reject(Object.assign(new Error("Нужен пароль"), {password: true}));
  else if (error || value?.error) operation.reject(new Error(error || value.error));
  else operation.resolve(value);
};

processor.onerror = () => {
  failed = true;
  for (const operation of pending.values()) operation.reject(new Error("Не удалось запустить модуль PDF. Обновите страницу."));
  pending.clear();
};
