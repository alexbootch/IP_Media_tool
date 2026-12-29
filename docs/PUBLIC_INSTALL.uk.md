# Публічна інсталяція та ip-media-tool-update

Основний канал — публічна гілка `main`. Інсталятор додає системний пакет Git через APT, якщо його бракує. Для доступу до репозиторію достатньо HTTPS.

## Перше встановлення або перехід зі старого оновлювача

Після ручного commit/push розробником:

```bash
installer=$(mktemp) &&
  curl -fL https://raw.githubusercontent.com/alexbootch/IP_Media_tool/main/install.sh -o "$installer" &&
  sudo bash "$installer" --restart-running
```

Інсталятор отримує конкретний SHA через Git HTTPS і завантажує архів цього коміту. Наступні push у `main` не змінять файли поточної інсталяції. Параметр `--restart-running` зупиняє й відновлює активні сервіси під час переходу. Медіаноди після цього запускаються вручну. Для Ubuntu 26.04 amd64 інсталятор за потреби завантажує фіксований `.deb` GStreamer і його контрольну суму із GitHub Releases. [Збірка й публікація пакета GStreamer](INSTALL_UPDATE.uk.md#збірка-й-публікація-deb)

Встановлюються web application code, systemd unit, ip-media-tool-admin і ip-media-tool-update. Перший admin створюється вручну, web service спочатку не запускається й не вмикається на reboot. Команди першого запуску — у [WEB_AUTH.uk.md](WEB_AUTH.uk.md).

## Наступні оновлення

```bash
ip-media-tool-update
```

Після push оновлювач порівнює дерева встановленого коміту й `main` за правилами `update-manifest.json`. Він завантажує змінені файли для Linux і збирає новий реліз із них та файлів активної версії. Якщо змінилися вхідні файли підготовки залежностей, оновлювач запускає відповідний етап із підготовленим релізом. За потреби оновлювач запитує пароль локального `sudo`. Перед перемиканням він зупиняє активний вебсервіс, потім runtime, а після перемикання відновлює ці служби у зворотному порядку. Ноди запускаються окремо вручну. Акаунти, сесії та серверні налаштування зберігаються поза каталогом коду.

Додаткові режими: --check (лише порівняння SHA), --channel stable, --version vX.Y.Z, --base-only (OS prerequisites/updater без встановлення web app). Stable tag має містити новий application installer; старі prerequisite-only tags не підходять.

## Зберігання й межі

Code revisions: /opt/ip-media-tool/releases/<sha>; active pointer: /opt/ip-media-tool/current; встановлений SHA: /var/lib/ip-media-tool/installed-revision. Користувачі: /var/lib/ip-media-tool/security; environment: /etc/ip-media-tool/environment.

Перед перемиканням перевіряються системні залежності. Якщо активація або запуск служб завершується помилкою, updater намагається повернути попереднє посилання, systemd units, команди та стан служб. Перевірка запуску використовує стан systemd. Приймання застосунку проводиться окремо на Linux.

Якщо термінал був відкритий у каталозі `current` до оновлення, поточний каталог процесу може лишитися прив’язаним до старого коміту. Перед запуском сценарію виконай `cd -P /opt/ip-media-tool/current`.

Main доставка покладається на GitHub HTTPS та контроль commit/push. Source archive не має незалежного підпису. NDI packages і медіаноди ще не готові; web installation незалежна від них. Жодних медіапайплайнів installer не запускає.

## Опціональні релізи

Власник може вручну запускати workflow Publish IP Media Tool release після серверного приймання. Це не потрібно для звичайного main update й не запускає deployment на Ubuntu. Visibility, commit, push і release publication залишаються діями власника.
