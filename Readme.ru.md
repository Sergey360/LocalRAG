<div align="center">
<table border="0">
<tr>
<td width="140" valign="top">
  <img src="assets/LocalRAG-logo-s.png" width="112" alt="Логотип LocalRAG" style="border-radius: 10px;">
</td>
<td valign="middle">
  <h1>LocalRAG</h1>
  <p><strong>Локальный мультиязычный RAG для вопросов по приватным документам</strong></p>
  <p>
    <a href="Readme.md">English</a> ·
    <a href="Readme.ru.md">Русский</a> ·
    <a href="Readme.nl.md">Nederlands</a> ·
    <a href="Readme.zh.md">中文</a> ·
    <a href="Readme.he.md">עברית</a>
  </p>
  <p>
    <a href="https://github.com/Sergey360/LocalRAG"><img src="https://img.shields.io/badge/GitHub-source-blue" alt="GitHub source"></a>
    <a href="https://ollama.com"><img src="https://img.shields.io/badge/Ollama-local%20LLM-black" alt="Ollama"></a>
  </p>
  <p>
    <img src="https://img.shields.io/badge/python-3.13-blue" alt="Python 3.13">
    <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI">
    <img src="https://img.shields.io/badge/FAISS-vector%20search-7B61FF" alt="FAISS">
    <img src="https://img.shields.io/badge/docker-compose-2496ED" alt="Docker Compose">
    <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
    <img src="https://img.shields.io/badge/UI-5%20languages-6A5ACD" alt="5 UI languages">
  </p>
</td>
</tr>
</table>
</div>

LocalRAG отвечает на вопросы по вашим файлам и показывает, где нашёл ответ. Откройте папку в веб-интерфейсе или подключитесь к общему серверу через CLI. По умолчанию поиск и ответы работают на вашем компьютере. Для каждой задачи можно отдельно [подключить модель по API](docs/server/linux-nas.ru.md#модели-по-api).

## Как выглядит приложение

![Главный экран LocalRAG](assets/screenshots/localrag-home-en.png)

## Пример вопроса

В расписании на второй странице написано «Теплоход „Орион“ отходит от причала 41». Спросите «От какого причала отходит теплоход „Орион“?». Рядом с ответом можно сверить название файла, страницу и сам отрывок. Если расписание отсканировано, сначала [включите распознавание PDF](docs/server/linux-nas.ru.md#поиск-по-сканам-pdf).

Для проверки задайте и вопрос, на который в расписании нет ответа, например о цене билета. Если модель назвала сумму, проверьте, есть ли она в источнике. Само наличие ссылки не гарантирует точности.

## Технологический Стек

### Backend и API

- `Python 3.13`
- `FastAPI`
- серверные шаблоны `Jinja2`
- `HTMX` endpoints для частичного обновления UI
- `vanilla JavaScript` для клиентской логики и состояния настроек

### RAG-Конвейер

- `Ollama` для локального LLM inference
- `FAISS` для персистентного векторного поиска
- `intfloat/multilingual-e5-large` для эмбеддингов
- `LangChain` splitters/loaders там, где это уместно
- собственные эвристики hybrid retrieval, reranking и source-priority
- provenance с указанием файла, страницы и диапазонов строк

### Продуктовый и UX-Слой

- мультиязычный UI: `English`, `Russian`, `Dutch`, `Chinese`, `Hebrew`
- разделение языка интерфейса и языка ответа
- встроенные роли ответа: `Аналитик`, `Инженер`, `Архивариус`
- shared custom roles со своими prompt, языком, моделью, стилем и иллюстрацией
- встроенный менеджер моделей Ollama и выбор папки документов

### Поставка и Качество

- `Docker Compose`
- `pytest`
- release smoke checks
- расширенный RAG eval runner с quality gate
- `GitLab CI` для build и release checks в процессе разработки
- интеграция с `Kiwi TCMS` для структурированного тест-менеджмента

## Обзор Архитектуры

```mermaid
flowchart LR
    A["Документы\nPDF DOCX TXT Markdown HTML Code"] --> B["Загрузчики и разбиение"]
    B --> C["Эмбеддинги\nлокально или по API"]
    C --> D["FAISS index"]
    Q["Вопрос пользователя"] --> E["Гибридный retrieval и reranking"]
    D --> E
    E --> F["Role-aware prompt builder"]
    F --> G["Ollama или API ответов"]
    G --> H["Ответ"]
    E --> I["Source provenance\nфайл страница строки"]
    I --> H
```

На верхнем уровне поток выглядит так:

1. Загрузить и нормализовать локальные файлы.
2. Разбить содержимое на чанки и дополнить метаданными.
3. Построить эмбеддинги и сохранить индекс FAISS.
4. Найти кандидатные чанки через hybrid scoring.
5. Применить role-aware prompting и правила языка ответа.
6. Вернуть ответ вместе с привязанным к источнику контекстом.

## Что Именно Реализовано

Ценность проекта не в самом списке технологий, а в инженерных деталях.

- Построено мультиязычное локальное RAG-приложение на FastAPI, Ollama и FAISS.
- Добавлен mapping host path -> container path, чтобы UI показывал реальный системный путь, а Docker использовал внутренний mount.
- Реализован source provenance с указанием файла, страницы и точных диапазонов строк в панели контекста.
- Добавлены роли ответа с редактируемыми master prompt и shared server-side custom roles.
- Добавлены per-role defaults для языка ответа, модели, стиля и иллюстрации.
- Менеджер моделей Ollama встроен прямо в UI: установка, удаление и browser-default selection.
- Улучшено качество retrieval для OCR-heavy PDF и title/cover запросов через hybrid scoring и source-aware heuristics.
- Добавлен воспроизводимый eval pipeline и release quality gate вместо одних только smoke-тестов.
- Рабочий процесс интегрирован с Kiwi TCMS для формализованного тестирования в ходе разработки.

## Инженерный Фокус

Этот проект отражает инженерные компромиссы, которые для меня важны:

- Файлы и индекс остаются у вас. Внешние модели получают данные только при явном подключении.
- `Grounded answers`: provenance важнее, чем эффектная генерация.
- `Multilingual product thinking`: язык интерфейса и язык ответа — разные сущности.
- `Pragmatic release discipline`: важны тесты, smoke, eval и quality gates.
- `Real-world retrieval quality`: смешанный корпус и несовершенный OCR — это базовое ограничение, а не edge case.

## Ключевые Возможности

- Локальный Q&A по PDF, DOCX, TXT, Markdown, HTML, JSON, CSV, YAML и исходному коду.
- Гибридный retrieval с provenance, page references и line ranges в панели контекста.
- Раздельные язык интерфейса и язык ответа.
- Встроенные роли ответа: Аналитик, Инженер, Архивариус.
- Редактируемые role prompts, role artwork и server-side shared custom roles.
- Встроенный менеджер моделей Ollama в окне настроек.
- Набор из 30 вопросов для отдельных проверок Server и Web. Приёмка обоих интерфейсов ещё впереди.

## Настройки по умолчанию

- Версия приложения: `0.11.1`
- Модель ответа по умолчанию: `gemma4:12b-it-qat`
- Модель эмбеддингов: `intfloat/multilingual-e5-large`
- Хостовый путь к документам для Windows: `C:\Temp\PDF`
- Путь к документам внутри контейнера: `/hostfs/c/Temp/PDF`
- URL приложения: `http://localhost:7860`
- API docs: `http://localhost:7860/docs`

По умолчанию на вопросы отвечает [Gemma 4 12B QAT](https://ollama.com/library/gemma4:12b-it-qat) (загрузка 7,2 ГБ). Для менее мощного ПК подойдёт [Gemma 4 E4B QAT](https://ollama.com/library/gemma4:e4b-it-qat) (6,1 ГБ). Чтобы выбрать её, перед запуском Web укажите `LLM_MODEL=gemma4:e4b-it-qat` в `.env`. На мощном ПК можно выбрать [Qwen 4](https://ollama.com/library/qwen4/tags) (37 ГБ) и [Qwen 3.8](https://ollama.com/library/qwen3.8/tags) (18–19 ГБ). При обновлении сохранится модель, которую вы указали в настройках.

Чтобы сразу запустить Web с Qwen 4, укажите `LLM_MODEL=qwen4:35b-a3b` в `.env` перед запуском Compose. Если в этом файле уже указана версия Ollama, обновите её до `OLLAMA_TAG=0.40.26`. Web скачает выбранную локальную модель. Можно сделать это позже в разделе «Модели» и назначить Qwen 4 моделью по умолчанию. Для Server см. [инструкцию для ПК](docs/server/linux-nas.ru.md#выбор-модели-ответов).

Для новой установки Web укажите папку документов в [готовом профиле Qwen 4](.env.qwen4.example) и сохраните его как `.env`. При обновлении сохраните свои настройки.

В каталог эмбеддингов входят `intfloat/multilingual-e5-large` (стабильная модель по умолчанию), `BAAI/bge-m3`, `Alibaba-NLP/gte-multilingual-base`, `Qwen/Qwen3-Embedding-0.6B` и опциональная `google/embeddinggemma-300m`. При смене модели или версии адаптера FAISS-индекс перестраивается; для EmbeddingGemma также нужно принять лицензию на Hugging Face.

## Быстрый Старт

Для **нового сервера** выберите [ПК с NVIDIA и Docker Desktop](docs/server/linux-nas.ru.md#пк-с-nvidia-и-docker-desktop) или [запуск на CPU](docs/server/linux-nas.ru.md#первый-запуск-на-cpu). На ПК можно [подключить установленные модели Ollama и E5](docs/server/linux-nas.ru.md#установленные-модели-на-пк) без повторного скачивания.

Если [LocalRAG Server](docs/server/linux-nas.ru.md) уже запущен, откройте корень проекта в новом окружении Python 3.10+. Подставьте адрес сервера и путь к выданному файлу ключа для вопросов. О том, какие данные получает модель, уточните у владельца сервера. Инструкции для локального Web приведены ниже.

```sh
python -m pip install .
localrag ask "К какому сроку нужно сдать отчёт?" --language ru --server https://rag.example.org --key-file ~/secrets/query.key
```

Чтобы задавать следующие вопросы без этих флагов, сохраните адрес и путь к ключу командой `localrag init --server https://rag.example.org --key-file ~/secrets/query.key`.

### Стандартный Сценарий Для Windows

1. Установите Docker Desktop.
2. Клонируйте репозиторий:

   ```sh
   git clone https://github.com/Sergey360/LocalRAG.git
   cd LocalRAG
   ```

3. Проверьте `.env.example`; создавайте `.env` только если нужны overrides.
4. Положите документы в `C:\Temp\PDF`.
5. Запустите LocalRAG Web. По умолчанию для поиска и генерации ответов используется процессор. Требования к памяти и скорость работы зависят от выбранных моделей.

   ```sh
   docker compose up -d --build
   ```

   Чтобы включить ускорение на видеокарте NVIDIA или сохранить его при обновлении, используйте следующую команду вместо предыдущей. У Docker должен быть доступ к видеокарте.

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
   ```

   Чтобы вернуться к работе на процессоре, выполните первую команду в той же папке. Сохраните тома Docker, чтобы не скачивать модели заново.

6. Для запуска на процессоре также можно воспользоваться скриптами.

   ```powershell
   .\start_localrag.bat
   ```

   ```bash
   bash start_localrag.sh
   ```

   Режим разработки включается явно:

   ```powershell
   .\start_localrag.bat dev
   ```

   ```bash
   bash start_localrag.sh dev
   ```

7. Откройте UI: `http://localhost:7860`.

Web работает без пароля. Compose привязывает порты Web и Ollama к `127.0.0.1` на этом ПК. Для доступа с других компьютеров используйте [Server с ключами](docs/server/linux-nas.ru.md#удалённый-доступ-обновление-и-резервная-копия).

### Linux Или Нестандартный Путь

Если вы не используете путь по умолчанию для Windows, настройте:

- `HOST_FS_ROOT`
- `HOST_FS_MOUNT`
- `DOCS_PATH`
- `HOST_DOCS_PATH`

В интерфейсе показывается хостовый путь, а внутри контейнера используется внутренний mapping path.

## Основные Переменные Окружения

| Переменная | Назначение | Значение по умолчанию |
| --- | --- | --- |
| `APP_VERSION` | Версия приложения в UI и API | `0.11.1` |
| `LLM_MODEL` | Модель для ответов | `gemma4:12b-it-qat` |
| `EMBED_MODEL` | Модель эмбеддингов | `intfloat/multilingual-e5-large` |
| `HOST_FS_ROOT` | Корень хоста, монтируемый в контейнер | `C:/` |
| `HOST_FS_MOUNT` | Точка монтирования внутри контейнера | `/hostfs/c` |
| `DOCS_PATH` | Внутренний путь к документам | `/hostfs/c/Temp/PDF` |
| `HOST_DOCS_PATH` | Хостовый путь, показываемый в UI | `C:\Temp\PDF` |
| `OLLAMA_BASE_URL` | Адрес Ollama для приложения | `http://ollama:11434` |

## Поиск по сканам PDF

В Docker укажите `LOCALRAG_PDF_OCR=1` в `.env` для Web или в `.env.server` для Server. Повторите команду запуска Compose с флагом `--build`. LocalRAG распознаёт сканы на русском и английском языках на вашем ПК и указывает страницу исходного PDF. При смене режима индекс перестраивается. Если вы подключили эмбеддинги по API, сервис получит и распознанный текст. [Как включить распознавание](docs/server/linux-nas.ru.md#поиск-по-сканам-pdf).

## Модели по API

В Web и Server можно отдельно подключить модели ответов и поиска через API, совместимый с OpenAI. Например, оставьте поиск на ПК, а вопросы отправляйте модели на другой машине. Без дополнительных настроек обе модели работают локально.

- Для ответов укажите `LLM_MODEL`, `LOCALRAG_ANSWER_API_BASE_URL` и, если нужен ключ, `LOCALRAG_ANSWER_API_KEY`. Сервис получит вопрос, инструкции и найденные фрагменты с названиями источников.
- Для поиска укажите `EMBED_MODEL`, `LOCALRAG_EMBEDDING_API_BASE_URL` и при необходимости `LOCALRAG_EMBEDDING_API_KEY`. Сервис получит тексты и имена файлов уже при индексации, а затем поисковые запросы. Смена модели или адреса поиска потребует нового индекса.

Перед запуском проверьте папку документов и адреса в `.env` для Web или `.env.server` для Server. Для каждой роли укажите точное имя модели и базовый адрес, например `https://models.example.org/v1`. Выбор доступен в разделе «Модели». [Примеры настроек и запуск без Ollama](docs/server/linux-nas.ru.md#модели-по-api).

При новом подключении Web берёт папку из `HOST_DOCS_PATH`. Проверьте её до перезапуска.

## Качество, Тесты и Release Gate

Запустите локальные тесты из корня проекта.

```sh
pytest -q
```

Проверьте файлы эталона локально. Команда не загружает модель и не отправляет вопросы.

```sh
python scripts/benchmark_contract.py --seed eval/benchmarks/rag_eval_extended.v3.json --manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --preflight
```

В наборе 3.0.0 вопрос № 30 касается номера издания «Букваря» 1987 года. С файлами из поставки ожидается код выхода 1. Набор ждёт независимой проверки, а закрытый комплект источников в поставку не входит. Код 2 указывает на ошибку во входных данных.

Для одной версии приложения пройдите проверки [Server v2](docs/server/server-v1-evaluation.md) и [Web v2](docs/server/web-v2-evaluation.md) по отдельности. Для каждого интерфейса нужны 30 ответов и независимая проверка всех утверждений. Для Web нужна также связь ответа с исходным поиском. Необязательное задание CI проверяет уже собранный отчёт Web.

[Контрольный запрос Web](RELEASE.md#release-smoke-checklist) отправляет один вопрос работающему приложению. Запускайте его на согласованном стенде с указанными моделью и каталогом документов.

## API-Эндпоинты

Ниже перечислены маршруты локального Web. Для сервера используйте [API v1](docs/server/api-v1-contract.md).

- `GET /` — web interface
- `POST /api/ask` — задать вопрос
- `GET /api/status` — статус индекса
- `GET /api/health` — JSON liveness/readiness
- `GET /api/meta` — версия и runtime metadata
- `GET /api/models` — список установленных моделей
- `POST /api/reindex` — запустить переиндексацию
- `GET /docs` — Swagger UI

## Полезные Файлы Проекта

- `main.py` — FastAPI-приложение и web endpoints
- `app/app.py` — retrieval, индексация, model calls и runtime logic
- `web/` — шаблоны, стили и frontend logic
- `tests/` — API, retrieval, role и eval-related tests
- `scripts/model_eval.py` — runner для расширенного eval
- `scripts/assert_eval_gate.py` — проверка release quality threshold
- `docs/server-api-cli-concept.ru.md` — концепция LocalRAG Server, JSON API и CLI
- `RELEASE.md` — release checklist и packaging notes

## Лицензия

MIT

## Maintainer

Sergey360

- GitHub: <https://github.com/Sergey360/LocalRAG>
