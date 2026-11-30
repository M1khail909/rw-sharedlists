# rw-sharedlists

Синхронизирует публичные банлисты ([IPsum](https://github.com/stamparm/ipsum) и [AntiScanner](https://github.com/sngvy/AntiScanner)) в Shared Lists панели Remnawave.
## Возможности

- Загружает списки stamparm/ipsum (уровень от 1 до 8) и блэклист AntiScanner'а.
- Создаёт, обновляет и синхронизирует shared-листы rwp-ipsum и rwp-gist-blacklist через Remnawave API (3.4.0+).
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

Благодарности: kikilxd за ChatGPT на его компе, ламповые посиделки в дискорде и консультации по вопросам разного характера, sngvy за список AntiScanner и Gary Oldman за идею
