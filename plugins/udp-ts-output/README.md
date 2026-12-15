# UDP/RTP Output

Під’єднайте вихід **MPEG-TS** ноди x264 Encoder або JPEG XS Encoder до входу **UDP/RTP Output**. Вихід читає готові блоки з SHM власним курсором і передає їх у міру публікації енкодером. PCR, PTS, програма та PID усередині MPEG-TS зберігаються. До одного енкодера можна одночасно під’єднати кілька UDP/RTP Output і SRT Output.

- **MPEG-TS через UDP** передає до 7 пакетів TS по 188 байтів в одній датаграмі.
- **MPEG-TS через RTP/UDP** передає MP2T зі статичним payload type 33 і годинником 90 кГц. RTP-мітка походить від часу подачі блока на виході. Використовується один UDP-порт для RTP.
- **IP-адреса призначення** задає unicast-приймач або multicast-групу. Linux вибирає вихідний інтерфейс за маршрутом. Multicast TTL за замовчуванням дорівнює 1.

Стан **Працює** означає, що сокет відправляє дані. Наявність приймача протокол UDP не підтверджує. Лічильники показують передані байти та розриви під час читання SHM.

## Перевірка на Ubuntu

Створіть ланцюг `SDI Input → x264 Encoder → UDP/RTP Output`, увімкніть одну пару MP2 й задайте адресу `127.0.0.1`, порт `5000`. Виберіть перший режим і запустіть приймач:

```bash
ip-media-tool-gstreamer primary gst-launch-1.0 -v \
  udpsrc address=127.0.0.1 port=5000 caps='video/mpegts,systemstream=true,packetsize=188' \
  ! tsparse ! progressreport name=TS do-query=false update-freq=5 ! fakesink sync=false
```

Для другого режиму зупиніть ноду, виберіть **MPEG-TS через RTP/UDP**, знову запустіть ноду та використайте приймач RTP:

```bash
ip-media-tool-gstreamer primary gst-launch-1.0 -v \
  udpsrc address=127.0.0.1 port=5000 caps='application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T,payload=33' \
  ! rtpjitterbuffer latency=100 ! rtpmp2tdepay ! tsparse \
  ! progressreport name=TS do-query=false update-freq=5 ! fakesink sync=false
```

В обох режимах звірте, що прогрес приймача й лічильник переданих байтів ноди ростуть. Щоб перевірити декодування H.264 і MP2, замініть частину після `tsparse` на дві гілки:

```bash
! tsdemux name=demux \
demux. ! 'video/x-h264' ! queue ! h264parse ! avdec_h264 ! fakesink sync=false \
demux. ! 'audio/mpeg,mpegversion=1' ! queue ! mpegaudioparse ! avdec_mp2float ! fakesink sync=false
```

Для multicast повторіть приймання, задавши ту саму групу в полі призначення ноди й у властивості `address` приймача, наприклад `239.255.12.34`. На багатомережевому приймачі інтерфейс вступу до групи можна задати через `multicast-iface` в `udpsrc`.
