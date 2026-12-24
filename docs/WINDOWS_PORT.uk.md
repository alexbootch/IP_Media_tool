# Windows-порт IP Media Tool

## IPC і SHM

Windows-runtime працює від імені користувача. Стан IPC лежить у `%LOCALAPPDATA%\IP Media Tool Runtime`. Під час створення цього каталогу режим `0o700` у Python 3.13 надає доступ поточному користувачеві й адміністраторам. Runtime тримає файловий блокувальник на час роботи й записує локальну адресу та ключ сесії в цей каталог. RPC використовує випадковий порт на `127.0.0.1`, двосторонню перевірку HMAC і наявне фреймування JSON. [Python `os.mkdir`](https://docs.python.org/3.13/library/os.html#os.mkdir) · [Python `hmac`](https://docs.python.org/3.13/library/hmac.html)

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

Для роботи в браузері один раз виконай `& $python -m converter.control.admin bootstrap` під Windows-акаунтом, який запускатиме програму. Потім відкрий два PowerShell під цим самим акаунтом і запусти з кореня гілки `& $python -m converter.runtime.service` та `& $python -m converter.control.windows_web`. Вебсервіс буде доступний на `http://127.0.0.1:8080`. Для адреси в LAN передай `--host` з IP-адресою машини та `--tls-cert` і `--tls-key` з готовою парою PEM. HTTPS вмикає атрибут `Secure` для cookie сесії. [Налаштування Uvicorn](https://uvicorn.dev/settings/)

Перед MSI залишаються приймання вебсервісу й TLS на тестовій Windows, порт прев’ю та WebRTC-сигналізації, адаптація очікування GStreamer bus, сканування можливостей обладнання й завершення дерева дочірніх процесів. Windows поки читає відеокадр із SHM з копією.
