# Базовий рантайм Windows x64

Перший етап встановлює Python, GStreamer і NVIDIA NVRTC з локального ZIP. Перевірка імпортує Python GI та читає реєстр плагінів GStreamer. Встановлення програми з GitHub, реєстрація служб і запуск медіапайплайнів належать до наступного етапу. Драйвери Blackmagic та NVIDIA для цього етапу залишаються наявними.

## Файли архіву

Поклади файли у `tools\install`. У ZIP вони мають бути в корені.

| Файл | Призначення |
| --- | --- |
| `python-3.14.11-amd64.exe` | Обов’язковий офлайн-інсталятор Python x64. [Python 3.14.11](https://www.python.org/downloads/release/python-31411/) |
| `gstreamer-1.0-msvc-x86_64-1.28.9.exe` | Обов’язковий інсталятор GStreamer MSVC x64. [Офіційний архів Windows](https://gstreamer.freedesktop.org/data/pkg/windows/1.28.9/msvc/) |
| `cuda_nvrtc-windows-x86_64-12.6.20-archive.zip` | Обов’язковий архів NVRTC. Інсталятор сам дістає потрібні бібліотеки з `bin`. [Архів NVIDIA](https://developer.download.nvidia.com/compute/cuda/redist/cuda_nvrtc/windows-x86_64/cuda_nvrtc-windows-x86_64-12.6.20-archive.zip) |
| `ndi-runtime-6.exe` або `NDI 6 Runtime.exe` | Необов’язковий офіційний NDI Runtime 6. Інсталятор NDI 6 SDK тримай окремо. За відсутності runtime скрипт усе одно покаже, чи зареєструвалися NDI-фабрики. [NDI Runtime 6](https://ndi.link/NDIRedistV6) · [Документація NDI](https://docs.ndi.video/all/developing-with-ndi/sdk/dynamic-loading-of-ndi-libraries) |
| `vc_redist.x64.exe` | Обов’язковий Visual C++ v14 Redistributable x64. Скрипт встановлює його перед Python і GStreamer, якщо на машині ще немає такої самої або новішої версії. [Завантаження з Microsoft](https://aka.ms/vc14/vc_redist.x64.exe) |

З кореня проєкту створи ZIP. За наявності правильного NDI Runtime команда включить його автоматично.

```powershell
$files = @(
    '.\tools\install\python-3.14.11-amd64.exe'
    '.\tools\install\gstreamer-1.0-msvc-x86_64-1.28.9.exe'
    '.\tools\install\vc_redist.x64.exe'
    '.\tools\install\cuda_nvrtc-windows-x86_64-12.6.20-archive.zip'
)
$ndi = @('.\tools\install\ndi-runtime-6.exe', '.\tools\install\NDI 6 Runtime.exe') |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if ($ndi) { $files += $ndi }
Compress-Archive -LiteralPath $files -DestinationPath '.\tools\install\windows-runtime-x64.zip' -Force
```

## Запуск на тестовій машині

Перенеси в одну папку `windows-runtime-x64.zip`, `install-windows-runtime.ps1` і `verify-windows-runtime.py`. Відкрий у цій папці 64-бітний PowerShell від адміністратора.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install-windows-runtime.ps1
```

Скрипт звіряє SHA-256 Python, GStreamer і NVRTC з опублікованими значеннями та перевіряє підписи інсталяторів Visual C++ і NDI. Базові файли встановлюються у `%ProgramFiles%\IP Media Tool\runtime`, журнали — у `%ProgramData%\IP Media Tool\logs`. Якщо ZIP містить NDI Runtime і наявного runtime немає, відкриється його інсталятор. Для ZIP в іншій папці передай `-Archive`.

Ознака успіху першого етапу — `Python GI: GStreamer 1.28.9` та `Windows base runtime verified`. Відсутність обов’язкових програмних фабрик завершує перевірку помилкою. Якщо доступний `nvh264enc`, перевірка також вимагає `cudaupload`, `cudaconvert` і `cudacompositor`. Рядки DeckLink, NVIDIA та NDI показують стан компонентів на конкретній машині. Навіть `OK` для фабрики потребує окремого тесту з платою або потоком для підтвердження сумісності драйвера й режиму.

Вивід перевірки зберігається в `runtime-verification.stdout.log` і `runtime-verification.stderr.log` у папці журналів. Якщо перевірка завершилась помилкою, ці файли містять результат перевірки фабрик і повідомлення Python GI.

## MP2 Dual Mono

Робочий процес GitHub Actions **Build Windows TwoLAME plugin** запускається вручну. Він збирає `gsttwolame.dll` із GStreamer Good 1.28.9 та `twolame.dll` із TwoLAME 0.4.0 для MSVC x64. Перевірка кодує тестові MP2-кадри й звіряє режим Dual Channel у заголовку MPEG-1 Layer II. [GStreamer TwoLAME](https://gstreamer.freedesktop.org/documentation/twolame/index.html) · [TwoLAME 0.4.0](https://github.com/njh/twolame/releases/tag/0.4.0)

1. Завантаж артефакт `gst-twolame-1.28.9-win-x64` із власного запуску workflow. Усередині є `gst-twolame-1.28.9-win-x64.zip` і `gst-twolame-1.28.9-win-x64.zip.sha256`.
2. Поклади ZIP плагіна поруч із `windows-runtime-x64.zip` і додай його в корінь базового архіву. Файл SHA-256 з GitHub збережи окремо поруч зі скриптом на тестовій машині.

```powershell
Compress-Archive -Update -LiteralPath .\gst-twolame-1.28.9-win-x64.zip `
    -DestinationPath .\windows-runtime-x64.zip
$hash = (Get-Content -LiteralPath .\gst-twolame-1.28.9-win-x64.zip.sha256 -Raw).Trim()
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install-windows-runtime.ps1 -TwoLameSha256 $hash
```

Інсталятор кладе DLL у приватний каталог `runtime\twolame-1.28.9` і перевіряє, що `twolamemp2enc` зареєстровано саме з цього пакета. У результаті очікується `twolamemp2enc=OK`. Базовий архів без пакета TwoLAME залишається придатним для MP2 Stereo через `avenc_mp2`.
