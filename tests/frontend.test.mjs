import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";
const read = path => readFileSync(path, "utf8");
const ru = JSON.parse(read("ui/src/shared/ru.json"));
const html = read("ui/settings.html");
const settings = read("ui/src/settings.ts");

test("Russian and English with independent recognition language", () => {
  const code = ts.transpileModule(read("ui/src/shared/i18n.ts"), {
    compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}
  }).outputText;
  const api = {};
  new Function("exports","require","localStorage","navigator",code)(
    api, () => ({default:ru}), {getItem:()=>null,setItem(){}}, {language:"ru-RU"});
  for (const label of ["General","Audio","Test microphone","Offline Only","Status","Streaming",
    "Models","Output","About","Quit Rechnik","Pause dictation","Calibrate","NO_MODEL"]) {
    assert.match(api.t(label), /[А-Яа-я]/);
  }
  api.selectLanguage("en");
  assert.equal(api.t("Audio"),"Audio");
  api.selectLanguage("ru");
  assert.equal(api.t("Audio"),"Микрофон");
  assert.match(html, /id="ui_language"/);
  assert.match(html, /id="language"/);
});

test("every settings tab and hard-coded control has a matching element", () => {
  const ids = Array.from(html.matchAll(/\bid="([^"]+)"/g), m=>m[1]);
  assert.equal(new Set(ids).size,ids.length);
  for (const [,name] of html.matchAll(/data-tab="(\w+)"/g)) assert.ok(ids.includes("panel-"+name));
  for (const [,name] of settings.matchAll(/\$(?:<\w+>)?\("([\w-]+)"\)/g)) assert.ok(ids.includes(name), name);
});

test("model downloads require confirmation and preview is explicit", () => {
  assert.match(settings, /confirm\(t\("Internet required/);
  assert.doesNotMatch(settings,/setPreview\(!document.hidden/);
  assert.match(settings,/confirmed: true/);
});
