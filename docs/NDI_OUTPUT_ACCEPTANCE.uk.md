# Приймання SDI → NDI на Linux

Після публікації змін у `main` виконай `ip-media-tool-update`. Перевір наявність `plugins/ndi-output/manifest.json` та `tests/linux_ndi_acceptance.py` у `/opt/ip-media-tool/current`.

Задай на SDI-генераторі `1080p25`, PCM 48 кГц і чорне зображення. Раз на секунду додавай короткий білий спалах по центру кадру та одночасний аудіоімпульс на першому каналі. Спалах має тривати щонайменше два кадри, а імпульс мати пік вище −12 дБFS. У першому каналі між імпульсами потрібна тиша.

У графі проведи ребро **SDI Input → NDI Output**. Створи окремий **NDI Input** для приймання опублікованого потоку через мережевий NDI. Тестовий NDI Input не з’єднується ребром із NDI Output.

## Видимість через mDNS та Discovery Server

1. Задай виходу ім’я `SDI-NDI-mDNS` і групу публікації `Converter-Test`. Вимкни Discovery Server та запусти обидві ноди маршруту.
2. Запусти перевірку в правильній і контрольній групах. Вона відкриває окремий контекст NDI для кожного пошуку.

```bash
cd /opt/ip-media-tool/current
sudo -u ip-media-tool env PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 tests/linux_ndi_acceptance.py visibility SDI-NDI-mDNS \
  --group Converter-Test --other-group Converter-Control
```

3. Зупини вихід, задай інше ім’я `SDI-NDI-Server`, залиш ту саму групу, увімкни Discovery Server, введи адресу й запусти вихід. Для перевірки незалежності можна залишити першу ноду активною та створити другий вихід із тим самим джерелом.

```bash
sudo -u ip-media-tool env PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 tests/linux_ndi_acceptance.py visibility SDI-NDI-Server \
  --group Converter-Test --other-group Converter-Control --server 192.0.2.10:5959
```

Заміни `192.0.2.10:5959` фактичною адресою. У режимі Discovery Server тест додатково перевіряє відсутність потоку в пошуку лише через mDNS. Для підтвердження видимості поза хостом повтори матрицю на окремому NDI-клієнті. Використай там ті самі групи й сервер та вимкни додані вручну IP-адреси джерел. Якщо тестуєш два виходи одночасно, кожен має залишатися видимим лише у своєму режимі публікації.

## Звук, порядок каналів і синхронізація

У тестовому NDI Input вибери саме потік під перевіркою з тими самими параметрами пошуку. Зупини SDI Input і тестовий NDI Input. Підстав UUID нод у порядку **SDI Input, NDI Output, тестовий NDI Input** і ввімкни діагностику маркерів:

```bash
sudo -u ip-media-tool env PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 tests/linux_ndi_acceptance.py media UUID_SDI UUID_NDI_OUT UUID_NDI_IN \
  --configure-markers on
```

Запусти ноди з графа. Коли всі три показують «Працює», запусти вимірювання:

```bash
sudo -u ip-media-tool env PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 tests/linux_ndi_acceptance.py media UUID_SDI UUID_NDI_OUT UUID_NDI_IN \
  --fps 25 --pairs 30
```

Сценарій перевіряє однакову кількість аудіоканалів у трьох точках маршруту, доданий A/V-зсув та його зміну між двома вікнами. Межа дорівнює тривалості одного відеокадру, тобто **40 мс** для `1080p25` або `1080i50`. У вікнах вимірювання очікуються нульові прирости лічильників втрат. Для дробової кадрової частоти передай точне значення, наприклад `--fps 30000/1001`. Результат вимірює відносний зсув звуку й відео, а загальну затримку до приймача вимірюють окремо.

Окремо подай ідентифікаційні тони по одному на кожен канал і перевір відповідність номерів на NDI-приймачі. Повтори для доступних 2, 8 і 16 каналів та для `1080i50`. Після вимірювань діагностику можна вимкнути тією ж командою з `--configure-markers off` на зупинених входах.

Для перевірки відновлення зупини SDI Input під час публікації. NDI Output має перейти в «Очікує джерело». Після повернення SDI сигналу вихід має опублікувати потік під тією самою назвою. Зникнення старої реєстрації в каталозі Discovery Server або mDNS може тривати довше за зміну стану ноди.
