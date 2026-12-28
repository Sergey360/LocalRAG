<div align="center">
<table border="0">
<tr>
<td width="140" valign="top">
  <img src="assets/LocalRAG-logo-s.png" width="112" alt="LocalRAG-logo" style="border-radius: 10px;">
</td>
<td valign="middle">
  <h1>LocalRAG</h1>
  <p><strong>Local-first meertalige RAG voor vraagbeantwoording over privé-documenten</strong></p>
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

LocalRAG is een lokale Retrieval-Augmented Generation-applicatie voor het beantwoorden van vragen over privébestanden op je eigen machine. Het is een onafhankelijk engineeringproject gericht op lokale AI-systemen, meertalige UX, retrievalkwaliteit, uitlegbaarheid en release-discipline.

## Interfacevoorbeeld

![LocalRAG startscherm](assets/screenshots/localrag-home-en.png)

## Waarom Dit Project Bestaat

Veel RAG-demo's zien er goed uit op een schone voorbeelddataset en vallen uit elkaar op echte lokale mappen: gemengde formaten, rommelige OCR, meertalige inhoud, inconsistente bestandsnamen en zwakke brontraceerbaarheid. LocalRAG is mijn poging om dat eerlijker op te lossen.

Het project is bewust gebouwd rond praktische beperkingen:

- standaard lokale verwerking van documenten
- meertalige vraagbeantwoording is een kernvereiste
- antwoorden moeten uitlegbaar zijn en aan bronnen gekoppeld blijven
- retrieval moet OCR-zware PDF's en gemengde corpora aankunnen
- release-checks moeten antwoordkwaliteit meten, niet alleen of de server start

## Tech Stack

### Backend en API

- `Python 3.13`
- `FastAPI`
- server-gerenderde `Jinja2`-templates
- `HTMX`-endpoints voor gedeeltelijke UI-verversing
- `vanilla JavaScript` voor clientgedrag en instellingenstatus

### RAG-Pipeline

- `Ollama` voor lokale LLM-inferentie
- `FAISS` voor persistente vectorzoekopslag
- `intfloat/multilingual-e5-large` voor embeddings
- `LangChain` splitters/loaders waar dat zinvol is
- eigen heuristieken voor hybride retrieval, reranking en bronprioriteit
- provenance met bestandspad, paginanummer en regelnummers

### Product- en UX-Laag

- meertalige UI: `English`, `Russian`, `Dutch`, `Chinese`, `Hebrew`
- gescheiden taal voor interface en antwoord
- ingebouwde antwoordrollen: `Analist`, `Engineer`, `Archivaris`
- shared custom roles met eigen prompt, taal, model, stijl en illustratie
- ingebouwde Ollama model manager en documentenmapkiezer

### Delivery en Kwaliteit

- `Docker Compose`
- `pytest`
- release smoke checks
- uitgebreide RAG-eval runner met quality gate assertions
- `GitLab CI` voor build- en releasechecks tijdens ontwikkeling
- `Kiwi TCMS`-integratie voor gestructureerd testbeheer

## Architectuuroverzicht

```mermaid
flowchart LR
    A["Documenten\nPDF DOCX TXT Markdown HTML Code"] --> B["Loaders en splitters"]
    B --> C["Embeddings\nlokaal of via API"]
    C --> D["FAISS-index"]
    Q["Vraag van gebruiker"] --> E["Hybride retrieval en reranking"]
    D --> E
    E --> F["Role-aware prompt builder"]
    F --> G["Ollama of antwoord-API"]
    G --> H["Antwoord"]
    E --> I["Source provenance\nbestand pagina regels"]
    I --> H
```

Op hoog niveau werkt de flow zo:

1. Lokale bestanden laden en normaliseren.
2. Inhoud in chunks splitsen en metadata toevoegen.
3. Embeddings bouwen en een FAISS-index opslaan.
4. Kandidaat-chunks ophalen met hybride scoring.
5. Role-aware prompting en antwoordtaalregels toepassen.
6. Het antwoord teruggeven samen met herleidbare broncontext.

## Wat Ik Heb Geïmplementeerd

De waarde van dit project zit niet alleen in de stacklijst. Het interessante werk zit in de details.

- Een meertalige lokale RAG-app gebouwd rond FastAPI, Ollama en FAISS.
- Hostpad-naar-containerpad-mapping toegevoegd zodat de UI echte systeempaden toont terwijl Docker interne mounts gebruikt.
- Source provenance geïmplementeerd met bestandspad, paginareferenties en exacte regelnummers in het contextpaneel.
- Antwoordrollen toegevoegd met bewerkbare master prompts en een gedeeld server-side custom-role-systeem.
- Per rol standaardinstellingen toegevoegd voor antwoordtaal, model, stijl en illustratie.
- Een Ollama model manager direct in de UI gebouwd, inclusief installeren, verwijderen en browser-default selectie.
- Retrievalkwaliteit verbeterd voor OCR-zware PDF's en title/cover-vragen via hybride scoring en source-aware heuristieken.
- Een herhaalbare eval-pipeline en een release quality gate toegevoegd in plaats van alleen smoke-tests.
- De workflow geïntegreerd met Kiwi TCMS voor geformaliseerd testen tijdens ontwikkeling.

## Engineeringfocus

Dit project weerspiegelt de engineering trade-offs die ik belangrijk vind:

- Bestanden en de FAISS-index blijven bij jou. Als je een model via een API koppelt, ontvangt de gekozen dienst gegevens.
- `Grounded answers`: provenance is belangrijker dan flitsende generatie.
- `Multilingual product thinking`: interface- en antwoordtaal zijn verschillende concerns.
- `Pragmatic release discipline`: tests, smoke, eval en quality gates doen er allemaal toe.
- `Real-world retrieval quality`: gemengde corpora en imperfecte OCR zijn eerste-klas beperkingen, geen bijzaken.

## Hoogtepunten

- Lokale Q&A over PDF, DOCX, TXT, Markdown, HTML, JSON, CSV, YAML en broncodebestanden.
- Hybride retrieval met source provenance, paginareferenties en regelnummers in het contextvenster.
- Gescheiden interface- en antwoordtaal.
- Ingebouwde antwoordrollen: Analist, Engineer, Archivaris.
- Bewerkbare role prompts, role artwork en server-side shared custom roles.
- Ingebouwde Ollama model manager in het instellingenvenster.
- Een set van 30 vragen voor afzonderlijke beoordelingen van Server en Web. Beide beoordelingen staan nog open.

## Standaard Runtime Voor Dit Project

Huidige releasegerichte defaults:

- App-versie: `0.11.1`
- Standaard antwoordmodel: `gemma4:12b-it-qat`
- Embedding-model: `intfloat/multilingual-e5-large`
- Windows host-documentpad: `C:\Temp\PDF`
- Container-documentpad: `/hostfs/c/Temp/PDF`
- App-URL: `http://localhost:7860`
- API-docs: `http://localhost:7860/docs`

Nieuwe installaties gebruiken [Gemma 4 12B QAT](https://ollama.com/library/gemma4:12b-it-qat) (download van 7,2 GB). Voor een minder krachtige pc kies je [Gemma 4 E4B QAT](https://ollama.com/library/gemma4:e4b-it-qat) (6,1 GB). Zet daarvoor `LLM_MODEL=gemma4:e4b-it-qat` in `.env` voordat je Web start. [Qwen 4](https://ollama.com/library/qwen4/tags) (37 GB) en [Qwen 3.8](https://ollama.com/library/qwen3.8/tags) (18–19 GB) blijven beschikbaar voor werkstations. Bij een update blijft je ingestelde model behouden.

Voor Web met Qwen 4 zet je `LLM_MODEL=qwen4:35b-a3b` in `.env` voordat je Compose start. Heb je de Ollama-versie vastgelegd, gebruik dan `OLLAMA_TAG=0.40.26`. Web downloadt het gekozen lokale model. Je kunt Qwen 4 ook later via Modellen downloaden en als standaard instellen. Zie de [pc-handleiding](docs/server/linux-nas.ru.md#выбор-модели-ответов) voor Server.

Stel bij een nieuwe Web-installatie de documentenmap in het [Qwen 4-voorbeeld](.env.qwen4.example) in en sla het bestand op als `.env`. Behoud bij een upgrade je eigen instellingen.

De embeddingcatalogus bevat `intfloat/multilingual-e5-large` (stabiele standaard), `BAAI/bge-m3`, `Alibaba-NLP/gte-multilingual-base`, `Qwen/Qwen3-Embedding-0.6B` en optioneel `google/embeddinggemma-300m`. Een ander model of een nieuwe adapterversie bouwt de FAISS-index opnieuw op; voor EmbeddingGemma moet ook de Hugging Face-licentie worden geaccepteerd.

## Snelle Start

Wil je zelf een server opzetten? Kies de [handleiding voor Docker Desktop op een pc met NVIDIA](docs/server/linux-nas.ru.md#пк-с-nvidia-и-docker-desktop) of de [snelstartgids voor Linux en NAS](docs/server/linux-nas.ru.md#первый-запуск-на-cpu). Beide zijn in het Russisch. Op je pc kun je bestaande Ollama-modellen en de E5-cache gebruiken.

Draait [LocalRAG Server](docs/server/linux-nas.ru.md) al? Voer deze opdrachten uit in de hoofdmap van het project in een nieuwe Python-omgeving (3.10 of hoger). Vul je serveradres en het pad naar je sleutelbestand voor vragen in. Vraag de beheerder welke diensten documenten en vragen verwerken. De instructies voor de lokale webapp staan hieronder.

```sh
python -m pip install .
localrag ask "Wanneer moet het rapport klaar zijn?" --language nl --server https://rag.example.org --key-file ~/secrets/query.key
```

Sla het serveradres en het pad naar het sleutelbestand voor volgende vragen op met `localrag init --server https://rag.example.org --key-file ~/secrets/query.key`.

### Standaard Windows-Flow

1. Installeer Docker Desktop.
2. Clone de repository:

   ```sh
   git clone https://github.com/Sergey360/LocalRAG.git
   cd LocalRAG
   ```

3. Controleer `.env.example`; maak alleen een `.env` aan als je overrides nodig hebt.
4. Plaats je documenten in `C:\Temp\PDF`.
5. Start LocalRAG Web. Standaard gebruikt LocalRAG de CPU om te zoeken en antwoorden te genereren. De benodigde hoeveelheid geheugen en de snelheid hangen af van de gekozen modellen.

   ```sh
   docker compose up -d --build
   ```

   Als Docker toegang heeft tot een NVIDIA-videokaart, kun je in plaats van de vorige opdracht de volgende uitvoeren om GPU-versnelling in te schakelen. Gebruik deze opdracht ook na een update om de GPU te blijven gebruiken.

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
   ```

   Voer de eerste opdracht in dezelfde projectmap uit om terug te schakelen naar de CPU. Laat de volumes staan om de modellen opnieuw te gebruiken.

6. Voor gebruik met de CPU kun je ook de startscripts gebruiken.

   ```powershell
   .\start_localrag.bat
   ```

   ```bash
   bash start_localrag.sh
   ```

   Development mode zet je expliciet aan:

   ```powershell
   .\start_localrag.bat dev
   ```

   ```bash
   bash start_localrag.sh dev
   ```

7. Open de UI op `http://localhost:7860`.

Web werkt zonder wachtwoord. Compose koppelt de poorten van Web en Ollama aan `127.0.0.1` op deze pc. Gebruik [Server met toegangssleutels](docs/server/linux-nas.ru.md#удалённый-доступ-обновление-и-резервная-копия) om documenten met andere computers te delen.

### Linux of Een Aangepast Pad

Als je niet het standaard Windows-pad gebruikt, pas dan deze variabelen aan:

- `HOST_FS_ROOT`
- `HOST_FS_MOUNT`
- `DOCS_PATH`
- `HOST_DOCS_PATH`

De app toont het hostpad in de UI, terwijl de container het gemapte interne pad gebruikt.

## Configuratiereferentie

| Variabele | Doel | Standaard |
| --- | --- | --- |
| `APP_VERSION` | Applicatieversie in UI en API | `0.11.1` |
| `LLM_MODEL` | Standaardmodel voor antwoorden | `gemma4:12b-it-qat` |
| `EMBED_MODEL` | Embedding-model | `intfloat/multilingual-e5-large` |
| `HOST_FS_ROOT` | Host-root die in de container wordt gemount | `C:/` |
| `HOST_FS_MOUNT` | Mountpoint in de container | `/hostfs/c` |
| `DOCS_PATH` | Intern containerpad voor documenten | `/hostfs/c/Temp/PDF` |
| `HOST_DOCS_PATH` | Hostpad dat in de UI wordt getoond | `C:\Temp\PDF` |
| `OLLAMA_BASE_URL` | Ollama-endpoint dat door de app wordt gebruikt | `http://ollama:11434` |

## Gescande pdf’s doorzoeken

Stel in Docker `LOCALRAG_PDF_OCR=1` in via `.env` voor Web of `.env.server` voor Server. Voer de gebruikelijke Compose-opdracht uit met `--build`. LocalRAG herkent Russische en Engelse tekst lokaal en verwijst naar de oorspronkelijke pdf-pagina. Als de instelling verandert, wordt de index opnieuw opgebouwd. Een gekoppelde embedding-API ontvangt bij het indexeren ook de herkende tekst.

## Modellen via een API koppelen

In Web en Server kun je aparte diensten met een OpenAI-compatibele API gebruiken voor antwoorden en zoekopdrachten. Standaard werken beide modellen lokaal.

- Stel voor antwoorden `LLM_MODEL`, `LOCALRAG_ANSWER_API_BASE_URL` en zo nodig `LOCALRAG_ANSWER_API_KEY` in. De dienst ontvangt de vraag, instructies, gevonden passages en bronnamen.
- Stel voor zoeken `EMBED_MODEL`, `LOCALRAG_EMBEDDING_API_BASE_URL` en zo nodig `LOCALRAG_EMBEDDING_API_KEY` in. De dienst ontvangt bij het indexeren tekst en bestandsnamen, mogelijk al bij het opstarten, en later de zoekopdrachten. Een ander zoekmodel of adres vereist een nieuwe index.

Controleer de documentmap voordat je start. Gebruik `.env` voor Web of `.env.server` voor Server. Geef per dienst de exacte modelnaam en de basis-URL op, bijvoorbeeld `https://models.example.org/v1`. Houd de sleutels privé. [API-vereisten](docs/server/api-v1-contract.md#optional-model-apis).

Bij een nieuwe API-verbinding gebruikt Web de map in `HOST_DOCS_PATH`. Controleer die map voordat u opnieuw start.

## Kwaliteit, Tests en Release Gate

Voer de lokale tests uit vanuit de hoofdmap van het project.

```sh
pytest -q
```

Controleer de benchmarkbestanden offline. De opdracht laadt geen model en verstuurt geen vragen.

```sh
python scripts/benchmark_contract.py --seed eval/benchmarks/rag_eval_extended.v3.json --manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --preflight
```

In versie 3.0.0 gaat vraag 30 over het druknummer van het leesboekje uit 1987. Met de meegeleverde bestanden is afsluitcode 1 te verwachten. De onafhankelijke beoordeling staat nog open en het besloten bronpakket ontbreekt in de openbare uitgave. Code 2 wijst op een invoerfout.

Controleer dezelfde kandidaat afzonderlijk volgens de procedures voor [Server v2](docs/server/server-v1-evaluation.md) en [Web v2](docs/server/web-v2-evaluation.md). Voor elke interface zijn alle 30 antwoorden en een onafhankelijke beoordeling van elke bewering nodig. Web vereist ook gegevens uit de oorspronkelijke zoekopdracht. De optionele CI-taak controleert een bestaand Web-rapport.

De [Web-smoketest](RELEASE.md#release-smoke-checklist) stuurt één vraag naar een draaiende instantie. Gebruik hiervoor een goedgekeurde testomgeving met het verwachte model en de juiste documentenmap.

## API-Endpoints

De onderstaande routes horen bij de lokale webapp. Gebruik voor de server [API v1](docs/server/api-v1-contract.md).

- `GET /` — webinterface
- `POST /api/ask` — stel een vraag
- `GET /api/status` — indexstatus
- `GET /api/health` — liveness- en readiness-JSON
- `GET /api/meta` — versie en runtime-metadata
- `GET /api/models` — lijst met geïnstalleerde modellen
- `POST /api/reindex` — start herindexering
- `GET /docs` — Swagger UI

## Belangrijke Projectbestanden

- `main.py` — FastAPI-app en web-endpoints
- `app/app.py` — retrieval, indexering, modelaanroepen en runtime-logica
- `web/` — templates, stijlen en frontend-logica
- `tests/` — API-, retrieval-, role- en eval-gerelateerde tests
- `scripts/model_eval.py` — runner voor uitgebreide eval
- `scripts/assert_eval_gate.py` — checker voor releasekwaliteitsdrempels
- `RELEASE.md` — release-checklist en packaging-notities

## Licentie

MIT

## Maintainer

Sergey360

- GitHub: <https://github.com/Sergey360/LocalRAG>
