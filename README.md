# rw-sharedlists

Синхронизирует публичные банлисты ([IPsum](https://github.com/stamparm/ipsum), [AntiScanner](https://github.com/sngvy/AntiScanner) и [Spamhaus DROP](https://www.spamhaus.org/blocklists/do-not-route-or-peer/)) в Shared Lists панели Remnawave.
## Возможности

- Загружает списки stamparm/ipsum (уровень от 1 до 8) и блэклист AntiScanner'а.
- Создаёт, обновляет и синхронизирует shared-листы `rwp-ipsum`, `rwp-gist-blacklist` и `rwp-spamhaus-drop` через Remnawave API (3.4.0+).
- Объединяет подсети IPv4 и IPv6 из официальных фидов Spamhaus DROP в `rwp-spamhaus-drop`. Проверка настроек и синхронизация через systemd используют общий кэш исходных файлов на 24 часа.
- CLI rw-banlist для первичной настройки и управления.
- Ежедневное обновление через systemd-таймер (по умолчанию в 03:30) или cron.
- Поддерживает X-Api-Key для панелей за Caddy Auth Portal.
- Исключения: свои файлы с IPv4/IPv6/CIDR, которые вычитаются из скачанных списков перед отправкой в панель.
- Показывает прогресс скачивания больших фидов и отправляет только изменения (diff).

## Требования

- systemd 247+.
- Python 3.11 или новее, доступный по пути /usr/bin/python3.
- Панель Remnawave 3.4.0+.
- API-токен: shared-lists-get, shared-lists-create, shared-lists-update, shared-lists-sync.
## Установка

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh)
```

После установки откроется меню. Если запускали без терминала, откройте его вручную:

```bash
rw-banlist
```

В меню задаются адрес панели, API-токен, уровень IPsum, исключения и планировщик. Для панели за Caddy Auth Portal там же добавляется X-Api-Key. Расписание синхронизации включается после успешного dry-run и первого синка.

Чтобы использовать DROP на нодах, добавьте ссылку `ext:rwp-spamhaus-drop` в нужный профиль плагина Remnawave после первого синка. Для существующей установки переход на версию со Spamhaus DROP требует ручного обновления `remnawave-ip-sync.service`.

## Обновление systemd-unit’ов

Автообновлятор заменяет установленные unit-файлы, которые совпадают с версией из предыдущего релиза, проверяет новые файлы и перечитывает их через systemd. Локальные настройки в `.service.d/` и `.timer.d/` сохраняются. Если основной unit редактировали вручную, обновление остановится до записи файлов.

При переходе с автообновлятора версии `v1.0.2` или старше один раз установите новый `remnawave-ip-sync-update.service` из того же тега и выполните `sudo systemctl daemon-reload` перед ручным обновлением через меню. Этот шаг нужен, только если сервис автообновления уже установлен.

Данные DROP предоставлены [The Spamhaus Project](https://www.spamhaus.org/blocklists/do-not-route-or-peer/). Источник идеи — [SpamhausBlocker](https://github.com/sngvy/SpamhausBlocker).

Благодарности: 
kikilxd — за ChatGPT на его компе, ламповые посиделки в дискорде и помощь во всевозможных вопросах; 
sngvy — за список AntiScanner;
Gary Oldman — за идею
