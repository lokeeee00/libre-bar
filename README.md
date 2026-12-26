# LibreLink Up — Omarchy bar widget

![preview](preview.png)

Blood glucose in the Omarchy bar: current value, trend arrow, target-range
status and a history graph from your LibreLink Up account.

> **Unofficial client. Not a medical device.** This plugin is not affiliated
> with, endorsed by or connected to Abbott or the LibreLink Up app. It uses an
> undocumented personal LibreLink Up API that may change or stop working at
> any time. Use it only for personal monitoring. Do not rely on it for medical
> decisions, dosing, alarms or emergencies; always use the official app and
> your sensor's built-in alarms. Do not resell or commercially redistribute
> data obtained through this plugin.

## Features

- Current glucose in **mmol/L** or **mg/dL**, trend arrow, status (low / in
  range / high) and target range.
- History graph for **3 / 6 / 12 / 24 hours** with target band and time axis.
- In-panel sign-in form with email, password, region and optional patient ID;
  change sign-in details and sign out without editing files.
- Auto-refresh every **1, 5, 10 or 15 minutes** (default 5), or off (`0`);
  manual refresh from the panel, right-click / middle-click on the bar widget,
  or the `R` key while the panel is open.
- Out-of-range desktop notifications via `notify-send` with a warning sound,
  with a cooldown of **5, 10 or 15 minutes** (default 5).
- English and Russian interface (`i18n/en.json`, `i18n/ru.json`), following
  the Omarchy shell language.

## Requirements

- Omarchy with `omarchy-shell` (the plugin uses the plugin API and
  `PluginBarApi`).
- `python3` — standard library only; no pip packages.
- Optional for notifications: `notify-send` (package `libnotify`) and a
  running notification daemon.
- Optional for the alert sound: `canberra-gtk-play` (package `libcanberra`)
  and the `sound-theme-freedesktop` sound theme.
- A LibreLink Up account with a sensor shared to it (Libre 2 / Libre 3 via
  LibreLink Up).
- Network access to the LibreLink Up HTTPS endpoints listed below.

If `notify-send`, `canberra-gtk-play` or the sound theme is missing, glucose
tracking and the graph still work; notifications and/or sound are skipped.

## Install and enable

### From the Omarchy plugin marketplace

Use the install button on the marketplace card, or install it with the Omarchy
CLI:

```bash
omarchy plugin add https://github.com/lokeeee00/libre-bar.git --enable --yes
```

Then validate and enable the widget:

```bash
omarchy plugin validate ~/.config/omarchy/plugins/io.github.lokeeee00.librelink
omarchy plugin enable io.github.lokeeee00.librelink --section centerEnd
omarchy-shell shell rescanPlugins   # or: omarchy restart shell
```

You can place it in any bar section (`left`, `centerBegin`, `centerEnd`,
`right`) with `omarchy bar` or by dragging in the bar.

## Sign in

Open the widget panel and sign in directly in the panel:

1. Enter your LibreLink Up **email** and **password**.
2. Choose your **Region** (default `EU`; for a Russian account choose `RU`,
   for example).
3. Leave **Patient ID** empty to use the first connection, or enter a
   specific patient UUID for accounts with several connections.
4. Press **Sign in and save**. The password is sent to the local helper over
   stdin (never as a command-line argument), saved to
   `~/.config/omarchy/librelink-up.json` with mode `0600`, and fresh data is
   fetched immediately.

The password is stored in plain text in that private file (no keyring is
used). To change the region, account or patient later, open the panel and
press **Change sign-in details**. The **Sign out** button in the panel header
(next to refresh and close) removes the local credentials and all account
state (auth token, cookies, cached readings, alert cooldown) and reopens the
sign-in form.

CLI alternative:

```bash
python3 ~/.config/omarchy/plugins/io.github.lokeeee00.librelink/bin/librelink_up.py configure
```

### Regions and redirects

LibreLink Up accounts live on regional servers. The selected region chooses
the initial host:

| Region | Host |
| --- | --- |
| `EU`, `EU2` | `api-eu.libreview.io`, `api-eu2.libreview.io` |
| `RU` | `api.libreview.ru` |
| `US` | `api-us.libreview.io` |
| `DE` | `api-de.libreview.io` |
| `FR` | `api-fr.libreview.io` |
| `JP` | `api-jp.libreview.io` |
| `AU` | `api-au.libreview.io` |
| `CA` | `api-ca.libreview.io` |
| `LA` | `api-la.libreview.io` |
| `AP` | `api-ap.libreview.io` |
| `AE` | `api-ae.libreview.io` |
| `CN` | `api-cn.myfreestyle.cn` |

During sign-in the helper calls `POST /llu/auth/login`. If the response says
`data.redirect: true` with a `data.region`, the helper switches to that
region's allowlisted host and retries the login once, so accounts created in
another region are routed automatically. If the chosen region is wrong and no
redirect is returned, the login fails with `bad_credentials`; use **Change
sign-in details** and pick the correct region.

### Updating the LibreLink Up client version (`lluVersion`)

Abbott periodically blocks old LibreLink Up client versions (HTTP 400/403).
The plugin sends a client `version` header (default `4.16.0`) and exposes it
as the `lluVersion` setting, so it can be updated without waiting for a plugin
release. Edit the widget entry in `~/.config/omarchy/shell.json`:

```json
{
  "id": "io.github.lokeeee00.librelink",
  "lluVersion": "4.20.0"
}
```

The value must be a semantic version (`X.Y.Z`); invalid values fall back to
`4.16.0`. Every `fetch` and saved login uses the configured version.

## Notifications and sound

- Out-of-range readings trigger `notify-send` with a warning sound through
  `/usr/bin/canberra-gtk-play --id=dialog-warning`.
- Notifications are sent once per new reading timestamp and only for readings
  no older than 30 minutes. Older readings and future timestamps (more than
  10 minutes ahead) are ignored, a backwards clock jump does not reopen the
  cooldown, and switching patient resets the previous patient's cooldown.
- Cooldown between notifications: **5, 10 or 15 minutes** (default 5),
  chosen with the separate buttons in the panel. The cooldown state is saved
  in `~/.local/state/omarchy/librelink-up-alerts.json` before notifying, so a
  shell restart does not reset it.
- Only the primary screen's bar instance sends notifications and plays sounds.
- **Alerts: on/off** toggle in the panel. Turning alerts off silences both
  notifications and sound.
- Only the `warning` sound is used (`alertSound` setting is always
  `warning`). If `canberra-gtk-play` or the sound theme is missing, the
  notification still appears, just silently.

## Network, refresh and privacy

- Data goes directly from your machine to LibreLink Up; there is no telemetry,
  analytics or third-party server.
- Allowed HTTPS hosts are exactly the regional hosts in the table above.
  Redirects to other hosts or plain HTTP are refused. Each request has a
  15-second socket timeout, a whole refresh has a 30-second end-to-end
  deadline that also interrupts blocking DNS, connect or response-header
  waits, and responses are limited to 2 MB; graph data is limited to the last
  24 hours and at most 400 points. The panel adds a 35-second fetch watchdog
  (SIGTERM, then SIGKILL 3 seconds later) plus independent watchdogs for
  saving, sign-out and account-info helpers, so a stuck process cannot freeze
  `loading`, `saving` or `loggingOut`. These are process-lifecycle safety
  nets; filesystem `fsync` and an uninterruptible kernel I/O wait cannot be
  given hard real-time guarantees by the OS.
- The account state lock is held only for short local reads/writes, never
  while waiting on the network, and its wait is bounded by both 5 seconds
  (sign-in changes, logout, `configure`) and the fetch deadline. Clocked
  lock sleeps are capped by the remaining budget, a lock acquired after the
  deadline is released without entering the critical section, and lock
  creation/locking errors fail closed instead of writing unlocked. Logins
  are serialized through a separate short-lived login lock so parallel
  refreshes reuse one fresh token instead of logging in repeatedly; logout
  and credential changes never wait on that login lock.
- Every saved credential set gets a persistent random session ID. Fetches
  capture the credentials and session ID under the lock, bind the auth cache
  and cookies to that session, and re-check them before API calls and before
  committing. Logout followed by signing in with identical credentials (ABA),
  password/region/patient changes, and stale 401/403 responses from an older
  fetch can therefore never restore cleared data, delete a newer token or
  overwrite the current account's cache.
- Cache commits are ordered per patient by reading timestamp and then by a
  start ordinal allocated under the lock: a fetch that started earlier but
  finished later can never roll back a newer reading, a newer fetch may apply
  a server correction for the same timestamp, and a changed patient is also
  ordered by the same ordinal. A stale fetch returns the newer authoritative
  snapshot instead of printing its own older one. Errors and cache writes are
  skipped once the fetch deadline has expired, and error cache publication
  never replaces a good reading.
- Logout removes the credentials and every account state file, and reports an
  error instead of claiming success if any removal fails (for example a
  permission error). Atomic writes use mode `0600`, `fsync` and rename, clean
  their own temp files on failure, and logout/credential changes/temporary
  cleanup only touch the plugin's known file names and `.tmp…` prefixes, not
  unrelated files with similar names. Corrupt or partial files are validated
  and ignored safely.
- Auto-refresh is every 5 minutes by default (options: off, 1, 5, 10, 15),
  leader (primary screen) only. Change it with the auto-refresh button in the
  panel or the `refreshMinutes` setting; `0` disables periodic refresh. Data
  is still fetched once at shell startup and on manual refresh.
- Files:
  - `~/.config/omarchy/librelink-up.json` (mode `0600`) — email, password,
    region, optional patient ID, API version (`lluVersion`) and a random
    session ID (legacy files are migrated once automatically).
  - `~/.local/state/omarchy/librelink-up-auth.json` (mode `0600`) — cached
    auth token, expiry, issue time and session binding, keyed by a hash of the
    account email.
  - `~/.local/state/omarchy/librelink-up-cookies.txt` (mode `0600`) — session
    cookies.
  - `~/.local/state/omarchy/librelink-up-cache.json` (mode `0600`) —
    normalized readings and graph only (plus opaque ordering metadata); no
    password, token or email.
  - `~/.local/state/omarchy/librelink-up-meta.json` (mode `0600`) — per-session
    fetch ordering counter; removed on logout/credential change.
  - `~/.local/state/omarchy/librelink-up-alerts.json` — last alert time,
    last alerted reading timestamp, status and patient binding.
  - `~/.local/state/omarchy/librelink-up.lock` and
    `librelink-up-login.lock` — flock files (persistent, contain no data).
- The helper never prints the password or token to stdout/stderr.

## Panel and settings

- Header: account title, reading age, status, **Refresh**, **Sign out** and
  **Close** buttons.
- Current value, unit, trend arrow, status pill, target range and stale-data
  warning when the last refresh failed.
- Graph card with target band; time range buttons **3 / 6 / 12 / 24 h**;
  unit buttons **mmol/L / mg/dL**; auto-refresh button cycling
  **off → 1 → 5 → 10 → 15 min**; alert toggle and separate cooldown buttons
  **5 / 10 / 15 min**.
- Settings are stored inline in `~/.config/omarchy/shell.json` for this
  widget; the plugin only updates its own entry via the bar API and never
  rewrites other user configuration.

| Setting | Default | Description |
| --- | --- | --- |
| `refreshMinutes` | `5` | Auto-refresh interval: `0` (off), `1`, `5`, `10`, `15`. |
| `unit` | `mmol` | Display unit: `mmol` or `mgdl`. |
| `rangeHours` | `12` | Graph range: `3`, `6`, `12` or `24`. |
| `alerts` | `true` | Out-of-range notifications and sound on/off. |
| `alertMinutes` | `5` | Notification cooldown: `5`, `10` or `15` minutes. |
| `alertSound` | `warning` | Fixed warning sound (`dialog-warning`). |
| `lluVersion` | `4.16.0` | Client API version header (semantic version). |

### IPC

```bash
omarchy-shell io.github.lokeeee00.librelink status   # JSON state, no secrets
omarchy-shell io.github.lokeeee00.librelink open
omarchy-shell io.github.lokeeee00.librelink close
omarchy-shell io.github.lokeeee00.librelink toggle
omarchy-shell io.github.lokeeee00.librelink refresh
omarchy-shell io.github.lokeeee00.librelink setup    # open panel + sign-in form
omarchy-shell io.github.lokeeee00.librelink logout
```

## Uninstall

```bash
omarchy plugin disable io.github.lokeeee00.librelink
omarchy plugin remove io.github.lokeeee00.librelink
```

If you also want to delete local account data and settings:

```bash
rm -f ~/.config/omarchy/librelink-up.json
rm -f ~/.local/state/omarchy/librelink-up-{auth.json,cookies.txt,cache.json,alerts.json,meta.json}
```

Optionally remove the `io.github.lokeeee00.librelink` entry from
`~/.config/omarchy/shell.json` if it remains there.

## Tests

```bash
cd ~/.config/omarchy/plugins/io.github.lokeeee00.librelink
python3 -m unittest discover -s tests -v
node --test tests/model.test.mjs
QT_QPA_PLATFORM=offscreen qmltestrunner -input tests/qml
omarchy plugin validate .
```

The QML harness uses the installed `qmltestrunner` for the pure `Model.js` /
`Lifecycle.js` logic; `qmllint` (Qt 6 tool from `/usr/lib/qt6/bin`) checks
`Panel.qml` syntax. Full Quickshell runtime lifecycle cannot be launched from
a headless unit test without a Wayland session, so process ordering was
verified against the installed Quickshell 0.3.2 source and covered through
the pure state-machine tests plus isolated Python subprocess tests.

## Error codes

| Code | Meaning |
| --- | --- |
| `missing_credentials` | No saved account; sign in via the panel. |
| `bad_credentials` | LibreLink Up rejected the email/password; check the region. |
| `rate_limited` | Cloudflare/LibreLink Up rate limit; wait before retrying. |
| `network` | Timeout, DNS or connection failure. |
| `auth` | Token rejected even after one re-login. |
| `no_connection` | No shared sensor/patient connection found. |
| `invalid_response` | Unexpected or oversized API response. |
| `busy` | Another refresh is still running; try again. |
| `unexpected` | Other error (e.g. unsupported client version; try updating `lluVersion`). |

## Limitations

- Unofficial API; Abbott can change or block it at any time, including
  requiring a newer client version (`lluVersion`).
- Reading timestamps come from the LibreLink Up service; a sensor that has
  not uploaded recently shows an older reading age.
- Notifications require `notify-send` and a notification daemon; sound also
  requires `canberra-gtk-play` and a sound theme.
- Password is stored locally in a mode-`0600` file, not in a system keyring.
- The plugin is designed for personal use. It is not a medical device; do not
  use it for treatment decisions or as a replacement for the official app or
  sensor alarms.

## Русский

Виджет для панели Omarchy: текущий сахар, стрелка тренда, статус и график
истории из вашего аккаунта LibreLink Up.

**Это неофициальный клиент и не медицинское изделие.** Плагин не связан с
Abbott и LibreLink Up; используется недокументированный API, который может
измениться или перестать работать. Только для личного мониторинга: не
используйте для медицинских решений, дозирования или экстренных ситуаций и
не передавайте данные третьим лицам на коммерческой основе.

- Установка: клонируйте
  `https://github.com/lokeeee00/libre-bar.git` в
  `~/.config/omarchy/plugins/io.github.lokeeee00.librelink`, затем
  `omarchy plugin enable io.github.lokeeee00.librelink --section centerEnd`.
- Вход выполняется прямо в панели виджета (кнопка «Изменить данные входа»):
  email, пароль, регион (для РФ — `RU`), при необходимости Patient ID.
  Маленькая кнопка выхода в заголовке панели (рядом с обновлением и
  закрытием) удаляет локальные данные входа и кэш и снова открывает форму
  входа.
- Регион: helper сам обрабатывает редирект `/llu/auth/login`
  (`data.redirect` + `data.region`) и переключается на нужный сервер; при
  неверном регионе покажет ошибку `bad_credentials`.
- Уведомления `notify-send` при выходе сахара за целевой диапазон: только
  для свежих новых показаний, не чаще выбранного интервала (отдельные кнопки
  5 / 10 / 15 минут, по умолчанию 5). Уведомления сопровождаются звуком
  предупреждения через `canberra-gtk-play --id=dialog-warning`; звук
  отключается вместе с уведомлениями.
- Автообновление — 1, 5, 10 или 15 минут (по умолчанию 5; можно выключить).
- Версию клиента LibreLink Up можно обновить в `shell.json` параметром
  `lluVersion` (по умолчанию `4.16.0`), без обновления плагина.
- Удаление: `omarchy plugin disable io.github.lokeeee00.librelink`, затем
  `omarchy plugin remove io.github.lokeeee00.librelink`; локальные данные
  удаляются из `~/.config/omarchy/librelink-up.json` и
  `~/.local/state/omarchy/librelink-up-*`.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 lokeeee00.
