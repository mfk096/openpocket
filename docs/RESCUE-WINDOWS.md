# Реанимация M-VAVE BlackBox на Windows

Педаль на официальной V22 или V23, потом OpenPocket (сборка до v42), теперь чёрный экран и Windows не показывает никакого USB-устройства. Эта страница — что делать с одного Windows, без Mac и без Linux.

Команды ниже пишут во флеш только если в них есть `--write`, и только в диапазон `[0x4000, конец официального образа)`. Голову `[0, 0x4000)` и всё выше образа они не трогают. Стирания всей микросхемы в программе нет.

Что уже проверено без педали, а что нет — в конце. Пока педаль не в UBOOT, ничего не запускайте с `--write`.

## Что сломалось

У V22 и V23 загрузчик занимает `[0xA0, 0x5CA0)`, файл настроек чипа сразу за ним, приложение с `0x6000`. OpenPocket писал с `0x4000` и затёр хвост загрузчика `[0x4000, 0x5CA0)`. Маска-ROM чипа JieLi AC791N при этом цела: она сама поднимает USB `4C4A:8057` («WL82 UBOOT1.00»), если не может загрузиться с флеша. Если голова флеша всё ещё выглядит целой, ROM прыгает в испорченный хвост и на компьютере нет вообще никакого USB. Тогда нужен аппаратный ключ из раздела «Педаль не видна».

Официальный образ V23 как раз содержит этот хвост. Запись `[0x4000, 0x9F000)` кладёт его обратно и ставит приложение V23. Область `[0x9F000, 0xA3000)` — начало VM (настройки); образ V23 её не содержит, скрипт её не стирает. Старые пресеты могут сброситься. Они останутся в бэкапе.

## Подготовка

1. Python 3 **64-bit** с [python.org](https://www.python.org/downloads/). В установщике отметьте **Add python.exe to PATH**. 32-битный Python на 64-битной Windows искажает структуру SCSI pass-through; скрипт тогда отказывается и ничего не открывает.
2. Кабель с данными, напрямую в порт компьютера, не через хаб. Если Windows когда-нибудь предложит отформатировать диск — **Отмена**.
3. Этот репозиторий, распакованный так, чтобы рядом лежали `RESCUE.bat` и папка `tools`.
4. Официальный пакет **BlackBox V23** (файл `.fwsc`) со страницы загрузок M-VAVE. Сторонний архив `lemosss/mvave_blackbox_firmwares`, каталог `V23/BlackBox.fwsc`, совпал с такими контрольными суммами (это не подпись M-VAVE, сверьте со своим файлом с сайта):

   | Что | Значение |
   | --- | --- |
   | SHA-256 файла `.fwsc` | `67b087c9bd2aae98f09d63d70a6ab7fbe54826c4389b0dc874a4f183ab84415c` |
   | внутри: `flash.bin`, 0x9F000 байт | `74f299008af90d0dcbf8fc7ab0d9054120ea413e07bedc898e21cf0dcc4e0dfd` |
   | подпись пакета | `BlackBox_023` |

   Проверка, ничего не пишет в педаль:

   ```bat
   py -3 tools\pocketx_fw.py info "C:\путь\BlackBox.fwsc"
   ```

   Последняя строка должна быть `ALL CHECKS PASS`, выше — `layout V22+: uboot through 0x5ca0, app area at 0x6000` и строка версии `BlackBox_023`. Если проверки не сошлись, этот файл не используйте.

Драйвер Zadig / WinUSB **не ставить**. Скрипт говорит с педалью через обычный драйвер «запоминающее устройство» и SCSI pass-through. Если Zadig уже ставили на `4C4A:8057`, в диспетчере устройств откатитесь на стандартный драйвер диска.

## Если Windows видит UBOOT

Диспетчер устройств → дисковые устройства, ИД оборудования `USB\VID_4C4A&PID_8057`, имя вроде `WL82 UBOOT1.00`. Либо в PowerShell от администратора:

```powershell
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match 'VID_4C4A&PID_8057' }
```

Порядок включения: педаль выключена, кабель уже в компьютере, затем тумблер питания. И наоборот, если так не появилось. Скрипт сам ждёт устройство.

1. Правый щелчок по Пуску → **Терминал (администратор)**.
2. `cd /d C:\путь\к\openpocket`
3. Педаль, которая сама возвращается в UBOOT (цикл перезагрузок): сначала только чтение. Полный бэкап 1 МиБ, флеш не стирается:

   ```bat
   RESCUE.bat --package "C:\путь\BlackBox.fwsc"
   ```

   Чёрный экран после USB_KEY так не делает. В конце команда перезапускает чип, он выходит из UBOOT и сам не возвращается. Для него файл проверяют без педали (`pocketx_fw.py info` и контрольные суммы выше), затем сразу одна команда с `--write` из шага 5. Она в той же сессии сначала пишет бэкап и сверяет голову `[0, 0x4000)` и только потом стирает первый сектор.

   Ждёте строки:

   | Строка | Значение |
   | --- | --- |
   | `INQUIRY: WL82 UBOOT1.00` | это нужное устройство |
   | `chip key 0x980f` и `1024 KiB` | чип и размер флеша сошлись |
   | `backup saved: ...\blackbox-....dump.bin` | бэкап записан на диск, сделайте копию |
   | `head [0, 0x4000) matches the image` | пакет от этой педали |
   | `V22+ layout` и `bootloader through 0x5ca0` | хвост загрузчика входит в запись |
   | `N of 155 sectors ... differ` | сколько секторов отличается |
   | `Read-only run finished, nothing was written` | можно переходить к записи |

   Бэкап лежит в `%USERPROFILE%\OpenPocket-rescue\`. Это единственная копия того, что было в педали. Не выкладывайте его: там заводская прошивка.

4. Если вместо этого `REFUSED` ещё до строки `written` — флеш не стирался. Пришлите весь вывод. Частый случай: `head ... is not the image's head` значит пакет не от этой ревизии (например старый BlackBox_016 на педали V23).
5. Запись, той же командой, только с `--write`. Не отключайте кабель и питание, пока не будет `Done`:

   ```bat
   RESCUE.bat --write --package "C:\путь\BlackBox.fwsc"
   ```

   Если педаль выпала из UBOOT посередине, или отказ говорит `reads back differently`, этот сектор уже стёрт. Запустите ту же команду с `--write` ещё раз: пишутся только сектора, которые всё ещё отличаются. Для чёрного экрана перед повтором снова нужен USB_KEY.
6. Выключите и включите педаль. На экране должна подняться V23. Проверьте версию в M-EFCS.

Пока в загрузчик OpenPocket не влита защита от V22+, **не нажимайте Install на сайте OpenPocket**: та же запись с `0x4000` снова затрёт хвост загрузчика.

Другие полезные команды, все без записи во флеш:

```bat
RESCUE.bat --diagnose
RESCUE.bat --extract "C:\путь\flash.bin" --package "C:\путь\BlackBox.fwsc"
RESCUE.bat --package "C:\путь\BlackBox.fwsc" --log C:\путь\rescue.log
```

`--diagnose` печатает, видит ли Windows диск `WL82 UBOOT`. Диск, у которого шина не USB, открывается только на чтение и закрывается без INQUIRY; INQUIRY уходит лишь на USB-диск, потому что Windows иначе не пропускает SCSI pass-through. Код выхода 0 — педаль найдена, 2 — UBOOT нет.

## Педаль не видна вообще

Сначала то, что ничего не пишет.

1. Зарядите педаль час-два от зарядки 5 В. Кабель с данными, лучше USB-C — USB-C, порт прямо на компьютере. Остальные USB-устройства с этого контроллера лучше отключить: ROM меряет частоту по пакетам SOF.
2. Диспетчер устройств → Вид → Показать скрытые устройства. Смотрите «Неизвестное устройство» и ИД `VID_4C4A` или `VID_3654` в момент включения.
3. Кнопки, которые M-VAVE называл режимом восстановления V22+: зажать **Home + Para + правый футсвитч**, включить питание, держать. Ищите «PD40 BOOT Recovery», `VID_3654&PID_7940`. Это режим загрузчика, а не ROM. Хвост загрузчика у вас как раз затёрт, поэтому шанс небольшой. Если устройство всё же появилось, ставьте официальный V23 через M-UPGRADE и не используйте схему ниже: это другое состояние.
4. Если за минуту не появилось ни `4C4A:8057`, ни `3654:7940`, ROM не вышел в USB. Дальше — ключ.

### USB_KEY: XIAO RP2040 и мультиплексор

На том же чипе в педали FM-1 это уже делали: ключ `0x16EF`, старшим битом вперёд, **D+ = такт, D− = данные**. После подтверждения ROM тянет D+ вверх и ждёт импульсы ~4 мкс раз в 1 мс, пока настоящий USB-хост не заберёт шину (до ~6 с). Прошивка в `rescue/blackbox-key/` делает только это и затем переключает мультиплексор на компьютер. Пишет флеш по-прежнему `RESCUE.bat`, теми же проверками.

Готовый FM-1 Transporter сюда не подходит: он сам остаётся хостом, окно записи у него заканчивается на `0x93000` (образ V23 идёт до `0x9F000`), и он принимает только прошивку FM-1. RP2350 не подходит (ошибка E9, подтяжка D+).

Детали, которых на BlackBox ещё никто не подтверждал железом: ответит ли именно эта педаль на ключ и успеет ли Windows забрать шину после переключения мультиплексора. Тайминги ключа взяты с FM-1 без изменений.

**Детали**

- Seeed **XIAO RP2040** (не RP2350).
- Мультиплексор USB 2.0 **TS3USB221** (или 221A). `S` низкий — порт 1, высокий — порт 2. `/OE` на землю (микросхема включена). Питание мультиплексора 3,3 В с вывода 3V3 платы XIAO.
- USB-C «пигтейл» к разъёму педали: только D+, D− и земля. **VBUS педали не подключать.** Педаль работает от своего аккумулятора, он должен быть заряжен.
- Второй кабель в порт компьютера, тоже только D+, D− и земля (красную жилу VBUS не паять). Это та шина, на которой появится `4C4A:8057`.
- Общая земля: XIAO, мультиплексор, педаль и этот второй кабель.

```
XIAO GP0 (D6) ----+---- TS3USB221 1D+ (порт 1)
XIAO GP1 (D7) ----+---- TS3USB221 1D- (порт 1)
XIAO GP2 (D8) --------- TS3USB221 S
XIAO GND -------------- TS3USB221 GND, земля педали, земля кабеля ПК
XIAO 3V3 -------------- TS3USB221 VCC
TS3USB221 /OE --------- GND

педаль D+ ---- TS3USB221 D+ (общий)
педаль D- ---- TS3USB221 D- (общий)
педаль GND --- общая земля
педаль VBUS --- никуда

ПК D+ ---------- TS3USB221 2D+ (порт 2)
ПК D- ---------- TS3USB221 2D- (порт 2)
ПК GND --------- общая земля
ПК VBUS -------- никуда
```

Готовый файл `rescue/blackbox-key/blackbox-key.uf2` собран из этих исходников (pico-sdk 2.1.1, плата Seeed XIAO RP2040). SHA-256: `105e8376deadef6ce8559d8d7fa3dc59f515d685b5ab21b9601ddfcde284ea2f`. На саму плату он ещё не прошивался. Зажмите BOOT на XIAO, вставьте его USB в компьютер, отпустите BOOT и скопируйте `blackbox-key.uf2` на появившийся диск. Исходник `main.c` не содержит команд стирания и записи флеша педали; это проверяет `tests/test_usb_key.py`. Пересобрать можно так, как написано в `rescue/blackbox-key/README.md`.

По USB XIAO (это отдельный кабель, не тот, что через мультиплексор) открывается последовательный порт. В любой терминал на 115200 придут строки `BLACKBOX-KEY 1`, `keying`, затем `ack`, `mux=pc`. Красный светодиод мигает, пока идёт ключ; после `mux=pc` горит синий.

**Порядок**

1. Педаль выключена, аккумулятор заряжен, VBUS педали никуда не подключён.
2. В администраторском терминале уже запущено и ждёт. Для чёрного экрана сразу `--write` (отдельный прогон без `--write` израсходует единственное окно UBOOT):

   ```bat
   RESCUE.bat --write --package "C:\путь\BlackBox.fwsc"
   ```

3. XIAO вставлен в компьютер (он сразу шлёт ключ; мультиплексор на стороне XIAO).
4. Включите педаль тумблером. В терминале XIAO должна появиться `ack`, затем `mux=pc`. В диспетчере — `USB\VID_4C4A&PID_8057`.
5. `RESCUE.bat` подхватит педаль сам: бэкап, сверка головы, затем запись. `REFUSED` до строки `written` значит, что стирания не было.
6. Чтобы послать ключ ещё раз, выключите педаль и переткните USB XIAO (плата сбросится). Пока мультиплексор на стороне компьютера, ключ не идёт.

Если `ack` нет минуту: поменяйте местами D+ и D− только если в логе есть `D- is high, not D+`. Иначе проверьте землю, что VBUS педали не подключён, и что мультиплексор в момент включения стоит на XIAO (GP2 низкий, синий светодиод ещё не горит).

## Если не вышло

Пришлите весь вывод `RESCUE.bat` (или `--log`), скрин диспетчера устройств в момент включения, SHA-256 вашего `.fwsc`, версию Windows и что делают экран и светодиоды. Бэкап `.dump.bin` храните у себя; наружу его не выкладывайте.

Коды выхода `RESCUE.bat`: 0 готово, 1 не хватает 64-битного Python, прав администратора или файла, 2 защита отказала. Отказ до первого стирания ничего не записал. Отказ `reads back differently` значит, что этот сектор уже стёрт; та же команда с `--write` продолжает с места остановки.

## English

Same tool as the Mac rescue (`tools/uboot_rescue.py`), through Windows SCSI pass-through. No libusb and no Zadig. Run `RESCUE.bat` from an administrator prompt.

Official V22/V23 packages are accepted. The bootloader on those builds occupies `[0xA0, 0x5CA0)` and the app starts at `0x6000`. The write is `[0x4000, end of flash.bin)`. For the V23 image that end is `0x9F000`, so the overwritten tail is restored. The head `[0, 0x4000)` is never written. `[0x9F000, 0xA3000)` is left as it is.

Needs 64-bit Python. A disk that is not USB is never sent INQUIRY. On a pedal that loops back into UBOOT, run read-only first. On a black-screen pedal the command restarts the chip, and it does not return to UBOOT, so check the file with `pocketx_fw.py info` and then use one `--write` session: the backup and the head check happen before the first erase.

```bat
RESCUE.bat --package C:\path\BlackBox.fwsc
RESCUE.bat --write --package C:\path\BlackBox.fwsc
```

Expect `INQUIRY: WL82 UBOOT1.00`, chip key `0x980f`, `1024 KiB`, `head [0, 0x4000) matches`, a backup under `%USERPROFILE%\OpenPocket-rescue\`, then `Done` on the write. A `REFUSED` before `written` erased nothing. `reads back differently` means that sector was erased; rerun the same `--write`. Power-cycle the pedal. Do not install OpenPocket from the website afterwards until the installer refuses V22+.

If Windows shows no USB device at all, the ROM did not fall back to UBOOT. The free attempts (charge, data cable, Home+Para+right footswitch looking for `3654:7940`) are in the Russian section above. The hardware step is `rescue/blackbox-key/`: flash `blackbox-key.uf2` (pico-sdk 2.1.1, Seeed XIAO RP2040; not run on a board) onto a XIAO RP2040. It sends the USB_KEY (`0x16EF`, D+ clock, D− data) and a TS3USB221 then connects the pedal to the PC, where `RESCUE.bat` takes over. Do not connect the pedal's VBUS. The stock FM-1 Transporter firmware cannot write a V23 image.

## What was checked without a pedal

- Official V23 `BlackBox.fwsc` from the third-party archive (SHA-256 above) parses: every CRC `package_checks` reports is true, `flash.bin` is `0x9F000` bytes, app area at `0x6000`, bootloader through `0x5CA0`. The file was not committed.
- A synthetic V22-shaped image is refused when its app CRC is broken, and when a byte in the bootloader tail or in `isd_config` does not match that file's own CRC. A simulated pedal gets its `[0x4000, 0x5CA0)` tail back on `--write` and not on a read-only run. Bytes above the image stay. The head is not written.
- The Windows path (SCSI pass-through, administrator check, 64-bit process check, INQUIRY only after a USB bus type and only on a read-write handle, resume after the device drops) runs against that simulator. A tail byte that is neither 0xFF nor inside `uboot.boot` / `isd_config.ini` is refused. It has not run on Windows or on a BlackBox.
- The USB_KEY waveform and the mux-before-release order match the firmware source. `blackbox-key.uf2` compiles (pico-sdk 2.1.1, board `seeed_xiao_rp2040`) and is a valid RP2040 UF2 containing the `BLACKBOX-KEY` banner. No RP2040 was flashed here, and no BlackBox has answered this key yet.
