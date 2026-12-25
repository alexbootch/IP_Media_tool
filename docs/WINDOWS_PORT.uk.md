# Windows-порт IP Media Tool

## IPC і SHM

Windows-runtime працює від імені користувача. Стан IPC лежить у `%LOCALAPPDATA%\IP Media Tool Runtime`. Каталоги постійного стану успадковують права профілю Windows. Іменований об’єкт Windows обмежує запуск одним runtime на каталог профілю. Runtime записує локальну адресу та ключ сесії в цей каталог. RPC використовує випадковий порт на `127.0.0.1`, двосторонню перевірку HMAC і наявне фреймування JSON. [Windows CreateMutexExW](https://learn.microsoft.com/en-us/windows/win32/api/synchapi/nf-synchapi-createmutexexw)

Windows-інсталятор відновлює права на наявний профіль перед підготовкою HTTPS. Для тестового EXE з ZIP, якщо після запуску старої версії з підвищеними правами з’являється `Access is denied`, повністю закрий IP Media Tool. У папці тестового пакета виконай один раз у PowerShell від адміністратора під **тим самим Windows-акаунтом**:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\install\ensure-windows-tls.ps1 -RepairProfileAccess
```

Скрипт повертає цьому акаунту доступ до каталогу IP Media Tool та його постійного стану. Файли з акаунтами, конфігураціями нод, сертифікатом і журналами зберігаються. Після повідомлення `profile access restored` запусти EXE звичайним подвійним кліком. [Права каталогів Python під UAC](https://github.com/python/cpython/issues/157876)

Воркери отримують окремий сокет через `socket.share(pid)`. Запис Winsock передається лише цільовому процесу через успадкований stdin. Після встановлення з’єднання діють чинні bootstrap-схема, команди та статуси. Закриття з’єднання повідомляє воркеру про зникнення runtime. [Python `socket.share`](https://docs.python.org/3.13/library/socket.html#socket.socket.share)

Медіаконтракт і бінарна розкладка `mmap_ring_v2` та `mmap_ring_v3` спільні. Windows відкриває локальні файли з дозволом на видалення, використовує Win32-блокування діапазонів для слотів і метаданих та сповіщає читачів через зміну часу запису файла. Якщо слот чи метадані зайняті, запис повертає дроп одразу. Читачі мають незалежні курсори й копіюють payload під блокуванням слота. [LockFileEx](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex) · [FindFirstChangeNotificationW](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-findfirstchangenotificationw)

На тестовій Windows пройшли запуск і зупинка воркера через RPC та читання кільця v3 двома процесами. Швидкий читач отримав усі 40 записів, повільний відновився з 33-го після 31 пропуску. Повторний запуск runtime, відмова для стороннього клієнта, обрив при падінні супервізора та видалення старого покоління за відкритого мапінгу потребують окремих перевірок.

## Вебсервіс та авторизація

Облікові записи й сесії зберігаються в `security\accounts.json` під тим самим приватним коренем Windows. Вебсервіс і консольна команда адміністратора використовують спільні Win32-блокування для транзакцій. Файл замінюється після запису та flush тимчасової копії. Аудит вебсервісу й CLI пишеться в `logs\audit\web.jsonl` та `logs\audit\admin.jsonl`. [LockFileEx](https://learn.microsoft.com/windows/win32/fileio/locking-and-unlocking-byte-ranges-in-files) · [MoveFileExW](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-movefileexw)

На тестовій машині виконай із кореня робочої копії `windows-port`. Для `$python` використовуй той самий Python із тестового середовища, де запускались IPC і SHM.

```powershell
$env:PYTHONPATH = Join-Path (Get-Location).Path 'src'
& $python -m pip install fastapi uvicorn argon2-cffi jsonschema httpx
& $python -B .\tests\windows_web_acceptance.py
```

Тест використовує тимчасовий профіль, запускає Windows runtime і перевіряє API через ASGI. Він охоплює створення адміністратора, вхід та вихід, ролі, CSRF, відкликання сесії при зміні пароля, аудит і живий RPC. Очікуваний результат — `PASS WEB`.

### Перший вхід через HTTPS

Для роботи з робочої копії гілки один раз виконай `& $python -m converter.control.admin bootstrap` під Windows-акаунтом, який запускатиме програму. Потім у двох PowerShell під тим самим акаунтом запусти з кореня гілки `& $python -m converter.runtime.service` та `& $python -m converter.control.windows_web`. Лаунчер відкриває HTTPS на IPv4-порту `8080` й виводить актуальні LAN-посилання та відбиток SHA-256. Для локальної перевірки доступна адреса `https://127.0.0.1:8080`.

Інсталятор і лаунчер використовують спільний генератор. Він працює через Windows Certificate Provider, включає поточні IPv4-адреси в SAN і зберігає PEM у захищеній папці `%LOCALAPPDATA%\IP Media Tool Runtime\https`. Ключ і сертифікат зберігаються в одному файлі `server.pem`. Домен, AD і доступ до центру сертифікації не потрібні. [New-SelfSignedCertificate](https://learn.microsoft.com/en-us/powershell/module/pki/new-selfsignedcertificate)

Після отримання нової IPv4-адреси відкрий нове посилання з журналу вебсервісу. Він перевіряє адреси раз на 30 секунд і створює сертифікат, якщо поточний їх не покриває або до завершення дії залишилося 30 днів. Нові TLS-з’єднання використовують новий сертифікат без перезапуску вебсервісу. Якщо потрібен явний сертифікат, передай `--tls-cert` і `--tls-key`. Для прослуховування IPv6 потрібна така пара.

На клієнті браузер може показати помилку про невідомий видавець, наприклад `NET::ERR_CERT_AUTHORITY_INVALID`. Звір адресу з консоллю сервера. Якщо браузер показує сертифікат, звір його SHA-256 із відбитком у консолі. Далі для свого сервера можна вибрати **Додатково → Продовжити**, якщо політика браузера це дозволяє. Після зміни IP або сертифіката браузер може знову показати попередження. [Довідка Chrome](https://support.google.com/chrome/answer/95669) · [Винятки Firefox](https://support.mozilla.org/en-US/kb/error-codes-secure-websites)

Для приймання перевір вхід з іншої машини, повторний запуск із тим самим відбитком і зміну адреси через DHCP з доступом за новим посиланням. Якщо мережевий доступ заблоковано, Windows Firewall має дозволяти TCP `8080` із потрібної підмережі.

Вхід через HTTPS з іншої машини в LAN пройшов. Для звичайного запуску використовуй [Windows EXE](WINDOWS_RUNTIME_INSTALL.uk.md#запуск-із-windows-exe). Окремо потрібно прийняти перепідключення після зміни IPv4, запуск і зупинку з EXE, прев’ю та WebRTC-сигналізацію, очікування GStreamer bus, сканування можливостей обладнання й завершення дерева дочірніх процесів. Windows поки читає відеокадр із SHM з копією.
