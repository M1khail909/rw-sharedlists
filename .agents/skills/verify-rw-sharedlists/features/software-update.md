# Software update

The update menu shows the installed version and daily update state. A local checkout install can display the journal and turn off updates. Checking for a new version or enabling automatic updates requires a GitHub installation with a managed Git clone.

## Sub-features

- `update-check` checks for and installs an eligible stable tag.
- `update-timer` asks for confirmation before enabling daily checks and lets the administrator disable them.
- `update-log` displays the update service journal.

## How to get to it (user POV)

- Open `rw-banlist` → `3 Обновление программы` before setup or `4 Обновление программы` after setup.
- Choose `1` to check and install, `2` to enable daily updates, `3` to disable them, or `4` to read the journal.

## Driving it with control-rw

Preconditions:

- Launch a fresh sandbox and run doctor. Leave sync unconfigured.

- **Exercise the local install.** Run the following command and expect exit `0`.

```bash
"$HARNESS" pty --run-id "$RUN_ID" \
  --step "Пункт (0–3):=3" --step "Пункт:=1" --step "Пункт:=2" \
  --step "Включить ежедневное автообновление?=y" \
  --step "Пункт:=3" --step "Пункт:=4" --step "Пункт:=0" \
  --step "Пункт (0–3):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/updates.txt" \
  -- rw-banlist
```

- **Check the transcript.** Look for `Версия:`, `Нет установленного Git-клона`, `для автообновления нужны Git и установка из GitHub`, `Автообновление выключено.` and `Журнал · последние 60 записей`. The menu stays open after each failed action.
- **Check the journal request.** Run `"$HARNESS" exec --run-id "$RUN_ID" -- grep 'journalctl .*remnawave-ip-sync-update.service' /run/rw-verify-fixture/calls`. The fixture shares log text across units, so check the requested unit.

## Gotchas

- The sandbox has no managed clone or network. Report successful installation and timer enablement as unreachable here. The [publication model](../../verify-self-update-publish/SKILL.md) covers rollback separately.
