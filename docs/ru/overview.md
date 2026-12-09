# Обзор проекта

[English](../en/overview.md) · **Русский**

**finance-context-builder** — read-only сервис. Он превращает Excel-модели cash-flow (`.xlsx` / `.xlsm`, старый `.xls` через LibreOffice) в версионированные JSON и Markdown.

Формулы не пересчитываются: в артефакты попадают кэшированные значения Excel. Контент полный: каждая строка layout живёт один раз внутри своего блока. JSON и Markdown — одни и те же факты. Ячейки, AST и рёбра не сливаются в один документ: они остаются в `raw/` и `ir/`, а публичные `context` и `graph` описывают строку отчёта и формульные links.

Как запускать, Docker и API: [README](../../README.ru.md). Снимок слоёв: [architecture.md](architecture.md).

| Тема | Документ |
| --- | --- |
| Блоки, оси периодов, подписи строк | [layout.md](layout.md) |
| Граф формул, циклы, trace | [graph.md](graph.md) |
| Каталог, паспорт и наблюдения | [slices.md](slices.md) |

## Что на входе и на выходе

На входе книга, формулы которой уже посчитаны. `.xlsb` и зашифрованные файлы отклоняются. Старый `.xls` принимается, если LibreOffice может его конвертировать.

На выход джоба. `raw/`, formula IR (`ir/cells.parquet`, `ir/edges.parquet`, `ir/cell_edges.parquet`, `ir/compile.json`) и `layout/layout.json` лежат в `shared/books/{job_id}/` и одинаковы для любой сессии. `context/`, `graph/` (`graph.json`, `graph.md`, `edges.parquet`, `index.parquet`) и `meta/meta.json` лежат в `sessions/{session}/jobs/{job_id}/`. `job_id` — это SHA-256 строки `context:` и `content_sha256` книги, поэтому имя каталога не совпадает с хэшем файла.

У формульной связи есть необязательное поле `value_source_cell`. Оно содержит адрес ячейки, которую копирует формула, если это подтверждают выражение и нужные сохранённые операнды. Адрес доступен в `graph.json` и в колонке Value source cell файла `graph.md`.

| Артефакт | Содержимое |
| --- | --- |
| `raw/` | Ячейки, формулы, кэш, форматы, `cell_presence.parquet` (`populated` / `styled_blank`) |
| `ir/` | Шаблоны, AST, `edges.parquet` (как написано в формуле), `cell_edges.parquet` (раскрытие формулы, lag пустой) и `compile.json` (штамп схемы IR) |
| `layout/layout.json` | Блоки отчёта, оси периодов, виды строк |
| `graph/` | `graph.json`, `graph.md`, `edges.parquet` (`col_offset` / `period_lag`), `index.parquet` |
| `graph.json` / `graph.md` | Схема `1.7.0`: счётчики parquet на уровне ячеек, `iterate`, циклы (`breakers`) / `circularity_hints`, `dangling_classes` и `links[]` (ячейка, формула A1, `formula_class`, `row_key`, `period_id`, входы; диапазон не раскрывается). В Markdown у links есть колонка Class. AST и cell-edges остаются в `ir/` |
| `context.json` / `context.md` | Схема `1.15.0`: паспорт, `axes` (единственное место флагов и `group_key`), каждый блок и каждая строка (`row_key`, одна формула, серии кэша по `axis_ids`, `value_statuses`, `scale_factor`, `normalized_values`). Год, повторённый над месяцами, — `group_key`, не вторая ось. Год и месяц в одной полосе заголовков — одна таблица. Повтор той же шапки в следующей секции ссылается на ту же ось. В Markdown секция `## Axes` печатает ось один раз, периоды — колонками: в шапке id оси и ключи периодов (`\| PF Model!r9 \| 2021 \| 2022 \| 2032 \|`), под ней строки `Start` / `End` (ISO-даты периода, если линейка Start/End есть в книге), `Group` / `Calendar` / `Flags`. Таблица блока добавляет колонки `Path` (`label_path`) и `Cells` (`L total: -86400`, `G Start: 01.01.2024`). У role-ячейки есть `header`. Колонка `total` / `stub` не входит в ось. Пустые строки атрибутов скрыты: год без дат, группы и флагов — только шапка. Регулярная месячная сетка схлопывается в одну колонку на год (`\| Output!r6 \| 2020 \| 2021 \|` и строка `\| Periods \| 2020-01 .. 2020-12 \| ... \|`). JSON не пишет пустой `flags` и `calendar_year`, если год уже в ключе. У блока есть `Axes: ...` и одна сетка на серию. Пустая ячейка — `empty`, неприменимая ячейка — `n/a`, тысячи печатаются как `k£ ×1000` и `1.5 (1500)`. Заголовок периода — `period_key` и буква колонки (`Y23 (AA)`). Значение периода показывает кэш и `[Sheet!A1]`. Под блоком `relations` используют тот же `row_key`. Второго каталога строк и реестра ячеек нет. В шапке одна строка полноты контента. `graph` — указатель |

Каталог, паспорт и наблюдения — HTTP-проекции, не файлы. Схемы: `catalog-2`, `summary-2`, `observation-2`. Подробности: [slices.md](slices.md).

Formula IR и layout той же книги общие: `$DATA_DIR/shared/books/{job_id}/`. POST этот каталог не удаляет. Ребёнок джобы снимает устаревшие `layout/layout.json`, `raw/` или formula IR под `shared/books/{job_id}/.lock` и публикует каждый файл через временный файл, fsync, `os.replace` и fsync каталога.

## Пайплайн

`parse → compile → layout → relations → graph → build → render`.

Паспорт, каталог и наблюдения в эту последовательность не входят. Они читаются из уже записанных `context.json` и `graph.json`.

POST ставит книгу в общую очередь RQ. `finance-context serve` запускает воркер дочерним процессом; лошадь порождает процесс пайплайна, а API дальше читает `meta.json`. CLI `build` остаётся одним процессом. PyArrow пишет parquet: это кэш compile и вход trace после выхода ребёнка. Внутри одного прогона стадии передают уже собранные списки строк. Повторный POST готовой книги возвращает снимок, когда `publisher` в `meta.json` совпадает с кодом на диске. Другой `publisher`, пока джоба в очереди или уже стартовала, отменяет её и ставит новую; пустой штамп не отменяет. Если остановка не освобождает id за `JOB_TERMINATE_GRACE_SEC` и `JOB_KILL_GRACE_SEC`, POST отвечает 409 `job_still_running` с `Retry-After` и не ставит замену. POST записывает `rebuild_from` в `meta.json` своей сессии, сохраняет карту стадий и не удаляет `shared/books/{job_id}`. Ребёнок берёт `shared/books/{job_id}/.lock` через `LOCK_EX|LOCK_NB`. Занятый лок поднимает `SharedCacheBusy`. Лошадь возвращает `Retry(interval=SHARED_CACHE_BUSY_RETRY_SEC)` и освобождает слот воркера, не больше `SHARED_CACHE_BUSY_MAX_RETRIES` дополнительных раз. Пока повтор стоит в расписании, `meta.json` остаётся `queued`, и GET не помечает джобу `queue_lost`. После последней попытки джоба становится `failed` с `error` `shared_cache_busy`. CLI `build` по-прежнему ждёт в процессе и пишет ту же ошибку, если следующее ожидание дошло бы до `JOB_TIMEOUT_SEC`. Под локом ребёнок сравнивает `stages.json` и удаляет устаревшие `layout.json`, `raw/` и formula IR. Каждый общий артефакт публикуется через временный файл, fsync, `os.replace` и fsync каталога. `.lock` не удаляется. При старте API список джоб не обходит. `GET /v1/context-jobs/{id}` читает `meta.json`. Если статус `queued` или `running`, блокировка прогона свободна, а джобы RQ нет, она failed, canceled, finished или всё ещё `started`, когда лошадь не держит `.horse.lock` этого поколения, GET пишет `failed` с `error` `queue_lost`. Повтор в `scheduled` или `deferred` всё ещё в полёте. Нечитаемый `meta.json`, пока джоба в полёте, — это живой прогон, а не HTTP 500. `source_filename`, хэш содержимого и warnings сохраняются; `publisher` и `stages` снимаются, чтобы следующий POST пересобрал хвост от layout. Недоступный Redis джобу потерянной не помечает. Чужая сессия не меняется. Этот POST ставит поколение выше того, что записано в `meta.json`. Статус — это `meta.json`. `scripts/run.sh` только опрашивает HTTP. Его `JOB_TIMEOUT_SEC` по умолчанию 300 секунд и процесс не останавливает; сервер останавливает процесс по своему `JOB_TIMEOUT_SEC` (3600 в `.env.example`). `finance-context serve` запускает этот пул RQ дочерним процессом (`EMBEDDED_WORKER`, по умолчанию true, пауза перезапуска `EMBEDDED_WORKER_RESTART_BACKOFF_SEC`). `finance-context worker` — тот же пул, когда встроенный воркер выключен. Настройки очереди (`REDIS_URL`, `REDIS_USERNAME`, `REDIS_PASSWORD`, `QUEUE_NAME`, `JOB_QUEUE_MAX_PER_SESSION`, TTL и запас `QUEUE_*`, `JOB_RETRY_ON_LOST`, `SHARED_CACHE_BUSY_*`, `JOB_ADMISSION_*`, `JOB_PARENT_WATCH_INTERVAL_SEC`, `JOB_RETRY_AFTER_SEC`, `JOB_TERMINATE_GRACE_SEC`, `JOB_KILL_GRACE_SEC`, `API_THREAD_LIMIT`, `READYZ_CACHE_TTL_SEC`, `EMBEDDED_WORKER`, `EMBEDDED_WORKER_RESTART_BACKOFF_SEC`) лежат в `.env.example`. `REDIS_URL` без userinfo не содержит учётных данных. Пустые `REDIS_USERNAME` и `REDIS_PASSWORD` не отправляют AUTH. Непустое значение перекрывает это поле URL. Имя пользователя без пароля отклоняется. Пароль в лог не пишется. `/readyz` кэширует проверку диска и ping Redis на `READYZ_CACHE_TTL_SEC` и сразу сообщает неготовность, если встроенный воркер упал. Прогресс джобы тоже пишется в поток Redis (`JOB_EVENTS_MAXLEN`, `JOB_EVENTS_TTL_SEC`, `JOB_EVENTS_HEARTBEAT_SEC`, `JOB_EVENTS_MAX_CONNECTIONS`). `GET /v1/context-jobs/{id}/events` сначала отдаёт снимок `meta.json`, затем новые события.

Если детектор не собрал ни timeline, ни params (проза / навигация) или не нашёл подписей статей, fact-строк нет: статус может быть `succeeded` с пустым context. Это layout. Подробности: [layout.md](layout.md).

Заголовки секций (`abstract`) и счётчики (`index`) **не теряются**: они строки своего блока. Значения по оси — массив на строке `fact` / `flag` / `helper`; у params — роли колонок и значения только в value-колонках. Формула строки одна. Cell-level adjacency и AST — в IR / [graph.md](graph.md). Даунстрим видит лейбл, `label_path`, соседей по формульным ссылкам строк (большой диапазон, который читает строка, — один id в `neighbor_ranges`, описанный один раз в блоке `ranges` верхнего уровня: границы, число ячеек и строки-читатели; строкам внутри диапазона обратные ссылки не пишутся), формулу, hints и кэш.

Markdown пишет **полноту контента** как `1.00 (rows/rows layout rows)`: каждая строка layout опубликованного блока есть в документе.

## Статусы джоба

| Статус | Смысл |
| --- | --- |
| `queued` / `running` | Ещё считается |
| `succeeded` | Документы готовы |
| `failed` | Ошибка пайплайна, процесс книги остановлен серверным `JOB_TIMEOUT_SEC` (`error` = `TimeoutError`), воркер умер (`error` = `process_lost`) или его убила нехватка памяти (`error` = `oom_killed`), или GET увидел, что джобы RQ нет (`error` = `queue_lost`). Годного context нет |

Старые снимки могут ещё говорить `needs_input` или `degraded`. Такая джоба уже закончена, те же четыре документа отдаются.

## Что записано в строке

Hints берутся из подписи и ячейки единицы: `unit` (`money` / `count` / `rate` / `ratio` / `years` / `price` / `date`), `unit_per`, `currency` (GBP/EUR/USD/RUB) и `scale` (`unit` / `k` / `m` / `bn`). `k£` в лейбле или ячейке Units — money, GBP и `k`. `тыс. руб.` / `млн ₽` / `млрд руб.` — money, RUB и `k` / `m` / `bn`; просто `руб.` — `unit`. `RURm` / `mRUB` / `RUB mn` — money, RUB и `m`; одно `RUR` — RUB со шкалой `unit`; `USD bn`, `EURk` и `RUB'000` несут `bn` / `k`. Подпись единицы в лейбле шапки периодов применяется к блоку. Строка единицы внутри секции действует до следующей секции. Ячейка единицы на самой строке важнее. Валюта только из числового формата (`[$₽-419]`) оставляет `scale` пустым; `[$-419]` валюты не задаёт.

Явная единица строки важнее конфликтующих числовых форматов. При разрешении такого конфликта ячейка единицы имеет приоритет над подписью. В таком конфликте для явной денежной единицы валюта и масштаб берутся из одного источника. Без явной единицы разные валюты в активных форматах не дают общей валюты и множителя, разные размерности не дают общей единицы. Настоящий оператор процента по-прежнему может переопределить денежную подпись, если форматы не противоречат процентной размерности.

Relations блока по форме формулы — `alias`, `aggregate`, `difference` и `roll_forward`. Это не второй каталог строки. `roll_forward` — ссылка на предыдущую колонку того же листа; предыдущая колонка другого листа — `alias` (листы часто сдвигают сетку периодов на колонку).
