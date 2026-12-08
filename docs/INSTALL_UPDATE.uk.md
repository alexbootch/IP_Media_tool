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

- Python, GStreamer/GI та OS packages з package list.
- FastAPI/Uvicorn/Argon2 з Ubuntu packages, без frontend build і server compiler toolchain.
- Root-owned code revision, systemd unit, окремий user ip-media-tool, admin CLI та updater.
- Захищений каталог accounts/sessions/audit; існуючі environment і акаунти зберігаються.

Драйвери DeckLink/NVIDIA встановлює користувач. Інсталяція та стандартне оновлення вмикають запуск вебсервісу й runtime під час завантаження Ubuntu. Перший запуск у поточній сесії та admin bootstrap виконуються за [інструкцією](WEB_AUTH.uk.md). Ручне оновлення відновлює сервіси, які були активні. Медіамаршрути запускаються окремо з графа.

## NDI runtime

На Ubuntu amd64 інсталятор бере **gst-plugin-ndi 0.15.4** з архіву коміту й додає **NDI runtime 6.4.0** із перевіреного архіву виробника. Під час першого завантаження runtime запусти інсталятор у терміналі й прийми умови в офіційному інсталяторі NDI. Для наступних ручних оновлень обидва бінарники переходять в активний реліз, а runtime тієї самої версії повторно використовується після звірки SHA-256. [Пакування NDI-плагіна](../packaging/gstreamer/linux-amd64/README.md) · [Офіційна сторінка NDI SDK](https://ndi.video/for-developers/ndi-sdk/download/)

У каталозі `/opt/ip-media-tool/current/lib/ndi/` файл `libndi.so.6.4.0` містить бібліотеку, а `libndi.so.6` є символічним посиланням на нього. Інсталятор перевіряє SHA-256 завантаженого архіву й бібліотеки та завантажує бібліотеку і плагін від імені сервісного користувача перед перемиканням релізу. Якщо виробник замінить архів за своєю адресою, перевірка зупинить встановлення перед перемиканням.

Після публікації коміту виконай `ip-media-tool-update`. Інсталятор реєструє плагін у системному каталозі GStreamer і додає бібліотеку до кешу системного компонувальника. Під час оновлення він сам запускає `gst-inspect-1.0 ndi` від імені `ip-media-tool` зі стандартним пошуком GStreamer і перевіряє всі чотири елементи. Якщо перевірка завершується помилкою, інсталятор відновлює попередній реліз і системні записи. Успішна перевірка залишає повідомлення `NDI ready` у журналі оновлення.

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
