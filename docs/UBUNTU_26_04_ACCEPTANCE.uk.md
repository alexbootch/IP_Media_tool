# Перевірка IP Media Tool на Ubuntu 26.04 LTS

Команди призначені для Ubuntu 26.04 LTS після публікації коміту з новим профілем. Штатна версія GStreamer у цьому дистрибутиві належить до серії 1.28. [Примітки до випуску Ubuntu](https://documentation.ubuntu.com/release-notes/26.04/changes-since-previous-interim/)

## Інсталяція та оновлення

Для першого встановлення завантаж інсталятор із `main`.

```bash
curl -fL https://raw.githubusercontent.com/alexbootch/IP_Media_tool/main/install.sh -o /tmp/ip-media-tool-install.sh &&
  sudo bash /tmp/ip-media-tool-install.sh
```

На наявній інсталяції після переходу системи на 26.04 скористайся звичайним `ip-media-tool-update`. Він готує пакети нового профілю, зупиняє активні служби перед перемиканням застосунку й після оновлення запускає ті самі служби. Медіамаршрути запускаються з графа.

```bash
ip-media-tool-update --check
ip-media-tool-update
systemctl is-enabled ip-media-tool ip-media-tool-runtime
```

На чистій інсталяції виконай [перший запуск і bootstrap](WEB_AUTH.uk.md). Потім перевір компоненти, стан служб та версію GStreamer.

```bash
cd /opt/ip-media-tool/current
bash tools/install/install-components.sh --check --base-only
systemctl is-active ip-media-tool ip-media-tool-runtime
gst-inspect-1.0 --version
```

Після перезавантаження повтори `systemctl is-active`. Для діагностики старту переглянь `sudo journalctl -b -u ip-media-tool -u ip-media-tool-runtime --no-pager -n 80`.

## DeckLink

```bash
lspci -nnk -d bdbd:
modinfo blackmagic_io | grep -E '^(filename|version|vermagic):'
gst-inspect-1.0 decklink
sudo -u ip-media-tool env PYTHONPATH=/opt/ip-media-tool/current/src PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 -m converter.hardware.decklink.probe | /usr/bin/python3 -m json.tool
```

Перевір, що плата прив’язана до `blackmagic-io`, `vermagic` відповідає поточному ядру (`uname -r`), а проба бачить усі потрібні порти, їхні persistent ID та режими. Запусти **SDI Input → SDI Output** із реальним сигналом, перевір зображення, порядок аудіоканалів і lip-sync.

## NVIDIA

```bash
sudo -u ip-media-tool nvidia-smi --query-gpu=name,driver_version,pci.bus_id --format=csv
ldconfig -p | grep -E 'lib(cuda|nvcuvid|nvidia-encode)\.so\.1'
sudo -u ip-media-tool env PYTHONPATH=/opt/ip-media-tool/current/src PYTHONDONTWRITEBYTECODE=1 \
  /usr/bin/python3 -m converter.hardware.gpu.probe | /usr/bin/python3 -m json.tool
```

Для GPU, на якій доступний `nvh264dec`, перевір декодування від імені сервісного користувача коротким потоком H.264 8-bit.

```bash
sudo -u ip-media-tool gst-launch-1.0 -q \
  videotestsrc num-buffers=50 ! video/x-raw,format=I420,width=1280,height=720,framerate=25/1 \
  ! x264enc tune=zerolatency ! h264parse ! nvh264dec ! fakesink
```

## NDI

```bash
ldconfig -p | grep 'libndi.so.6'
sudo -u ip-media-tool env NDI_RUNTIME_DIR_V6=/opt/ip-media-tool/current/lib/ndi gst-inspect-1.0 ndi
sudo -u ip-media-tool env PYTHONPATH=/opt/ip-media-tool/current/src PYTHONDONTWRITEBYTECODE=1 \
  NDI_RUNTIME_DIR_V6=/opt/ip-media-tool/current/lib/ndi /usr/bin/python3 -m converter.ndi.finder
```

Перевір, що `gst-inspect` перелічує `ndisrc`, `ndisrcdemux`, `ndisinkcombiner` і `ndisink`. Для пошуку має працювати хоча б одне відоме джерело в групі `Public`. Пошук із заданими групами й Discovery Server перевір у браузері за [сценарієм SDI → NDI](NDI_OUTPUT_ACCEPTANCE.uk.md).

## SRT

```bash
for factory in srtsrc srtsink tsdemux matroskademux h264parse h265parse mpegvideoparse av1parse; do
  if sudo -u ip-media-tool gst-inspect-1.0 --exists "$factory"; then
    printf '%s OK\n' "$factory"
  else
    printf '%s MISSING\n' "$factory"
  fi
done
gst-inspect-1.0 tsdemux | grep -A 4 -B 2 'video/x-av1'
```

Для Listener запусти ноду на `0.0.0.0:7001` з контейнером MPEG-TS і порожнім Stream ID. На тому самому сервері запусти відправника.

```bash
SRT_URI='srt://127.0.0.1:7001?mode=caller'
gst-launch-1.0 -e mpegtsmux name=mux alignment=7 ! srtsink uri="$SRT_URI" \
  videotestsrc is-live=true ! video/x-raw,format=I420,width=1280,height=720,framerate=25/1 \
    ! x264enc tune=zerolatency key-int-max=25 ! h264parse config-interval=-1 ! queue ! mux. \
  audiotestsrc is-live=true ! audio/x-raw,rate=48000,channels=2 ! audioconvert ! avenc_aac ! queue ! mux.
```

Зупини відправника і запусти повторно. Перевір, що відео й звук повернулися без перезапуску воркера. Для перевірки Caller зупини ноду, перемкни її на Caller з адресою `127.0.0.1` і портом `7001`, а в команді відправника задай `SRT_URI='srt://:7001?mode=listener'`. Повтори обрив і відновлення. Для AV1 у MPEG-TS окремо перевір реальний потік від свого відправника. `gst-inspect` показує підтримку плагіна, а потік підтверджує сумісність способу пакування. [Перевірка кодеків та декодерів SRT](../plugins/srt-input/README.md#ручна-перевірка-на-ubuntu)
