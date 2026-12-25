# Встановлення IP Media Tool для Windows x64

1. Завантаж артефакт **IP-Media-Tool-Setup-only** і розпакуй `Setup.exe`.
2. Двічі клацни `Setup.exe` і підтвердь запит Windows. Якщо потрібний рантайм уже встановлений, цього достатньо. Для чистої установки поклади окремий `windows-runtime-x64.zip` поруч із `Setup.exe`. [Архів рантайму Windows](https://github.com/alexbootch/IP_Media_tool/releases/tag/windows-runtime-1.28.10)
3. Після завершення відкрий **IP Media Tool** у меню «Пуск». Під час першого запуску програма запропонує створити адміністратора вебінтерфейсу й відкриє HTTPS у браузері.

Перед оновленням закрий IP Media Tool. Для відновлення прав на старий профіль підтвердь підвищення прав під тим самим Windows-акаунтом, з якого запускаєш програму. Setup відновлює права перед підготовкою HTTPS, зберігаючи конфігурації нод, акаунти і файли сертифіката. Після оновлення використовуй наявний логін.

Якщо Setup зупиниться, вікно покаже шлях до журналу інсталяції. Перевірка GStreamer також пише журнали в `%ProgramData%\IP Media Tool\logs`. У вікні встановленої програми кнопка **Журнал** відкриває журнал застосунку. [Перший вхід через HTTPS](WINDOWS_PORT.uk.md#перший-вхід-через-https)

## Оновлення через вебінтерфейс

Один раз встанови збірку з підтримкою вебоновлення через `Setup.exe`, потім запускай **IP Media Tool** звичайно з меню «Пуск». Увійди як адміністратор вебінтерфейсу та натисни **Оновити програму → Запустити оновлення**.

Під час завантаження і перевірки збірки поточні ноди працюють. Далі застосунок їх зупиняє, запускає нову версію і відновлює попередню, якщо нова не стартує. Після підключення перезавантаж сторінку та запусти потрібні ноди вручну. Оновлення застосунку встановлюється у профіль Windows-користувача без запиту UAC. Воно використовує вже встановлений рантайм. Для оновлення рантайму або нативного лаунчера використовуй `Setup.exe`.

Оновлювач використовує системну перевірку сертифікатів Windows для запитів до GitHub. [Truststore](https://truststore.readthedocs.io/en/latest/)

Для публікації оновлення прикріпи внутрішній ZIP `IP-Media-Tool-Windows-Update-<номер>.zip` з артефакту **IP-Media-Tool-Windows-Update** до опублікованого prerelease `windows-app-1.28.10`. Цей тег можна повторно використовувати для наступних збірок. Залишай імена файлів із Actions. Вебінтерфейс пропонує новішу збірку з цього релізу та перевіряє її розмір і SHA-256 за метаданими GitHub. [Метадані release assets](https://docs.github.com/en/rest/releases/assets)

## Збірка інсталятора в GitHub

Ці кроки потрібні тому, хто збирає Windows-реліз.

1. Після push гілки `windows-port` відкрий відповідний запуск **Build Windows installer**. Якщо потрібен ручний запуск, вибери **Build Windows TwoLAME plugin → Run workflow → windows-port**, варіант `desktop`.
2. Для інсталяції або оновлення через Setup завантаж **IP-Media-Tool-Setup-only**. Для вебоновлення використовуй **IP-Media-Tool-Windows-Update**.

Архів `windows-runtime-x64.zip` публікується окремо в релізі `windows-runtime-1.28.10`. Workflow збирає `Setup.exe` та вебпакет без архіву рантайму. Setup перевіряє встановлені компоненти й відкриває ZIP лише за відсутності потрібного компонента. [Inno Setup](https://jrsoftware.org/isinfo.php)

## Вміст архіву рантайму

Усі компоненти лежать у корені `windows-runtime-x64.zip`. Використовуються вже встановлені драйвери Blackmagic і NVIDIA.

| Файл | Призначення |
| --- | --- |
| `python-3.13.17-amd64.exe` | Обов’язковий офлайн-інсталятор Python x64. [Python 3.13.17](https://www.python.org/downloads/release/python-31317/) |
| `gstreamer-1.0-msvc-x86_64-1.28.10.exe` | Обов’язковий інсталятор GStreamer MSVC x64. [Офіційний архів Windows](https://gstreamer.freedesktop.org/data/pkg/windows/1.28.10/msvc/) |
| `gstreamer_python-1.28.10-cp313-cp313-win_amd64.whl` | Офіційні Python GI та GStreamer overrides для CPython 3.13 x64. [GStreamer Python 1.28.10](https://pypi.org/project/gstreamer-python/1.28.10/) |
| `cuda_nvrtc-windows-x86_64-12.6.20-archive.zip` | Обов’язковий архів NVRTC. Інсталятор сам дістає потрібні бібліотеки з `bin`. [Архів NVIDIA](https://developer.download.nvidia.com/compute/cuda/redist/cuda_nvrtc/windows-x86_64/cuda_nvrtc-windows-x86_64-12.6.20-archive.zip) |
| `NDI 6 Runtime.exe` | Офіційний NDI Runtime 6. Скрипт запускає його інсталятор, якщо NDI 6 Runtime ще відсутній. [NDI Runtime 6](https://ndi.link/NDIRedistV6) |
| `VC_redist.x64.exe` | Visual C++ v14 Redistributable x64. Скрипт встановлює його, якщо на машині ще немає такої самої або новішої версії. [Завантаження з Microsoft](https://aka.ms/vc14/vc_redist.x64.exe) |
| `gst-twolame-1.28.10-win-x64.zip` | Готовий пакет зі `gsttwolame.dll`, `twolame.dll` та ліцензіями в корені. Потрібен для MP2 Dual Mono. |
