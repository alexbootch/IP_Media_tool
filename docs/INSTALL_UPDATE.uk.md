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

Інсталятор автоматично вибирає профіль Ubuntu 24.04 LTS або Ubuntu 26.04 LTS. Для 26.04 вибирай `main` після публікації змін або тег, який уже містить цей профіль. [Перевірка Ubuntu 26.04](UBUNTU_26_04_ACCEPTANCE.uk.md)

Після успішного оновлення в `/opt/ip-media-tool/releases/` залишається каталог активного SHA. Попередній каталог потрібен під час перемикання і перевірки готовності сервісів для відкату в разі збою. Очищення охоплює лише розпізнані каталоги релізів. Якщо раніше встановлена версія знову знадобиться, завантаж її через updater із відповідним тегом.

## Що встановлюється

- Python і системні пакети з профілю Ubuntu. Ubuntu 24.04 використовує системний GStreamer, а Ubuntu 26.04 встановлює окремі версії GStreamer з вихідного коду.
- FastAPI/Uvicorn/Argon2 з репозиторіїв Ubuntu. Компілятор на Ubuntu 26.04 використовується для встановлення GStreamer.
- Root-owned code revision, systemd unit, окремий user ip-media-tool, admin CLI та updater.
- Захищений каталог accounts/sessions/audit; існуючі environment і акаунти зберігаються.

Драйвери DeckLink/NVIDIA встановлює користувач. Інсталяція та стандартне оновлення вмикають запуск вебсервісу й runtime під час завантаження Ubuntu. Перший запуск у поточній сесії та admin bootstrap виконуються за [інструкцією](WEB_AUTH.uk.md). Ручне оновлення відновлює сервіси, які були активні. Медіамаршрути запускаються окремо з графа.

## GStreamer на Ubuntu 26.04

Перший запуск інсталятора збирає фіксовані ревізії GStreamer. Під час наступних оновлень він використовує вже встановлені версії. Обидва сервіси й воркери використовують `/opt/ip-media-tool/gstreamer/1.28.9`. У цьому префіксі є GStreamer, Python-прив’язки, ALSA, DeckLink, SRT і MPEG-TS, JPEG XS (SVT-JPEG-XS 0.9.0), NVCodec, FFmpeg-декодери, x264, x265 та WebRTC. На amd64 інсталятор також перевіряє NDI з каталогу релізу.

GStreamer 1.24.2 встановлюється в `/opt/ip-media-tool/gstreamer/1.24.2` для окремої перевірки H.264 NVENC у 1080i50. Якщо збірка 1.24.2 завершується помилкою, інсталятор повідомляє про неї та продовжує зі збіркою 1.28.9. Вивід `gst-inspect` підтверджує доступність `nvh264enc` на конкретному сервері. Інтерлейс перевіряється на закодованому файлі за `coded-picture-structure=field`.

```bash
ip-media-tool-gstreamer primary gst-inspect-1.0 --version
ip-media-tool-gstreamer primary gst-inspect-1.0 svtjpegxsenc
ip-media-tool-gstreamer primary gst-inspect-1.0 ndi
ip-media-tool-gstreamer legacy gst-inspect-1.0 --version
ip-media-tool-gstreamer legacy gst-inspect-1.0 nvh264enc
```

Якщо H.264 NVENC у 1.24.2 не проходить перевірку, зупини тестову команду й видали додаткову збірку. Збережений параметр вимикає її повторне встановлення під час оновлень. Команда `install-legacy` дозволяє вручну повернути її.

```bash
sudo ip-media-tool-gstreamer remove-legacy
```

### Перехід зі старої інсталяції на Ubuntu 26.04

Зупини обидва сервіси. Перевір `systemctl cat ip-media-tool ip-media-tool-runtime`. Якщо раніше вручну додавав `EnvironmentFile=/etc/ip-media-tool/gstreamer-1.28.9.env`, прибери цей запис з відповідного drop-in, зберігши інші налаштування. Інсталятор встановить нові збірки після ручного очищення.

```bash
sudo systemctl stop ip-media-tool ip-media-tool-runtime &&
sudo flock -n /run/lock/ip-media-tool-gstreamer.lock bash -e <<'BASH'
for dir in /opt/ip-media-tool/gstreamer /opt/gstreamer/1.28.9; do
    [[ -e "$dir" || -L "$dir" ]] || continue
    if [[ ! -d "$dir" || "$(realpath -e -- "$dir")" != "$dir" ]] || mountpoint -q -- "$dir"; then
        printf 'Unexpected runtime path: %s\n' "$dir" >&2
        exit 1
    fi
    rm -rf --one-file-system -- "$dir"
done
ndi_plugin=/usr/lib/x86_64-linux-gnu/gstreamer-1.0/libgstndi.so
ndi_config=/etc/ld.so.conf.d/ip-media-tool-ndi.conf
if [[ "$(readlink -- "$ndi_plugin" 2>/dev/null || true)" == /opt/ip-media-tool/current/lib/gstreamer-1.0/libgstndi.so ]]; then
    rm -- "$ndi_plugin"
fi
if [[ -f "$ndi_config" && ! -L "$ndi_config" ]] &&
    cmp -s -- "$ndi_config" <(printf '%s\n' /opt/ip-media-tool/current/lib/ndi); then
    rm -- "$ndi_config"
    ldconfig
fi
BASH
```

Для системної 1.28.2 спершу переглянь план APT. На тестовому сервері APT також запропонував видалити `packagekit` і `software-properties-common`. Підтверджуй транзакцію лише якщо погоджуєш увесь список видалення.

```bash
mapfile -t gst1282 < <(
  dpkg-query -W -f='${db:Status-Abbrev}\t${binary:Package}\t${Version}\t${source:Package}\n' |
    awk -F '\t' '$1 ~ /^ii/ && $3 ~ /^([0-9]+:)?1\.28\.2([+~.-]|$)/ &&
      $4 ~ /^(gstreamer1\.0|gst-plugins-(base|good|bad|ugly)1\.0|gst-libav1\.0)$/ {print $2}'
)
if ((${#gst1282[@]})); then sudo apt-get --simulate purge "${gst1282[@]}"; fi
```

Якщо весь список видалення погоджений, у тому самому терміналі виконай `sudo apt-get purge "${gst1282[@]}"`. Після публікації змін запусти інсталяцію та сервіси. Запусти свій граф і перевір SDI та NDI.

```bash
ip-media-tool-update && sudo systemctl start ip-media-tool-runtime ip-media-tool
```

## NDI runtime

На Ubuntu amd64 інсталятор бере **gst-plugin-ndi 0.15.4** з архіву коміту й додає **NDI runtime 6.4.0** із перевіреного архіву виробника. Під час першого завантаження runtime запусти інсталятор у терміналі й прийми умови в офіційному інсталяторі NDI. Для наступних ручних оновлень обидва бінарники переходять в активний реліз, а runtime тієї самої версії повторно використовується після звірки SHA-256. [Пакування NDI-плагіна](../packaging/gstreamer/linux-amd64/README.md) · [Офіційна сторінка NDI SDK](https://ndi.video/for-developers/ndi-sdk/download/)

У каталозі `/opt/ip-media-tool/current/lib/ndi/` файл `libndi.so.6.4.0` містить бібліотеку, а `libndi.so.6` є символічним посиланням на нього. Інсталятор перевіряє SHA-256 завантаженого архіву й бібліотеки та завантажує бібліотеку і плагін від імені сервісного користувача перед перемиканням релізу. Якщо виробник замінить архів за своєю адресою, перевірка зупинить встановлення перед перемиканням.

На Ubuntu 26.04 шлях до плагіна передається збірці 1.28.9 під час запуску. Інсталятор перевіряє всі чотири елементи NDI від імені `ip-media-tool` перед перемиканням. На Ubuntu 24.04 плагін реєструється в системному каталозі GStreamer, а бібліотека NDI додається до кешу системного компонувальника. Якщо перевірка завершується помилкою, інсталятор зберігає попередній реліз і відновлює системні записи, які встиг змінити.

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
