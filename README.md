# Draft Helper — подсказчик героев для Dota 2

Окно поверх игры. На драфте оно показывает пять лучших героев для выбора и объясняет, почему именно их, а в игре — билд на твоего героя.

![Окно подсказчика на драфте](docs/screenshot.png)

### [⬇ Скачать Draft Helper.exe](https://github.com/zurcsed/dota-draft-stats/releases/latest/download/Draft.Helper.exe)

Windows, один файл, установка не нужна. Что нового — на странице [релизов](https://github.com/zurcsed/dota-draft-stats/releases).

## Что умеет

- **Драфт.** Сам видит выбранных героев на экране, показывает прогноз победы и предлагает контрпики. В ручном драфте нажми номер позиции в колонке Radiant или Dire, чтобы выбрать сторону.
- **Баны.** Распознаёт на экране 1920×1080 как пользовательскую сетку, так и «Атрибуты». Отмечает забаненных героев в подсказках.
- **Билд в игре.** Нетворс и цель для твоего ранга, предметы сильных игроков к текущей минуте, раскачка, таланты и начальный закуп.
- **Против их состава.** До пяти предметов с учётом твоего героя, позиции и противников. Наведи курсор на предмет, чтобы узнать, чем он поможет. Контрпредметы подобраны по [таблице Dota2.ru](https://dota2.ru/faq/221-tablica-kontrpikov-dota-2-kak-zakontrit-kazdogo-geroa-v-dote/).
- **Не мешает игре.** Окно не забирает клавиатуру; показать и спрятать его — горячая клавиша (по умолчанию Insert).

## Как начать

1. Скачай и запусти `Draft Helper.exe`.
2. Программа предложит подключиться к Dota 2 — согласись и перезапусти игру.
3. В настройках Dota 2 включи режим «Окно без рамки», иначе подсказчика не будет видно поверх игры.
4. Зайди в игру: на драфте окно само покажет подсказки. Если героя не удалось распознать, его можно выбрать вручную.

Новая версия ставится так же: замени старый файл новым.

## Безопасность

Программа использует только публичную статистику и официальную функцию Valve — Game State Integration. Память игры она не читает и в игру ничего не встраивает.

Раз в сутки, когда запущена Dota 2, программа сообщает нашему серверу случайный номер установки и свою версию — только чтобы знать, сколько человек ей пользуется. Больше ничего не отправляется, IP-адреса не сохраняются (`launch_count.py`).

## Откуда статистика

- **Драфт** — прогноз и рекомендации по публичным матчам All Pick за последние 7 дней по всем рангам. Сервер пересчитывает таблицу ежедневно. Для выбора героев по позициям и резервной статистики используется STRATZ.
- **Билд** — предметы и нетворс из STRATZ. Сервер ежедневно считает раскачки, таланты и стартовые закупы по матчам за семь дней. В первую очередь учитываются игры из STRATZ и матчи Valve с рейтингом от 7000. Для редких позиций сервер добирает игры через OpenDota. Для каждой позиции используется самый популярный аспект героя.
- **Балаган безумия** — GitHub Actions обновляет справочник @KSGDOTA_bot примерно раз в сутки. Если Telegram недоступен, сохраняется предыдущая копия с исходной датой. Сервер ежечасно сверяет её с GitHub Pages. Если данные старше 36 часов, в `health.json` появляется предупреждение.

**Данные: [Dota Pro Tracker](https://dota2protracker.com/)** — в предыдущих версиях раскачки, таланты и начальный закуп использовались по договорённости с сайтом.

GitHub Pages публикует статистику каждые шесть часов. Резервная копия доступна на drafthelper.ru. Своего ключа STRATZ для работы программы не требуется.

<details>
<summary><b>Для разработчика: что лежит в репозитории</b></summary>

| Файл | Назначение |
| --- | --- |
| `build_feed.py` | собирает и проверяет все пять файлов для GitHub Pages |
| `data.py`, `stratz.py`, `paths.py`, `names_ru.py` | загрузка, разбор статистики и русские названия (общие с программой) |
| `builds.py` | предметы и нетворс из STRATZ |
| `hybrid_builds.py`, `protracker.py` | сбор и чтение раскачек, талантов и стартовых закупов в формате `protracker.json` |
| `draft_prediction.py`, `train_draft_prediction.py` | расчёт и чтение таблицы прогноза драфта `draft_prediction.json` |
| `carnival_sync.py`, `dark_carnival.py` | обновление и проверка справочника Балагана |
| `feed_mirror.py`, `freshness.py` | резервные копии, проверка свежести, пересчёт статистики при сбое и отчёт `health.json` |
| `valve_collect.py`, `valve_export.py`, `valve_stats.py` | сбор матчей Valve и расчёт статистики |
| `launch_count.py` | счётчик: номер установки и версия раз в сутки при запущенной Dota, без IP |
| `server/` | установка сборщика на сервер (Ubuntu, systemd) |
| `.github/workflows/feed.yml` | сборка и публикация статистики |

Исходники окна и распознавания экрана хранятся отдельно. Сборки доступны в [GitHub Releases](https://github.com/zurcsed/dota-draft-stats/releases).

Настройка:
- секреты репозитория (GitHub Actions): `STRATZ_TOKEN` — токен STRATZ API (stratz.com/api), а также `TG_API_ID`, `TG_API_HASH` и `TG_SESSION` для ежедневного обновления Балагана из Telegram (только в GitHub Actions);
- переменная `VALVE_STATS_URL` — необязательное переопределение адреса `valve_stats.json` (если пусто, используется адрес сервера сбора по умолчанию);
- Settings → Pages → Source: «GitHub Actions»; ручной запуск: Actions → «Update hero stats» → «Run workflow»;
- На Ubuntu запусти `bash server/setup.sh` от root. В `/etc/dota-collector.env` задай `STEAM_API_KEY`, `STRATZ_TOKEN` и `GH_FEED_TOKEN`. Доступ к файлу ограничь правами `640` для `root:collector`. Сервер проверяет запуски `feed.yml` каждые шесть часов и запускает сборку, если недавнего успешного запуска (< 4 ч) не было.

</details>

---

## English

Draft Helper is an overlay for Dota 2. During the draft it estimates each team's win probability, recommends five picks and explains them. Click a position number in either team column to set your side and role. In the game it shows a build for your hero.

The build page suggests up to five items for your hero and position against the enemy lineup. Hover over an item to see why it fits. Matchups are based on the [Dota2.ru counterpick guide](https://dota2.ru/faq/221-tablica-kontrpikov-dota-2-kak-zakontrit-kazdogo-geroa-v-dote/).

**[⬇ Download Draft Helper.exe](https://github.com/zurcsed/dota-draft-stats/releases/latest/download/Draft.Helper.exe)** — Windows, single file, no installation. Turn on "Borderless window" in Dota 2.

Only public statistics and Valve's official Game State Integration are used; game memory is never read. Once a day, while Dota 2 is running, the app sends our server a random install number and its version to count users; nothing else is sent and IP addresses are not stored.

Skill orders, talents and starting items are calculated daily using STRATZ match data, high-MMR games from Valve and additional matches found through OpenDota. GitHub Actions refreshes the Dark Carnival catalog from @KSGDOTA_bot about once a day. If the refresh fails, the previous catalog keeps its original date. The server mirrors GitHub Pages hourly and flags data older than 36 hours in `health.json`.

**Data: [Dota Pro Tracker](https://dota2protracker.com/)** — previous versions used skill orders, talents and starting items by agreement with the site.

Draft estimates and recommendations use public All Pick matches from the last seven days across all ranks. Our server recalculates them daily, and GitHub Pages publishes statistics every six hours.

## License

[MIT](LICENSE)
