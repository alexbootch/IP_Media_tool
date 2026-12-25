# Інсталяція IP Media Tool для Windows x64

Перший етап встановлює Python, GStreamer і NVIDIA NVRTC з локального ZIP. Перевірка імпортує Python GI та читає реєстр плагінів GStreamer. Після успішної перевірки інсталятор готує локальний сертифікат HTTPS і завантажує Windows-пакет програми з окремого релізу на GitHub. Використовуються наявні драйвери Blackmagic та NVIDIA.

## Файли архіву

Скрипт розрахований на готовий `tools\install\windows-runtime-x64.zip`. Усі компоненти лежать у корені ZIP.

| Файл | Призначення |
| --- | --- |
| `python-3.13.17-amd64.exe` | Обов’язковий офлайн-інсталятор Python x64. [Python 3.13.17](https://www.python.org/downloads/release/python-31317/) |
| `gstreamer-1.0-msvc-x86_64-1.28.10.exe` | Обов’язковий інсталятор GStreamer MSVC x64. [Офіційний архів Windows](https://gstreamer.freedesktop.org/data/pkg/windows/1.28.10/msvc/) |
| `gstreamer_python-1.28.10-cp313-cp313-win_amd64.whl` | Офіційні Python GI та GStreamer overrides для CPython 3.13 x64. [GStreamer Python 1.28.10](https://pypi.org/project/gstreamer-python/1.28.10/) |
| `cuda_nvrtc-windows-x86_64-12.6.20-archive.zip` | Обов’язковий архів NVRTC. Інсталятор сам дістає потрібні бібліотеки з `bin`. [Архів NVIDIA](https://developer.download.nvidia.com/compute/cuda/redist/cuda_nvrtc/windows-x86_64/cuda_nvrtc-windows-x86_64-12.6.20-archive.zip) |
| `NDI 6 Runtime.exe` | Офіційний NDI Runtime 6. Скрипт запускає його інсталятор, якщо NDI 6 Runtime ще відсутній. [NDI Runtime 6](https://ndi.link/NDIRedistV6) |
| `VC_redist.x64.exe` | Visual C++ v14 Redistributable x64. Скрипт встановлює його, якщо на машині ще немає такої самої або новішої версії. [Завантаження з Microsoft](https://aka.ms/vc14/vc_redist.x64.exe) |
| `gst-twolame-1.28.10-win-x64.zip` | Готовий пакет зі `gsttwolame.dll`, `twolame.dll` та ліцензіями в корені. Потрібен для MP2 Dual Mono. |

## Запуск на тестовій машині

Перенеси в одну папку `windows-runtime-x64.zip`, `install-windows-runtime.ps1`, `verify-windows-runtime.py` та `ensure-windows-tls.ps1`. Перед оновленням закрий IP Media Tool. Відкрий у цій папці 64-бітний PowerShell від адміністратора під тим самим Windows-акаунтом, з якого запускаєш застосунок.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install-windows-runtime.ps1
```

За замовчуванням береться найпізніше опублікований Windows-реліз. Для конкретної версії передай `-WindowsReleaseTag windows-v0.1.0`. `-RuntimeOnly` встановлює й перевіряє рантайм, готує HTTPS і пропускає завантаження MSI.

Перед підготовкою HTTPS інсталятор відновлює права цього Windows-акаунта на наявний профіль IP Media Tool. Конфігурації нод, облікові записи та файли сертифіката зберігаються під час відновлення прав.

Скрипт перевіряє контрольні суми компонентів і підписи інсталяторів Visual C++ та NDI. SHA-256 пакета TwoLAME зафіксовано у скрипті для цього комплекту. Для ZIP в іншій папці передай `-Archive`.

Під час першого запуску GStreamer, Python GI, NVRTC і TwoLAME розгортаються в окремому тимчасовому каталозі. Після успішної перевірки комплект переміщується в `%ProgramFiles%\IP Media Tool\runtime\windows-1.28.10`. Наступний запуск повторно перевіряє встановлений комплект. Python 3.13.17 використовує власний каталог `runtime\python-3.13.17`.

Ознаки успіху першого етапу — `Python GI: GStreamer 1.28.10`, `twolamemp2enc=OK`, `Windows base runtime verified` і статус `OK` для чотирьох NDI-фабрик. Якщо доступний `nvh264enc`, перевірка також вимагає `cudaupload`, `cudaconvert` і `cudacompositor`. Доступність фабрики підтверджує реєстрацію плагіна. Роботу з конкретною платою або потоком перевіряють окремо.

Вивід перевірки зберігається в `runtime-verification.stdout.log` і `runtime-verification.stderr.log` у `%ProgramData%\IP Media Tool\logs`.

Інсталятор виводить `LAN web address` для поточних IPv4-адрес і відбиток SHA-256 локального сертифіката. Сертифікат створюється у профілі Windows-акаунта, під яким запущено інсталятор. Якщо вебсервіс запускається під іншим акаунтом, він автоматично створить пару в його профілі. [Запуск і перший вхід через HTTPS](WINDOWS_PORT.uk.md#перший-вхід-через-https)

## Запуск із Windows EXE

Після push до `windows-port` workflow **Build Windows desktop package** збирає артефакт `ip-media-tool-windows-x64`. Якщо автоматичний запуск не з’явився, відкрий в Actions існуючий **Build Windows TwoLAME plugin** і вибери **Run workflow → windows-port**. На цій гілці варіант `auto` запускає збірку EXE. Варіант `twolame` запускає збірку плагіна.

Завантаж ZIP з Actions і розпакуй всю папку на тестовій Windows із уже встановленим рантаймом. Закрий попередні ручні запуски runtime та вебсервісу й двічі клацни `IP Media Tool.exe`. Пакет містить нативний лаунчер, застосунок і Python-залежності. Для запуску вистачає встановленого Windows-рантайму.

Лаунчер відкриває браузер після готовності runtime і HTTPS. **Зупинити й вийти** або закриття вікна зупиняє обидва компоненти. Закриття вкладки браузера зберігає запущені тракти. Кнопка **Журнал** відкриває `%LOCALAPPDATA%\IP Media Tool Launcher\desktop.log`. Обліковий запис для входу береться з профілю того самого Windows-користувача. Для чистого профілю спочатку виконай [одноразове створення адміністратора](WINDOWS_PORT.uk.md#перший-вхід-через-https).

Цей ZIP призначений для тесту EXE. Майбутній MSI використовуватиме цей самий лаунчер для ярлика в меню «Пуск».

## Реліз застосунку Windows

У публічному `alexbootch/IP_Media_tool` опублікуй готовий x64 MSI як `ip-media-tool-windows-x64.msi` у релізі з тегом `windows-vX.Y.Z`, наприклад `windows-v0.1.0`. Познач його як **pre-release**, щоб канал Linux `stable` продовжував використовувати свій реліз. Потрібен MSI з нативною Windows-версією програми. Автоматичний архів вихідного коду GitHub для встановлення не використовується.

MSI встановлює застосунок на рівні машини та керує його ярликами, оновленням і видаленням. Інсталятор передає йому публічні властивості `IPMEDIATOOL_PYTHON` з абсолютним шляхом до `python.exe` і `IPMEDIATOOL_GSTREAMER` з коренем перевіреного GStreamer. Якщо MSI використовує ці значення у відкладених діях, додай властивості до `SecureCustomProperties` та передай їх відповідним діям через `CustomActionData`.

Перед запуском MSI інсталятор звіряє розмір і SHA-256 з метаданими GitHub. Журнал Windows Installer зберігається в `%ProgramData%\IP Media Tool\logs\windows-application-install.log`. Якщо Windows-реліз ще не опубліковано або завантаження не вдалося, перевірений локальний рантайм доступний для повторної спроби. [GitHub Releases API](https://docs.github.com/en/rest/releases/releases)

## MP2 Dual Mono

Робочий процес GitHub Actions **Build Windows TwoLAME plugin** запускається вручну. Він збирає `gsttwolame.dll` із GStreamer Good 1.28.9 та `twolame.dll` із TwoLAME 0.4.0 для MSVC x64. Перевірка кодує тестові MP2-кадри й звіряє режим Dual Channel у заголовку MPEG-1 Layer II. [GStreamer TwoLAME](https://gstreamer.freedesktop.org/documentation/twolame/index.html) · [TwoLAME 0.4.0](https://github.com/njh/twolame/releases/tag/0.4.0)

У готовому архіві лежить ZIP із DLL. Інсталятор перевіряє, що `twolamemp2enc` завантажено саме з приватного каталогу `twolame\plugins`.
