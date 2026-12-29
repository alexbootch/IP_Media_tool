# Інсталяція та оновлення через GitHub

Оновлено: 2026-11-19. Написано installer/updater для web application, auth і user management. Локальні виконання й тести не проводилися.

## Поточний інтерфейс

Основний сценарій — [публічний main installer](PUBLIC_INSTALL.uk.md):

```bash
curl -fL https://raw.githubusercontent.com/alexbootch/IP_Media_tool/main/install.sh -o /tmp/ip-media-tool-install.sh && sudo bash /tmp/ip-media-tool-install.sh
```

Подальші оновлення:

```bash
ip-media-tool-update
```

Windows/VS Code -> ручний commit/push -> public main -> ручний updater на Ubuntu. На сервері немає Git login, PAT чи deploy keys. Новий release після кожної зміни не потрібний. Updater фіксує SHA, завантажує installer і archive саме цього commit. Stable/version — опціональні режими.

Адміністратор може натиснути **Оновити програму** в шапці вебінтерфейсу та підтвердити запуск, якщо доступна зміна для Linux. Вебінтерфейс і команда оновлення отримують SHA `main` і дерева встановленого та нового комітів через Git HTTPS. Для відбору використовується `update-manifest.json` з нового коміту. Якщо змінилися лише файли Windows, сервіси Linux продовжать роботу. Під час активації нового SHA вони перезапустяться, а медіаноди потрібно буде запустити вручну. Помилки перевірки з вебінтерфейсу пишуться в `/opt/ip-media-tool/logs/web.log`, а хід установлення — в `/opt/ip-media-tool/logs/update.log`.

Звичайний апдейт з `main` завантажує лише нові або змінені файли для Linux і повторно використовує решту з активного релізу. Підготовка системних залежностей запускається лише при зміні списку пакетів для встановленої версії Ubuntu, скриптів підготовки залежностей або файлів комплекту GStreamer. Перше встановлення, `--base-only` і встановлення явно вибраного релізу використовують інсталятор.

Щоб перейти зі старого оновлювача на Git HTTPS, один раз після публікації виконай [команду переходу](PUBLIC_INSTALL.uk.md#перше-встановлення-або-перехід-зі-старого-оновлювача). Потім оновлення знову доступні через вебінтерфейс або `ip-media-tool-update`.

Інсталятор автоматично вибирає профіль Ubuntu 24.04 LTS або Ubuntu 26.04 LTS. Для 26.04 вибирай `main` після публікації змін або тег, який уже містить цей профіль. [Перевірка Ubuntu 26.04](UBUNTU_26_04_ACCEPTANCE.uk.md)

Після успішного оновлення в `/opt/ip-media-tool/releases/` залишається каталог активного SHA. Попередній каталог потрібен під час перемикання і перевірки готовності сервісів для відкату в разі збою. Очищення охоплює лише розпізнані каталоги релізів. Якщо раніше встановлена версія знову знадобиться, завантаж її через updater із відповідним тегом.

## Що встановлюється

- Python, FastAPI, Uvicorn, Argon2 і системні пакети з профілю Ubuntu.
- Ubuntu 24.04 використовує системний GStreamer. На Ubuntu 26.04 amd64 інсталятор ставить готові пакети GStreamer 1.28.9 та 1.24.2 із GitHub Releases через APT.
- Root-owned code revision, systemd unit, окремий user ip-media-tool, admin CLI та updater.
- Захищений каталог accounts/sessions/audit; існуючі environment і акаунти зберігаються.

Драйвери DeckLink/NVIDIA встановлює користувач. Інсталяція та стандартне оновлення вмикають запуск вебсервісу й runtime під час завантаження Ubuntu. Перший запуск у поточній сесії та admin bootstrap виконуються за [інструкцією](WEB_AUTH.uk.md). Ручне оновлення відновлює сервіси, які були активні. Медіамаршрути запускаються окремо з графа.

## GStreamer на Ubuntu 26.04

Обидва сервіси й воркери використовують пакет `ip-media-tool-gstreamer-1289` версії `1.28.9-1` у `/opt/ip-media-tool/gstreamer/1.28.9-1`. Він містить Python GI, ALSA, DeckLink, SRT, MPEG-TS, JPEG XS (SVT-JPEG-XS 0.9.0), NVCodec, gst-libav, AOM, x264, x265, WebRTC і NDI-плагін. Інсталятор завантажує пакет і файл `SHA256SUMS` з фіксованого GitHub Release, звіряє SHA-256 і дає APT встановити залежності для запуску. Наступні оновлення застосунку використовують уже встановлений пакет.

### Збірка й публікація `.deb`

1. У GitHub Actions вручну запусти **Build GStreamer deb** і вибери `1.28.9` або `1.24.2`. Workflow збирає вибраний пакет на Ubuntu 26.04 amd64. Другий runner встановлює готовий пакет і перевіряє плагіни цієї збірки. Для 1.28.9 він також перевіряє Python GI й реєстрацію NDI. Реальний сигнал і можливості NVENC перевіряй на сервері.
2. Після успіху завантаж і розпакуй артефакт. Опублікуй відповідний `.deb` і `SHA256SUMS` у публічному GitHub Release. Познач реліз як **pre-release**, щоб `ip-media-tool-update --channel stable` далі знаходив реліз застосунку.
3. Запусти `ip-media-tool-update` на сервері. Звичайні зміни застосунку не потребують нової збірки `.deb`. Для змін у складі GStreamer підвищуй ревізію пакета й публікуй новий тег.

| Артефакт GitHub Actions | Файл | Тег GitHub Release |
| --- | --- | --- |
| `gstreamer-1.28.9-1-ubuntu26.04-amd64` | `ip-media-tool-gstreamer-1289_1.28.9-1_amd64.deb` | `gstreamer-1.28.9-1` |
| `gstreamer-1.24.2-1-ubuntu26.04-amd64` | `ip-media-tool-gstreamer-1242_1.24.2-1_amd64.deb` | `gstreamer-1.24.2-1` |

### Перевірка на сервері

```bash
ip-media-tool-gstreamer primary gst-inspect-1.0 --version
ip-media-tool-gstreamer primary gst-inspect-1.0 svtjpegxsenc
ip-media-tool-gstreamer primary gst-inspect-1.0 ndi
```

### Додаткова версія 1.24.2

Інсталятор ставить пакет 1.24.2 у `/opt/ip-media-tool/gstreamer/1.24.2-1` для окремого тесту H.264 NVENC. Якщо пакет недоступний, інсталятор повідомляє про це й продовжує з 1.28.9. Окреме встановлення або повторне ввімкнення — `sudo ip-media-tool-gstreamer install-legacy`. Для тесту запускай `ip-media-tool-gstreamer legacy gst-launch-1.0 ...` і перевіряй `coded-picture-structure=field` у закодованому файлі. Видалення вимикає повторне встановлення 1.24.2 під час оновлень.

```bash
sudo ip-media-tool-gstreamer remove-legacy
```

### Перехід зі старої інсталяції на Ubuntu 26.04

Можна встановити `.deb` поруч із попередньою ручною збіркою. `ip-media-tool-update` переведе сервіси на новий префікс. Після перевірки SDI та NDI стару збірку можна прибрати вручну з її точного каталогу `/opt/ip-media-tool/gstreamer/1.28.9` або `/opt/gstreamer/1.28.9`. Якщо сервіси мали ручний drop-in зі старим `EnvironmentFile`, прибери саме цей запис. Для видалення пакетної збірки використовуй APT, оскільки файли `/opt/ip-media-tool/gstreamer/1.28.9-1` належать `dpkg`.

## NDI runtime

На Ubuntu amd64 використовується **gst-plugin-ndi 0.15.4**. На 26.04 плагін входить до `.deb`, на 24.04 його бере інсталятор з архіву коміту. **NDI runtime 6.4.0** інсталятор додає з перевіреного архіву виробника. Під час першого завантаження runtime запусти інсталятор у терміналі й прийми умови в офіційному інсталяторі NDI. Runtime тієї самої версії повторно використовується після звірки SHA-256. [Пакування NDI-плагіна](../packaging/gstreamer/linux-amd64/README.md) · [Офіційна сторінка NDI SDK](https://ndi.video/for-developers/ndi-sdk/download/)

У каталозі `/opt/ip-media-tool/current/lib/ndi/` файл `libndi.so.6.4.0` містить бібліотеку, а `libndi.so.6` є символічним посиланням на нього. Інсталятор перевіряє SHA-256 завантаженого архіву й бібліотеки та завантажує бібліотеку і плагін від імені сервісного користувача перед перемиканням релізу. Якщо виробник замінить архів за своєю адресою, перевірка зупинить встановлення перед перемиканням.

На Ubuntu 26.04 інсталятор перевіряє всі чотири елементи NDI з пакетної збірки від імені `ip-media-tool` перед перемиканням. На Ubuntu 24.04 плагін реєструється в системному каталозі GStreamer, а бібліотека NDI додається до кешу системного компонувальника. Якщо перевірка завершується помилкою, інсталятор зберігає попередній реліз і відновлює системні записи, які встиг змінити.

## Журнали

Спільна тека `/opt/ip-media-tool/logs/` лежить поруч із `current` і зберігається під час оновлень.

Група `ip-media-tool-logs` має доступ до читання журналів. Інсталятор додає до неї користувача, який виконав оновлення через `sudo`. Щоб файловий менеджер або SFTP отримав нову групу, відкрий новий SSH-сеанс. Якщо оновлення запускалося безпосередньо з облікового запису root, групу можна додати командою `sudo usermod -aG ip-media-tool-logs ІМʼЯ_КОРИСТУВАЧА`.

| Файл | Вміст |
| --- | --- |
| `runtime.log` | Runtime, запуск воркерів і системні повідомлення GStreamer/DeckLink |
| `web.log` | Вебсервіс, API і перевірки обладнання |
| `nodes/<назва>--<UUID>.log` | Текстовий журнал ноди. Один рядок на подію з часом UTC, рівнем і повідомленням. UUID є в імені файла |
| `audit/web.jsonl`, `audit/admin.jsonl` | Події авторизації, адміністрування та керування з браузера чи консолі |
| `install.log`, `update.log` | Вивід повної інсталяції та ручного оновлення |

```bash
ls -l /opt/ip-media-tool/logs/nodes/
tail -F /opt/ip-media-tool/logs/runtime.log
```

У браузері кнопка **Журнал** показує ті самі рядки, що й файл. Під час старту runtime переводить JSON-історію наявних нод і її ротації у текстовий формат. Перейменування ноди переносить її журнал і резервні файли. Видалення ноди залишає її історію на диску. Файли нод і аудиту ротуються застосунком. Для файлів сервісів, інсталяції та оновлень застосовується системний logrotate.

## Старі каталоги на сервері

Поточні шляхи застосунку — `/opt/ip-media-tool`, `/etc/ip-media-tool` і `/var/lib/ip-media-tool`. При створенні сервісного користувача інсталятор задає домашній каталог `/var/lib/ip-media-tool`. Якщо на сервері є `/opt/converter` або `/home/ip-media-tool`, перевір їх окремо перед архівуванням чи видаленням:

```bash
getent passwd ip-media-tool
sudo grep -RIlF -- '/opt/converter' /etc/systemd/system /usr/lib/systemd/system
sudo ls -la /opt/converter /home/ip-media-tool
```

## Подальші вимоги до stable delivery

Це майбутні задачі, а не готові можливості поточного installer:

- Signed bundles, незалежна початкова довіра, dependency BOM та compatibility manifest.
- Перевірені release pins Python/GStreamer/plugins, відтворюваний Linux build.
- Backup accounts/node configs, versioned migrations і power-loss recovery journal.
- Bounded application health checks, узгоджений code/config rollback та попередній сумісний runtime.
- Окремий maintenance path для driver/kernel/несумісних shared-library змін.
- Install/update/rollback приймання на Linux користувачем; локальні tests/builds заборонені.

Зараз є лише спроба code-pointer rollback при помилці systemctl restart. OS packages і accounts не відкочуються, міграцій accounts ще немає. Успішне завантаження файлів не є підтвердженням працездатності програми; її перевіряє користувач на сервері.
