# NDI discovery та groups

Пошук джерел використовує провайдер `ndideviceprovider` із gst-plugin-ndi. Discovery Server, групи та взаємодія з mDNS належать до NDI runtime, який використовує плагін.

## Разовий пошук джерел

`POST /api/ndi/discover` доступний адміністратору й оператору. Запит із браузера використовує поточну сесію і CSRF-токен. Майбутній NDI Input викликатиме його при відкритті вибору джерела або явному оновленні списку. Кожен виклик створює окремий процес із власним тимчасовим `ndi-config.v1.json`. Провайдер збирає результати 5 секунд. Загальний ліміт процесу — 12 секунд. Одночасно доступні два пошуки. Після повернення результату процес завершується. Фонового опитування й спільного кешу джерел немає.

Тіло запиту для mDNS і Discovery Server в одному пошуку:

```json
{
  "discovery_server_enabled": true,
  "discovery_servers": ["ndi-discovery.example:5959"],
  "receive_groups": ["Public", "Studio"]
}
```

Порожній об’єкт `{}` запускає пошук через mDNS у групі `Public`. При вимкненому Discovery Server список адрес у чернетці можна зберігати. Відповідь містить `sources` з точними `ndi_name` та `url_address` (або `null`, якщо адресу не повідомлено) і прапор `truncated`, якщо знайдено понад 512 джерел. Порожній список є валідним результатом пошуку.

Модуль можна перевірити вручну на Ubuntu від імені сервісного користувача:

```bash
cd /opt/ip-media-tool/current
sudo -H -u ip-media-tool env PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 -c 'import json; from converter.ndi.discovery import discover_sources; print(json.dumps(discover_sources({}), ensure_ascii=False, indent=2))'
```

## Конфігурація процесу

На Linux NDI читає `$HOME/.ndi/ndi-config.v1.json`. Змінна `NDI_CONFIG_DIR`, задана до ініціалізації бібліотеки, дозволяє вибрати інший каталог конфігурації. Linux runtime також потребує Avahi libraries та avahi-daemon для відповідного discovery шляху. [NDI platform considerations](https://docs.ndi.video/all/developing-with-ndi/sdk/platform-considerations).

Для Converter постійні discovery_server_enabled, discovery_servers та відповідні receive_groups/send_groups зберігаються у конфігу кожної ноди. Вмикання сервера для входу і виходу незалежне. Перед запуском worker runtime service генерує службовий ndi-config.v1.json у `/run/converter/nodes/<node-id>/ndi/` та задає NDI_CONFIG_DIR лише цьому процесу. Службовий файл відновлюється з node config; окремим джерелом налаштувань він не є. Це спосіб ізоляції звичайних процесів, який ще потрібно перевірити з обраною версією NDI runtime/plugin.

Глобальний NDI конфіг користувача сервісу не переписується нодами. Зміна discovery/groups передбачає контрольований перезапуск відповідного worker і його discovery context; hot reload не обіцяється.

GStreamer device provider створює стандартний NDI finder, а sink — NDI sender. Налаштування застосовуються до ініціалізації runtime. [Device provider у gst-plugin-ndi 0.15.4](https://github.com/GStreamer/gst-plugins-rs/blob/0.15.4/net/ndi/src/device_provider/imp.rs) · [NDI sink у gst-plugin-ndi 0.15.4](https://github.com/GStreamer/gst-plugins-rs/blob/0.15.4/net/ndi/src/ndisink/imp.rs)

## Одночасний mDNS і Discovery Server

Вимога користувача: одночасні mDNS і Discovery Server потрібні для пошуку входів, коли сервер увімкнений у відповідній ноді. Для входу без сервера залишається локальний mDNS. NDI документує об'єднання результатів для receiver; sender з налаштованим сервером уникає mDNS. [NDI configuration](https://docs.ndi.video/all/developing-with-ndi/sdk/configuration-files).

Вихід використовує Discovery Server або mDNS відповідно до власного discovery_server_enabled. Подвійне оголошення виходу не потрібне. Якщо сервер вимкнено, у згенерованому runtime config явно задається порожній networks.discovery, щоб не успадкувати налаштування іншого контексту. Якщо сервер увімкнено, список адрес обов'язковий. Збережений список адрес у node config можна залишити для повторного вмикання.

Каталог UI для входу має використовувати той самий ефективний NDI config, що й відповідна нода. Якщо discovery виконує окремий helper process, йому також задається цей NDI_CONFIG_DIR. Один глобальний finder не підходить для незалежних конфігурацій нод. Ця модель не потребує двох різних NDI-конфігурацій усередині одного процесу.

## Критерії приймання

- При ввімкненому сервері джерело, доступне лише через mDNS, і джерело, доступне лише через сервер, присутні в одному контексті пошуку входу; при вимкненому сервері контекст його не використовує.
- Те саме джерело не дублюється в UI; походження результату не вигадується, якщо finder його не повідомляє.
- Receive groups фільтрують пошук, send groups задають належність виходу; різні ноди не змінюють налаштування одна одної.
- Відмова сервера не вимикає доступний локальний discovery; каталог оновлюється після відновлення сервера.
- Перевірено всі чотири комбінації вмикання сервера на input/output; зміна конфігурації однієї ноди не впливає на іншу. Подвійне оголошення виходу не входить у вимоги.

Разовий пошук можна перевірити вже зараз. Сценарії, які потребують NDI Input або Output, виконуються після реалізації відповідних нод.
