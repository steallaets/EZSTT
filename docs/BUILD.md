# Сборка Windows x64

## GitHub Actions

Workflow `.github/workflows/windows.yml` выполняется при push в
`feature/microphone-improvements`. Публикация ветки выполняется владельцем.
Для ручного запуска GitHub требует наличия workflow в ветке по умолчанию.
Когда это условие выполнено, откройте **Actions → Rechnik Windows x64 →
Run workflow**, выберите рабочую ветку и запустите сборку. Если файл пока есть
только в рабочей ветке, используйте событие push в эту ветку.
[Документация GitHub](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch).

В успешном запуске откройте **Artifacts → Rechnik-Windows-x64**. Распакуйте ZIP
в пустой каталог. В архиве должны быть один EXE и файл SHA‑256. Артефакт
хранится до 14 дней. Релиз не создаётся. Проверьте имя ветки и коммит запуска.

В PowerShell из каталога распакованного архива выполните

```powershell
$files = @(Get-ChildItem .\Rechnik_*-setup.exe)
if ($files.Count -ne 1) { throw "Expected one installer" }
$exe = $files[0]
$expected = (Get-Content ($exe.FullName + ".sha256") -Raw).Split(" ")[0]
if ((Get-FileHash $exe.FullName -Algorithm SHA256).Hash -ne $expected) { throw "SHA-256 mismatch" }
```

Хеш проверяет целостность файла. Установщик не подписан сертификатом издателя.
Используйте только доверенный запуск workflow.

## Локальная сборка

Windows 11 x64, Visual Studio Build Tools с Desktop development with C++ и
Windows SDK, Rust stable MSVC x64, Python 3.12 x64, Node.js 24 и WebView2.
Используйте чистую копию ветки и PowerShell 7 из корня репозитория.
Для получения SDK, пакетов и инструментов упаковки нужен интернет.

```powershell
py -3.12 -m venv engine/.venv
$py = "engine/.venv/Scripts/python.exe"
& $py -m pip install --only-binary=:all: --require-hashes -r engine/requirements-windows.lock
& $py -m pip check
npm ci --ignore-scripts --no-audit
npm test
npm run build
New-Item -ItemType Directory -Force src-tauri/binaries/engine | Out-Null
cargo check --locked --manifest-path src-tauri/Cargo.toml
cargo test --locked --manifest-path src-tauri/Cargo.toml
./scripts/build.ps1 -SkipSmoke
Get-FileHash src-tauri/target/release/bundle/nsis/Rechnik_*-setup.exe -Algorithm SHA256
```

Останавливайтесь при любой ошибке. Ключ `-SkipSmoke` исключает запуск проверки
на локальной модели. Сборка создаёт каталог PyInstaller и зеркально копирует
его в `src-tauri/binaries/engine`. Этот каталог предназначен только для сборки.
Установщик NSIS собирает интерфейс и движок без профилей, моделей и транскриптов.

Для разработки используйте `npm run tauri dev`. Из исходников профиль Python
находится в `.rechnik`. Журналы оболочки по умолчанию находятся в
`%APPDATA%\Rechnik\logs`. Для общего тестового каталога используйте
`RECHNIK_DIR` только в процессе теста. Не направляйте его на рабочий профиль.

## Обновление моделей и зависимостей

При обновлении Windows-пакетов сверяйте имена wheel для CPython 3.12 x64 и
SHA‑256 с PyPI. Согласуйте lock с обоими списками requirements. Проверяйте
изменения npm и Cargo lock. Инструменты из `tools/requirements-export.txt`
нужны только для отдельного эксперимента с экспортом.

`tools/update_manifest.py` вручную получает актуальные ревизии с Hugging Face.
Git LFS содержит SHA‑256 в OID. Для обычных файлов проверяется Git blob ID
закреплённой ревизии до вычисления SHA‑256. Проверьте происхождение, лицензии,
изменение ревизий и совместимость с NPU до принятия нового манифеста.
