# rw-sharedlists

`rw-sharedlists` синхронизирует публичные банлисты в Shared Lists панели Remnawave:

- `rwp-ipsum` из [IPsum](https://github.com/stamparm/ipsum) (уровень 1..8, по умолчанию 3).
- `rwp-gist-blacklist` из [AntiScanner](https://github.com/sngvy/AntiScanner).
- `rwp-spamhaus-drop` из IPv4 и IPv6 фидов [Spamhaus DROP](https://www.spamhaus.org/blocklists/do-not-route-or-peer/) (кэш на 24 часа).
- `rwp-blocklist-de-ssh` из [blocklist.de](https://www.blocklist.de/en/export.html) (опционально, по умолчанию выключен).

## Возможности

- Обновляет изменённые списки через Remnawave API 3.4.0+.
- Вычитает пользовательские исключения (IPv4, IPv6, CIDR) из всех списков перед отправкой.
- Консольное меню `rw-banlist` для настройки, ручного запуска, журнала синхронизации, исключений и автоапдейтера.
- Расписание: таймер systemd (ежедневно в 00:00 с задержкой до 15 минут), cron (по умолчанию 03:30) или ручной запуск.
- Поддержка `X-Api-Key` для панелей за Caddy Auth Portal.

## Требования

- Права `root`, `systemd`247+, Python 3.11+ (`/usr/bin/python3`), `curl` и `git`.
- Панель Remnawave 3.4.0+.
- API-токен с правами `shared-lists-get`, `shared-lists-create`, `shared-lists-update`, `shared-lists-sync`.

## Установка

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh)
```

После установки откроется меню (повторно: `rw-banlist`). Задайте адрес панели, API-токен, уровень IPsum, исключения (адреса панели и нод), при необходимости `X-Api-Key` и планировщик. Расписание включится после успешного `dry-run` и первой синхронизации.

### Подключение в Remnawave

Программа не меняет профили плагина и привязки нод. После первой синхронизации добавьте нужные ссылки в профиль плагина: `ext:rwp-ipsum`, `ext:rwp-gist-blacklist`, `ext:rwp-spamhaus-drop` и `ext:rwp-blocklist-de-ssh` (если включён).

### Настройка без терминала

Запустите от `root` (для файла токена задайте `chmod 600`):

```bash
bash /opt/rw-sharedlists/setup/configure.sh --non-interactive \
  --url https://panel.example.org --token-file /root/remnawave.token \
  --exclude 192.0.2.17 --exclude 2001:db8::/64 \
  --ipsum-level 3 --blocklist-de-ssh off --scheduler systemd
```

Дополнительные флаги:

- `--caddy-key-file /root/caddy.key` для Caddy Auth Portal.
- `--token-file -` для чтения токена из stdin.
- `--exclusions-file /path/to/file` для загрузки исключений из файла.
- `--check-only` для `dry-run` без сохранения.
- `--scheduler cron --cron-time 06:15` или `--scheduler manual`.
- `--skip-first-sync` сохраняет настройки без запуска синхронизации и расписания.

## Список blocklist.de SSH
Собирает SSH-атаки за 48 часов. Может давать ложные срабатывания для Xray. Из списка автоматически вычитаются адреса выбранного уровня IPsum и общие исключения.

Включение и выключение в `rw-banlist`: **Настройки**, **blocklist.de SSH**, далее **Проверить без сохранения (dry-run)**, **Включить и синхронизировать все списки** или **Выключить и синхронизировать остальные списки**. При выключении уберите `ext:rwp-blocklist-de-ssh` из профиля плагина; сам список останется в панели без обновлений.

Для прямого запуска используйте `BLOCKLIST_DE_SSH=on|off` или флаг `--blocklist-de-ssh on|off`:

```bash
python3 sync_shared_lists.py --dry-run --blocklist-de-ssh on --exclusions-file ./exclusions
```

## Обновление и миграция

### Переход с v1 на v2

Для установки через GitHub с тегом `v1.x.y` (включая `v1.0.7`) переход выполняется вручную. Старый обновлятор не умеет устанавливать модули из `lib/`. Обычная проверка обновлений и таймер остаются в пределах текущей мажорной версии.

После публикации стабильного тега `v2.0.0` закройте меню, дождитесь окончания текущей синхронизации и выполните на сервере:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh) --migrate-v2
```

Установщик запускает новый обновлятор из временного клона. Он выбирает последнюю стабильную версию `v2.x.y` и устанавливает файлы из её `payload.json`. Сохраняются адрес панели, API-токен, ключ Caddy, исключения, расписание и состояние автообновления. Первая настройка повторно не запускается. Команда не меняет списки в панели.

Проверьте версию и, если синхронизация уже настроена, выполните проверку без записи:

```bash
sudo /usr/bin/python3 -I /opt/rw-sharedlists/setup/self_update.py --status
sudo rw-banlist check
```

Ожидается версия `v2.x.y`. Для следующих обновлений используйте обычное меню. Если стабильного тега v2 ещё нет, дождитесь релиза. Если обновлятор обнаружил изменённый вручную unit-файл, он остановится до замены файлов. Сверьте изменения с исходным unit-файлом своей версии и перенесите свои настройки в drop-in перед повтором. Удалять программу не нужно.

Команда предназначена только для установок через GitHub. Локальные копии без `repo.git` она не меняет.

### Более ранние версии

- При обновлении с версии `v1.0.2` и ниже один раз скопируйте новый `remnawave-ip-sync-update.service` из того же тега в `/etc/systemd/system/` и выполните `sudo systemctl daemon-reload`.
- При переходе старой установки на версию со Spamhaus DROP аналогично обновите `/etc/systemd/system/remnawave-ip-sync.service`.

## Источники и благодарности

Данные DROP предоставлены [The Spamhaus Project](https://www.spamhaus.org/blocklists/do-not-route-or-peer/). Идея взята из [SpamhausBlocker](https://github.com/sngvy/SpamhausBlocker).

Благодарности:

- kikilxd, за ChatGPT на его компе, ламповые посиделки в дискорде, помощь во всевозможных вопросах и активный контрибьютинг после выхода проекта.
- sngvy, за список AntiScanner.
- Gary Oldman, за идею.
