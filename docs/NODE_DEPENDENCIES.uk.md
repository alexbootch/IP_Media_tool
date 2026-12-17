# Карта залежностей нод IP Media Tool

Статичний аудит ревізії `69b991d` від 2026-12-17. Перевірено 13 модулів із маніфестами в `plugins/`, їхні воркери, форми, CSS, схеми, спільні модулі й точки інтеграції з оболонкою. Порожні каталоги без маніфестів до переліку не входять.

Ця карта фіксує стан перед розділенням модулів. Шляхи до колишніх спільних файлів у таблиці належать ревізії аудиту.

Після розділення робочі пайплайни й інтерфейси розташовані в каталогах нод. x264, JPEG XS і кожен NVENC мають свій `worker.py` та власні файли відео, аудіо й мультиплексу. SRT та UDP/RTP мають власне декодування, пробудження й транспортні параметри. WebRTC збирає відеогілку у своєму `video.py`. Вхідні ноди з прев’ю мають власний `preview_worker.py` і код картки. Форма й протокольні рядки статистики розташовані в `ui.js` ноди, стилі — в її `styles.css`. Спільними залишаються оболонка, реєстр, життєвий цикл, IPC, SHM, пул процесів прев’ю, інвентаризація заліза та базові елементи інтерфейсу.

За погодженим правилом кожна нода має власну реалізацію пайплайна, обробки сигналу, налаштувань, елементів картки й стилів. Однакові елементи поведінки розміщуються в скриптах відповідних нод. Спільну основу складають протокол запуску й зупинки, IPC, контракти та механізм SHM, базова графова оболонка й дизайн-токени. [Стандарт нод](NODE_STANDARD.uk.md) · [Node SDK](../node-sdk/README.md)

## Де одна правка зачіпає кілька нод

| Спільний код | Які ноди залежать | Що змінюється разом |
| --- | --- | --- |
| [`mpegts_encoder.py`](../src/converter/node_sdk/mpegts_encoder.py) | x264, JPEG XS, NVENC H.264, NVENC H.265 | Чотири `worker.py` успадковують `MpegTsEncoderWorker`. Подача A/V, таймінг, черги, мультиплексування та вивід у SHM реалізовані в одному класі. |
| [`mpegts_video.py`](../src/converter/node_sdk/mpegts_video.py) | Ті самі чотири енкодери й WebRTC Output | Спільний `build_video()` збирає відеогілки. `nvenc_progressive_input()` використовується WebRTC та обома NVENC для інтерлейсного входу. Саме тут правка для WebRTC змінила поведінку окремих NVENC. |
| [`mpegts_audio.py`](../src/converter/node_sdk/mpegts_audio.py), [`mpegts_mux.py`](../src/converter/node_sdk/mpegts_mux.py), [`mpegts_adts.py`](../src/converter/node_sdk/mpegts_adts.py) | Усі чотири MPEG-TS енкодери. WebRTC імпортує `select_pcm()` із `mpegts_audio.py` | Вибір і маршрутизація аудіопар, аудіопайплайн, обмеження мультиплексу та обробка AAC MPEG-2. Операція вибору PCM прив’язує WebRTC до модуля MPEG-TS. |
| [`nvenc_video.py`](../src/converter/node_sdk/nvenc_video.py) | WebRTC, обидва NVENC і детектор GPU | Пошук фабрики для конкретної GPU, профілі, обмеження і застосування параметрів. Модуль бере таблицю режимів і розрахунок GOP з `mpegts_video.py`, який своєю чергою імпортує цей модуль. |
| [`media_input.py`](../src/converter/node_sdk/media_input.py) | SRT Input, UDP/RTP Input | Обидва воркери успадковують `ContainerInputWorker`. Спільні демультиплексування, парсери, декодери та fallback, черги, запуск A/V, контроль таймлайна, відновлення й публікація SHM. Транспортні пайплайни мають власні реалізації. |
| [`srt_transport.py`](../src/converter/node_sdk/srt_transport.py) | SRT Input, SRT Output | Розрахунок socket buffer і flight window спільний для приймача й відправника. |
| [`watch_ts_output()`](../src/converter/node_sdk/shm_wakeup.py#L78) | SRT Output, UDP/RTP Output | Спільна прив’язка пробудження до SHM, GStreamer bus і звільнення appsrc. Пакетизація, відправлення, дозування й реакція на обрив реалізовані у відповідних воркерах. |
| [`ndi/discovery.py`](../src/converter/ndi/discovery.py) | NDI Input, NDI Output, API пошуку NDI | Спільний модуль валідації та побудови конфігів NDI. Пайплайни розташовані у власних воркерах. Конфіг runtime кожної ноди має власний каталог. |
| [`preview_worker.py`](../src/converter/control/preview_worker.py) та [`preview.py`](../src/converter/control/preview.py) | SDI Input, NDI Input, SRT Input, UDP/RTP Input | Один код прев’ю й аудіометрів на чотири типи. Воркери захоплення публікують SHM, а окремий процес прев’ю читає його й кодує JPEG. |
| [`av_markers.py`](../src/converter/node_sdk/av_markers.py) і [`pcm.py`](../src/converter/node_sdk/pcm.py) | Маркери A/V для SDI/NDI Input. Операції PCM для SDI/NDI Output, MPEG-TS енкодерів і WebRTC | Спільні вимірювання й операції з байтами PCM. Рішення про канали, мікшування та спосіб виводу мають належати нодам. |

Код усіх нод користується спільними `NodeWorker`, `WorkerContext`, завантажувачем, реєстром і runtime. Медіатракт спирається на спільний формат SHM, `gst_shm.py` і механізм контрактів. `gst_pipeline.py` надає базові GStreamer-операції, але також містить специфічну для DeckLink, WebRTC appsrc і SVT JPEG XS обробку тексту помилок. `capture_wakeup.py` містить як загальне пробудження, так і спільні бюджети вичитування appsink для NDI Input та мережевих входів. [Lifecycle](../src/converter/node_sdk/worker.py) · [GStreamer SDK](../src/converter/node_sdk/gst_pipeline.py) · [Пробудження](../src/converter/node_sdk/capture_wakeup.py)

## Карта по кожній ноді

Типи контрактів наведені в колонці «Порти». Назви SDK нижче відповідають файлам у `src/converter/node_sdk/`. Назви спільних JS відповідають файлам у `frontend/web/assets/`.

| Нода | Порти | Воркери, спеціалізовані залежності й обладнання | UI, спеціалізовані залежності |
| --- | --- | --- | --- |
| [SDI Input](../plugins/sdi-input) | Вихід `raw_av` | Власний DeckLink capture, профіль і запис у SHM. DeckLink lease, `av_markers`. | Поля порту й профілю DeckLink з `node-fields.js`. Спільне прев’ю. |
| [SDI Output](../plugins/sdi-output) | Вхід `raw_av` | Власні DeckLink playout, конвертація, розкладка PCM і планування. DeckLink lease, `pcm`, `ShmWakeup`. | Поля порту й профілю DeckLink з `node-fields.js`. Форма режиму в ноді. |
| [NDI Input](../plugins/ndi-input) | Вихід `raw_av` | Власний NDI capture. NDI runtime, `ndi/discovery.receive_config`, `av_markers`. | Пошук джерел у формі ноди через `/api/ndi/discover`, загальні поля, спільне прев’ю. |
| [NDI Output](../plugins/ndi-output) | Вхід `raw_av` | Власний NDI sender і планування. NDI runtime, `ndi/discovery.send_config`, `pcm`, `ShmWakeup`. | Власна форма Discovery Server і груп із базовим `appendField`. |
| [SRT Input](../plugins/srt-input) | Вихід `raw_av` | Власні `srtsrc`, Caller/Listener, відновлення SRT і передача в декодер. `ContainerInputWorker`, `srt_transport`. | Спільне поле адреси SRT з `node-fields.js` і спільне прев’ю. |
| [UDP/RTP Input](../plugins/udp-ts-input) | Вихід `raw_av` | Власні `udpsrc`, RTP jitter buffer і depayloader. `ContainerInputWorker`. | Власна форма із загальними полями та спільне прев’ю. |
| [SRT Output](../plugins/srt-ts-output) | Вхід `mpeg_ts` | Власний `srtsink`, Caller/Listener і recovery. `srt_transport`, `watch_ts_output`. | Спільне поле адреси SRT з `node-fields.js`. |
| [UDP/RTP Output](../plugins/udp-ts-output) | Вхід `mpeg_ts` | Власні UDP/RTP і дозування пакета. `watch_ts_output`. | Власна форма із загальними полями. |
| [x264 Encoder](../plugins/x264-encoder) | `raw_av` → `mpeg_ts` | `MpegTsEncoderWorker` з `video_codec = "h264"`, GStreamer `x264enc`. | Спільна форма `mpegts-encoder-fields.js` з фіксованим H.264. |
| [JPEG XS Encoder](../plugins/jpegxs-encoder) | `raw_av` → `mpeg_ts` | `MpegTsEncoderWorker` з `video_codec = "jpegxs"`, GStreamer `svtjpegxsenc`. | Спільна форма `mpegts-encoder-fields.js` з фіксованим JPEG XS. |
| [NVENC H.264 Encoder](../plugins/nvh264-encoder) | `raw_av` → `mpeg_ts` | `MpegTsEncoderWorker`, `nvenc_video`, NVIDIA H.264. | `mpegts-encoder-fields.js` → `nvenc-encoder-fields.js` → дані GPU з API. |
| [NVENC H.265 Encoder](../plugins/nvh265-encoder) | `raw_av` → `mpeg_ts` | `MpegTsEncoderWorker`, `nvenc_video`, NVIDIA H.265. | `mpegts-encoder-fields.js` → `nvenc-encoder-fields.js` → дані GPU з API. |
| [WebRTC Output](../plugins/webrtc-output) | Вхід `raw_av` | `mpegts_video.build_video`, `mpegts_audio.select_pcm`, `nvenc_video` для NVIDIA H.264. Власні Opus, роздача RTP/ICE через `peer.py` і приватний сокет сигналізації. | `mpegts-encoder-fields.js` для модів і GOP, `nvenc-encoder-fields.js` для форми GPU. Власна картка з посиланням, окрема сторінка `watch.html` із `webrtc-player.js/css`. |

З’єднання на графі задається конфігом споживача. Будь-який сумісний `raw_av` вихід підходить для входу SDI, NDI, WebRTC чи енкодера. Вихід `mpeg_ts` підходить для SRT Output та UDP/RTP Output. Ці зв’язки передають медіаконтракт через SHM і не потребують імпорту коду сусідньої ноди. [Перевірка графа](../src/converter/config/modules.py#L75)

## Де зв’язані UI, CSS та API

- **Форми енкодерів.** `mpegts-encoder-fields.js` створює форми чотирьох енкодерів, включно з відео, маршрутизацією аудіопар і мультиплексом. WebRTC використовує звідти також елемент GOP, HTML якого отримує клас `node-mpegts-encoder__stepper`. Його стилізує навіть власний CSS WebRTC. `nvenc-encoder-fields.js` керує полями обох NVENC і WebRTC. [Форма MPEG-TS](../frontend/web/assets/mpegts-encoder-fields.js) · [Форма NVENC](../frontend/web/assets/nvenc-encoder-fields.js) · [CSS WebRTC](../plugins/webrtc-output/styles.css)
- **Залишок старої інтегрованої SRT-форми.** У `mountEncoderSettings()` досі є гілка без фіксованого кодека, яка створює поля SRT і селектор кодека. Усі чотири споживачі передають фіксований кодек. Чинна SRT Output має власну форму. [Гілка в спільній формі](../frontend/web/assets/mpegts-encoder-fields.js#L169)
- **Порожній каталог старого SRT Output.** У Git залишився `plugins/srt-output/.gitkeep`. Реєстр пропускає цей каталог, бо в ньому є лише файл-заповнювач. [Каталог у репозиторії](../plugins/srt-output)
- **Поля SDI й SRT.** `node-fields.js` поєднує загальні `appendField` і `selectField` зі спільним вибором DeckLink-порту й профілю для обох SDI та формою адреси Caller/Listener для обох SRT. Форма SRT бере адреси з `/api/hardware/local-addresses`. Граф завантажує можливості DeckLink і NVIDIA за вимогами з маніфестів. [Спільні поля](../frontend/web/assets/node-fields.js) · [Завантаження можливостей](../frontend/web/assets/graph.js#L1104)
- **Прев’ю.** Чотири вхідні картки монтують один `node-preview.js`. Його CSS глобально підключений у `app.html`, а `PREVIEW_NODE_TYPES` в IPC містить імена чотирьох типів. Через це правка поведінки чи стилю прев’ю поширюється на всі чотири. [Віджет](../frontend/web/assets/node-preview.js) · [CSS](../frontend/web/assets/node-preview.css) · [Підключення в HTML](../frontend/web/app.html) · [Перелік типів](../src/converter/runtime/protocol.py#L15)
- **Статистика і правила в ядрі.** `graph.js` окремими перевірками типів рендерить дані SRT/UDP декодерів, SRT Output та енкодерів. WebRTC додає рядки за полями метрик. `supervisor.py` має прив’язані до конкретних типів SRT події журналу, DeckLink-діагностику й обробку WebRTC/прев’ю. `app.py` хостить окремі API для NDI discovery, прев’ю та WebRTC. [Статистика графа](../frontend/web/assets/graph.js#L654) · [Supervisor](../src/converter/runtime/supervisor.py) · [HTTP API](../src/converter/control/app.py)
- **Ізоляція файлів.** Усі 13 маніфестів вказують на власні `worker.py`, `ui.js` та `styles.css`. Прямих імпортів між каталогами нод чи CSS-імпортів іншої ноди не знайдено. Посилання `$ref` у схемах налаштувань локальні. Спільна залежність виникає через те, що ці entry points делегують поведінку центральним модулям. [Реєстр](../src/converter/config/modules.py#L19) · [Завантажувач воркерів](../src/converter/node_sdk/runner.py#L105) · [Завантажувач UI та CSS](../frontend/web/assets/graph.js#L509)

## Порядок розв’язання залежностей

1. **WebRTC.** Перенести побудову відеогілки, деінтерлейс, вибір звуку й форму NVENC у каталог WebRTC. Повернути попередню поведінку MPEG-TS енкодерів для конкретної правки `69b991d`. Залежності від монтажу MPEG-TS форми та класів її CSS прибрати.
2. **Чотири MPEG-TS енкодери.** Розмістити в кожному модулі власний код пайплайна, таймінгу, обробки аудіопар та UI. Видалити невикористану інтегровану SRT-гілку. Сумісність між енкодерами й виходами перевіряти на рівні контракту `mpeg_ts`.
3. **SRT і UDP/RTP.** Дати входам власні гілки декодування й відновлення. Відокремити параметри сокета SRT і транспортні поля. Прив’язку appsrc до пробудження виходу тримати в його воркері, а подію запису SHM надавати через SDK.
4. **SDI, NDI, прев’ю й оболонка.** Явно визначити в кожній ноді поля, представлення прев’ю, профілі, розкладку аудіо й рядки протокольної статистики. Залишити в ядрі реєстрацію модулів, перевірку контрактів і можливостей обладнання, механізм прев’ю та спільні дизайн-токени.

Застосунок, пайплайни й тести локально не запускалися. У межах аудиту змінено лише цей документ.
