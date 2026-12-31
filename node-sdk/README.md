# Node SDK · public interface v1

Python lifecycle API реалізований у `src/converter/node_sdk/`; supervisor — окремий `converter.runtime` service. Форми SDI використовують JavaScript API нижче. [Реалізація, межі й ручний запуск](../docs/WORKER_RUNTIME.uk.md) · [NODE_STANDARD](../docs/NODE_STANDARD.uk.md) · [schemas/v1](../schemas/v1/README.md)

## Python worker

Клас `Worker` наслідує SDK `NodeWorker`. Всі lifecycle methods async; локальні обчислювальні helpers можуть бути sync. SDK створює worker через `Worker(context)`; context передає перевірений config, node/instance IDs, logger, IPC, contract/resource services і cancellation. Worker не керує supervisor.

| Метод | Семантика |
| --- | --- |
| `validate_config(self, config)` | Без доступу до заліза й запуску pipeline; повертає список структурних validation issues. SDK уже перевірив JSON schemas. Не змінює config. |
| `start(self)` | Починає налаштування протоколу/pipeline, повертається після встановлення обробників подій. Не чекає сигнал нескінченно; готовність публікується через status окремо. |
| `stop(self)` | Ідемпотентно звільняє власні handles/subscriptions/pipeline до stop timeout; cancellation завжди поважається. |
| `get_status(self)` | Повертає поточний NodeStatus snapshot без hardware rescan чи блокування на мережі. Побічних дій немає. |
| `on_contract(self, local_port_id, contract)` | Для consumer: отримує snapshot або новий контракт від SDK. `None` означає відкликання джерела. SDK відсіює старі instances/revisions; worker перевіряє підтримку формату. Producer без consumer ports використовує стандартний no-op SDK. |
| `on_output_demand(self, active_ports)` | За `worker.output_demand: true` отримує набір локальних виходів, до яких підключені активні воркери, включно з тими, що очікують джерело. Початковий стан порожній. Воркер сам керує публікацією виходів. |

SDK context надає `publish_status(status)`, `set_state(state, error=None)`, `create_shm_generation(...)` та `open_shm(contract)`. Публікація й відкликання контракту виконуються через покоління кільця. Producer із required output оголошує `running` після підтвердженої публікації. Consumer отримує `on_contract(local_port_id, contract)` або `None` при відкликанні. `config` та `status_snapshot()` повертають detached копії; `cancelled` — asyncio Event, `logger.event(event_code)` — журнал подій. `get_secret(secret_ref)` повертає `dependency_unavailable`, доки broker не реалізовано. [Опис SHM та ручна перевірка](../docs/SHM_TRANSPORT.uk.md).

`input_port_groups` у manifest задає нумеровані входи. Кількість визначається полем налаштувань `count_setting` або значенням `default_count` і не перевищує `count`. `context.ports` містить лише ввімкнені входи. Типово вони обов’язкові, а з `required: false` старт дозволено без їх підключення. Параметр `collapsible` у `input_port_groups` і `output_port_groups` дозволяє згортати групу портів у графі зі збереженням з’єднань.

`hot: true` у `input_port_groups` дозволяє змінювати з’єднання всіх увімкнених входів групи під час роботи. `hot_setting` дозволяє вказати список окремих входів через налаштування. SDK передає ці ID у `context.live_inputs`. Runtime зберігає зміни з’єднань із перевіркою ревізії й надсилає поточний контракт або `None` через `on_contract`. Воркер отримує свій конфіг і ревізію запуску в `context.config`.

`worker.source_names: true` у manifest додає назви підключених нод до підписки. `context.input_source_names` надає доступну лише для читання відповідність ID локального входу та назви джерела. Назва може оновитися без зміни медіаконтракту й виклику `on_contract`.

`worker.live_settings` у manifest оголошує ключі `settings`, які можна зберігати під час роботи. Runtime перевіряє весь конфіг і надсилає знімок оголошених полів. Воркер читає його через `context.live_settings`. `context.config` лишається знімком запуску.

`create_shm_reference_generation()` підтримує посилання на відеокільце разом із власними аудіокільцями через `owned_audio`, `buffers` та `audio_order`. Власний звук використовує часовий домен відео. Runtime перевіряє фізичні заголовки власних кілець і залежності посилань окремо. `open_shm(contract, endpoints=...)` відкриває вказані кільця, а `read_timing(endpoint_id)` читає заголовок останнього кадру без медіаданих.

Resource leases надає runtime через context після центральної перевірки; worker не має власної глобальної таблиці бронювань. У `resource_bindings` для DeckLink модуль може оголосити `"profile": { "setting": "profile", "default": "two-sub-devices-half" }`. Runtime читає значення з вказаного поля конфігу, застосовує профіль перед запуском і бронює порт за persistent ID. Значення `default` залишає активний профіль плати. Контракт та status — immutable snapshots для споживачів. Worker не змінює вкладені об’єкти вже опублікованого snapshot.

## Стани

```text
stopped → starting → waiting_source / waiting_signal / running
starting / waiting_source / waiting_signal / running → error
running → waiting_source / waiting_signal
waiting_source / waiting_signal → running
starting / waiting_source / waiting_signal / running / error → stopping → stopped
```

Перехід між waiting_source і waiting_signal допустимий. `waiting_source` — немає готового upstream contract/transport; `waiting_signal` — зовнішнє джерело не дає узгодженого медіасигналу. Очікування не означає restart loop. Прямий `error → starting` не застосовується: supervisor завершує старий instance, потім запускає новий. Кожне оновлення status збільшує `status_revision` у межах instance.

Команди runtime: `start`, `stop`, `get_status`, `resync`. Зміна налаштувань — окрема control-plane операція з config revision і погодженим restart, не команда довільного Python/shell виконання. IPC envelope: [ipc-message.schema.json](../schemas/v1/ipc-message.schema.json). `ack` підтверджує прийняття команди, а не готовий медіатракт. Runtime валідує peer credentials, session/instance identity, порядок подій і ownership, не лише JSON.

Для журналу ноди воркер викликає `context.journal_event(event_code, title, message)` у своєму event loop. Код має починатися з `<node-type>.`. Нода формує заголовок і повідомлення без адрес клієнтів, Stream ID, URL із секретами та інших конфіденційних параметрів. SDK передає події з обмеженої черги через IPC під час heartbeat. Щоб додати пояснення до стандартного запису про зміну стану, воркер передає `transition_message` в `publish_status()`. Пояснення належить лише цьому переходу й не зберігається у зведеному статусі.

## JavaScript UI

Для прев’ю або статистики модуль може експортувати `mountCard(container, { config, request, viewState })`. Оболонка передає авторизований `request` і тимчасовий `viewState`. Необов’язковий метод `updateVisibility(visible)` призупиняє стримінг, коли вкладка або робочий простір приховані. Панель завершує власні запити в `unmount()`. Налаштування зберігаються через форму в діалозі ноди.

Необов’язковий `updateStatus(worker)` отримує поточний зведений стан активної ноди з `/api/workers`, зокрема `worker.metrics` за схемою статусу воркера. Коли нода не в стані `running` або runtime недоступний, оболонка передає `null`. Картка сама вибирає й відображає потрібні метрики.

`ui.js` експортує `mount(container, context)`. Повернене значення — controller з методами `updateConfig(config)`, `updateCapabilities(capabilities)` та `unmount()`. Кожна функція/метод має JSDoc. Context містить node ID і API оболонки; жодного імпорту UI іншої ноди.

`mount` повертає controller синхронно, а асинхронні запити обробляються з явним станом завантаження/помилки. `unmount` ідемпотентно знімає listeners, скасовує власні запити й таймери. Оновлення старого request не змінює новий/видалений instance. Методи update не переписують незбережені поля форми.

У діалозі графа controller реалізує також `readSettings()`, який повертає поточні поля модуля для перевірки та збереження оболонкою. `updateConfig(null)` задає початкові значення нової ноди. Активні конфи відкриваються з `context.readOnly`; зміни status і capabilities надходять окремо від draft.

Спільна оболонка зберігає config через versioned API, перевіряє права і надає кнопки lifecycle. Plugin UI визначає протокольні поля та їхній виклад. CSS підключає оболонка з manifest, один раз на тип; instance isolation забезпечують локальні DOM queries, root scope і IDs з UUID.

Модуль без налаштувань може задати `ui.show_settings: false`. Після перетягування така нода створюється відразу з порожніми `settings`, якщо її схема їх допускає. `ui.show_info: false` прибирає кнопку інформації про сесію з картки.

Модуль може експортувати `sessionRows(detail, { formatNumber, formatBytes })`, щоб повернути власні рядки статистики як масив пар `[підпис, значення]`. Оболонка показує ці рядки разом зі спільними станами, ресурсами та лічильниками SHM.

Контролер `mountCard` може реалізувати `mountInput(row, { port, sourceName })` для додаткових елементів біля входу. Оболонка викликає цей метод при побудові рядка порту та передає `saveSettings(patch)` у контекст `mountCard` для збереження полів із перевіркою ревізії.

WebRTC-модуль може оголосити `ui.player_overlay: true` і додати публічні `player.js` та `player.css`. Воркер передає `player_overlay` у відповіді `offer` та оновлює дані у `keepalive`. Плеєр викликає `mountPlayerOverlay(video, data)` та використовує методи `update(data)` і `unmount()` поверненого контролера.

У `manifest.json` модуль оголошує `session_counters` як масив імен числових метрик, які треба накопичувати між перезапусками в межах сесії. Воркер публікує для них невід’ємні цілі значення, відлічені від старту процесу. Runtime рахує приріст між знімками й починає відлік приросту заново для нового процесу. Метрики поза списком доступні в поточному статусі воркера.

Модуль оголошує прев’ю в `manifest.json`, наприклад `"preview": { "worker_path": "preview_worker.py", "source_port_id": "out" }`. `worker_path` вказує на Python-скрипт усередині каталогу модуля, а `source_port_id` — на його вихід `raw_av`. Сервіс запускає скрипт на вимогу з кореня поточного релізу й передає ID ноди та шлях до сокета runtime. Воркер прев’ю отримує медіаконтракт через `preview_source` і передає MJPEG та показники аудіометрів через стандартний вихід.

Для змінної кількості однорідних виходів модуль декларує `output_port_groups` із полями `id_prefix`, `name`, `contract_type` та `count`. Наприклад, префікс `audio-` дає порти `audio-01`, `audio-02` тощо. Реєстр надає їх SDK й перевірці графа як необов’язкові порти зі стабільними ID. Граф показує опубліковані порти й залишає видимими порти, на які є збережені з’єднання.

Приватні Unix-сокети нода оголошує в `worker.sockets` як відповідність імені точки доступу та імені файлу `.sock`. Воркер отримує шлях усередині каталогу свого екземпляра через `context.socket_path(endpoint)`. Сервіс одержує його через приватну RPC-команду `worker_socket(node_id, endpoint)`, коли воркер працює й сокет належить службовому користувачу. TCP/UDP-порти та прикладний протокол цього сокета визначає модуль і його HTTP-обробник.
