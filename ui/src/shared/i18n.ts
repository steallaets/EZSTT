import ru from "./ru.json";

const catalogs: Record<string, Record<string, string>> = { ru };
export function locale(pref: unknown) {
  return pref === "auto" || !pref ? navigator.language.split("-")[0] : String(pref);
}
let current = locale(localStorage.getItem("ui_language"));
export function selectLanguage(pref: unknown) {
  const previous = current;
  current = locale(pref);
  localStorage.setItem("ui_language", String(pref ?? "auto"));
  return previous !== current;
}
export function t(text: string) {
  return catalogs[current]?.[text] ?? text;
}
export function message(text: string): string {
  if (/Error (starting|opening Input) stream|WdmSyncIoctl/i.test(text) && text.includes("-9999")) {
    return t("Microphone start failed (-9999). Restart the engine and test the selected input.");
  }
  if (current !== "ru") return text;
  if (t(text) !== text) return t(text);
  if (text.includes("SHA-256")) return "Ошибка проверки SHA-256. Модель не загружена. " + text.split(": ").pop();
  if (/microphone|PortAudio|device unavailable/i.test(text)) return "Микрофон недоступен. Выберите системное или другое устройство.";
  if (/unknown key|hotkey/i.test(text)) return "Проверьте сочетание клавиш.";
  if (/model load failed/i.test(text)) return "Не удалось загрузить модель. " + message(text.slice(19));
  if (/Missing or invalid model file/i.test(text)) return "Файл модели отсутствует или повреждён. " + text.split(": ").pop();
  if (/transcription failed/i.test(text)) return "Ошибка распознавания. " + text.slice(22);
  if (/recording failed/i.test(text)) return "Ошибка записи. " + text.slice(18);
  if (/timed out/i.test(text)) return "Время ожидания истекло.";
  if (/engine failed to start/i.test(text)) return "Движок не запустился. Проверьте журналы.";
  if (/HTTP Error|urlopen error/i.test(text)) return "Ошибка загрузки. Проверьте подключение к интернету.";
  if (/HTTPS/.test(text)) return "Укажите адрес HTTPS без логина и параметров.";
  return t(text);
}
export function translatePage() {
  document.documentElement.lang = current;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const node = walker.currentNode;
    const text = node.textContent!.trim().replace(/\s+/g, " ");
    if (text && t(text) !== text) node.textContent = " " + t(text) + " ";
  }
  for (const attr of ["title", "placeholder", "aria-label"]) {
    document.querySelectorAll("[" + attr + "]").forEach(el => el.setAttribute(attr, t(el.getAttribute(attr)!)));
  }
}
