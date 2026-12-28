<div align="center">
<table border="0">
<tr>
<td width="140" valign="top">
  <img src="assets/LocalRAG-logo-s.png" width="112" alt="לוגו LocalRAG" style="border-radius: 10px;">
</td>
<td valign="middle">
  <h1>LocalRAG</h1>
  <p><strong>RAG רב-לשוני בגישת local-first לשאלות על מסמכים פרטיים</strong></p>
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

LocalRAG היא אפליקציית Retrieval-Augmented Generation מקומית למענה על שאלות על קבצים פרטיים במחשב שלך. זהו פרויקט הנדסי עצמאי המתמקד במערכות AI מקומיות, חוויית משתמש רב-לשונית, איכות אחזור, יכולת הסבר ומשמעת ריליס.

## תצוגת ממשק

![מסך הבית של LocalRAG](assets/screenshots/localrag-home-en.png)

## למה הפרויקט הזה קיים

הרבה הדגמות RAG נראות טוב על סט נתונים נקי לדוגמה ומתפרקות על תיקיות מקומיות אמיתיות: פורמטים מעורבים, OCR רועש, תוכן רב-לשוני, שמות קבצים לא עקביים ויכולת חלשה לעקוב אחרי המקור. LocalRAG הוא ניסיון לפתור את זה בצורה כנה יותר.

הפרויקט נבנה במכוון סביב אילוצים מעשיים:

- כברירת מחדל המסמכים מעובדים מקומית
- מענה רב-לשוני הוא דרישת ליבה
- התשובות חייבות להיות מוסברות וקשורות למקור
- האחזור חייב להתמודד עם PDF כבד ב-OCR ועם קורפוס מעורב
- בדיקות ריליס צריכות למדוד איכות תשובות, לא רק אם השרת עלה

## סטאק טכנולוגי

### Backend ו-API

- `Python 3.13`
- `FastAPI`
- תבניות `Jinja2` מרונדרות בשרת
- `HTMX` endpoints לרענון חלקי של ה-UI
- `vanilla JavaScript` להתנהגות לקוח ולמצב ההגדרות

### צינור RAG

- `Ollama` לאינפרנס לוקאלי של LLM
- `FAISS` לחיפוש וקטורי מתמשך
- `intfloat/multilingual-e5-large` עבור embeddings
- `LangChain` splitters/loaders כאשר זה מתאים
- היוריסטיקות מותאמות ל-hybrid retrieval, reranking ועדיפות מקורות
- provenance עם נתיב קובץ, מספר עמוד וטווחי שורות

### שכבת מוצר ו-UX

- ממשק רב-לשוני: `English`, `Russian`, `Dutch`, `Chinese`, `Hebrew`
- הפרדה בין שפת הממשק לשפת התשובה
- תפקידי תשובה מובנים: `אנליסט`, `מהנדס`, `ארכיונאי`
- shared custom roles עם prompt, שפה, מודל, סגנון ואיור משלהם
- מנהל מודלים של Ollama ובורר תיקיית מסמכים בתוך האפליקציה

### Delivery ואיכות

- `Docker Compose`
- `pytest`
- release smoke checks
- הרצת eval מורחבת עם quality gate assertions
- `GitLab CI` עבור build ו-release checks במהלך הפיתוח
- אינטגרציה עם `Kiwi TCMS` לניהול בדיקות מובנה

## סקירת ארכיטקטורה

```mermaid
flowchart LR
    A["מסמכים\nPDF DOCX TXT Markdown HTML Code"] --> B["Loaders ו-splitters"]
    B --> C["Embeddings\nמקומית או דרך API"]
    C --> D["FAISS index"]
    Q["שאלת משתמש"] --> E["Hybrid retrieval ו-reranking"]
    D --> E
    E --> F["Role-aware prompt builder"]
    F --> G["Ollama או API לתשובות"]
    G --> H["תשובה"]
    E --> I["Source provenance\nקובץ עמוד שורות"]
    I --> H
```

ברמה גבוהה הזרימה נראית כך:

1. טעינה ונרמול של קבצים מקומיים.
2. פיצול התוכן ל-chunks והוספת מטא-דאטה.
3. בניית embeddings ושמירת אינדקס FAISS.
4. שליפת chunks מועמדים בעזרת hybrid scoring.
5. הפעלת role-aware prompting וחוקי שפת תשובה.
6. החזרת התשובה יחד עם הקשר מקור מבוסס.

## מה מימשתי

הערך של הפרויקט הזה אינו רק רשימת הטכנולוגיות. החלק המעניין נמצא בפרטים.

- בניתי אפליקציית RAG מקומית רב-לשונית סביב FastAPI, Ollama ו-FAISS.
- הוספתי mapping בין host path ל-container path כך שה-UI מציג נתיבי מערכת אמיתיים בעוד Docker משתמש ב-mounts פנימיים.
- מימשתי source provenance עם נתיב קובץ, הפניות לעמודים וטווחי שורות מדויקים בפאנל ההקשר.
- הוספתי תפקידי תשובה עם master prompts ניתנים לעריכה ומערכת shared custom roles בצד השרת.
- הוספתי ברירות מחדל לכל תפקיד עבור שפת תשובה, מודל, סגנון ואיור.
- בניתי Ollama model manager ישירות בתוך ה-UI, כולל התקנה, מחיקה ובחירת ברירת מחדל בדפדפן.
- שיפרתי את איכות האחזור עבור PDF כבד ב-OCR ועבור שאילתות title/cover באמצעות hybrid scoring והיוריסטיקות source-aware.
- הוספתי eval pipeline שחוזר על עצמו ו-release quality gate במקום להסתמך רק על smoke tests.
- שילבתי את תהליך העבודה עם Kiwi TCMS לצורך בדיקות פורמליות במהלך הפיתוח.

## מיקוד הנדסי

הפרויקט הזה משקף את ה-trade-offs ההנדסיים שחשובים לי:

- הקבצים ואינדקס FAISS נשארים אצלכם. חיבור מודל דרך API מעביר נתונים לשירות שבחרתם.
- `Grounded answers`: provenance חשוב יותר מגנרציה מרשימה.
- `Multilingual product thinking`: שפת ממשק ושפת תשובה הן concerns שונים.
- `Pragmatic release discipline`: בדיקות, smoke, eval ו-quality gates כולם חשובים.
- `Real-world retrieval quality`: קורפוסים מעורבים ו-OCR לא מושלם הם אילוצים מהותיים, לא שוליים.

## עיקרי היכולות

- שאלות ותשובות מקומיות על PDF, DOCX, TXT, Markdown, HTML, JSON, CSV, YAML וקוד מקור.
- Hybrid retrieval עם source provenance, הפניות לעמודים וטווחי שורות בפאנל ההקשר.
- הפרדה בין שפת הממשק לשפת התשובה.
- תפקידי תשובה מובנים: אנליסט, מהנדס, ארכיונאי.
- role prompts ניתנים לעריכה, role artwork ו-shared custom roles בצד השרת.
- Ollama model manager מובנה בחלון ההגדרות.
- מערך של 30 שאלות להערכה נפרדת של Server ושל Web. שתי הבדיקות עדיין פתוחות.

## ברירת המחדל של סביבת ההרצה

ברירות המחדל הנוכחיות המכוונות לריליס:

- גרסת האפליקציה: `0.11.1`
- מודל ברירת מחדל לתשובות: `gemma4:12b-it-qat`
- מודל embeddings: `intfloat/multilingual-e5-large`
- נתיב מסמכים ב-Windows host: `C:\Temp\PDF`
- נתיב מסמכים בתוך הקונטיינר: `/hostfs/c/Temp/PDF`
- כתובת האפליקציה: `http://localhost:7860`
- תיעוד API: `http://localhost:7860/docs`

בהתקנה חדשה מודל ברירת המחדל הוא [Gemma 4 12B QAT](https://ollama.com/library/gemma4:12b-it-qat) (הורדה של 7.2 GB). למחשב חלש יותר מומלץ לבחור ב־[Gemma 4 E4B QAT](https://ollama.com/library/gemma4:e4b-it-qat) (6.1 GB). לשם כך הגדירו `LLM_MODEL=gemma4:e4b-it-qat` בקובץ `.env` לפני הפעלת Web. לתחנות עבודה אפשר לבחור גם ב־[Qwen 4](https://ollama.com/library/qwen4/tags) (37 GB) או ב־[Qwen 3.8](https://ollama.com/library/qwen3.8/tags) (18–19 GB). בעת עדכון נשמר המודל שהגדרתם.

כדי להפעיל את Web עם Qwen 4, הגדירו `LLM_MODEL=qwen4:35b-a3b` בקובץ `.env` לפני הפעלת Compose. אם הגדרתם גרסת Ollama, עדכנו אותה ל־`OLLAMA_TAG=0.40.26`. הממשק יוריד את המודל המקומי שבחרתם. אפשר גם להוריד את Qwen 4 מאוחר יותר במסך המודלים ולבחור בו כברירת מחדל. להוראות עבור Server ראו [מדריך למחשב](docs/server/linux-nas.ru.md#выбор-модели-ответов).

בהתקנה חדשה של Web הגדירו את תיקיית המסמכים ב[קובץ לדוגמה של Qwen 4](.env.qwen4.example) ושמרו אותו בשם `.env`. בשדרוג שמרו על ההגדרות הקיימות.

קטלוג ה-embeddings כולל את `intfloat/multilingual-e5-large` (ברירת מחדל יציבה), `BAAI/bge-m3`, `Alibaba-NLP/gte-multilingual-base`, `Qwen/Qwen3-Embedding-0.6B` ואת `google/embeddinggemma-300m` כאפשרות. שינוי המודל או גרסת המתאם בונה מחדש את אינדקס FAISS; EmbeddingGemma דורש גם אישור של רישיון Hugging Face.

## התחלה מהירה

להקמת שרת משלכם, בחרו ב[מדריך ל־Docker Desktop במחשב עם כרטיס NVIDIA](docs/server/linux-nas.ru.md#пк-с-nvidia-и-docker-desktop) או ב[מדריך ההתחלה המהירה ל־Linux ול־NAS](docs/server/linux-nas.ru.md#первый-запуск-на-cpu). שני המדריכים ברוסית. במחשב האישי אפשר להשתמש במודלים של Ollama ובמטמון של E5 שכבר נמצאים במחשב.

אם [LocalRAG Server](docs/server/linux-nas.ru.md) כבר פועל, הריצו את הפקודות הבאות מתיקיית השורש של הפרויקט בסביבת Python חדשה מגרסה 3.10 ומעלה. החליפו את כתובת השרת ואת הנתיב לקובץ מפתח השאילתות בפרטים שלכם. בדקו עם מנהל השרת אילו שירותים מעבדים את המסמכים והשאלות. הוראות להפעלת יישום הווב המקומי מופיעות בהמשך.

```sh
python -m pip install .
localrag ask "עד מתי צריך להגיש את הדוח?" --language he --server https://rag.example.org --key-file ~/secrets/query.key
```

לשימוש חוזר שמרו את כתובת השרת ואת הנתיב לקובץ המפתח באמצעות הפקודה `localrag init --server https://rag.example.org --key-file ~/secrets/query.key`.

### זרימת עבודה רגילה ב-Windows

1. התקן Docker Desktop.
2. שכפל את המאגר:

   ```sh
   git clone https://github.com/Sergey360/LocalRAG.git
   cd LocalRAG
   ```

3. בדוק את `.env.example`; צור `.env` רק אם צריך overrides.
4. שים את המסמכים ב-`C:\Temp\PDF`.
5. הפעילו את LocalRAG Web. כברירת מחדל, החיפוש ויצירת התשובות מתבצעים במעבד הראשי (CPU). דרישות הזיכרון ומהירות העבודה תלויות במודלים שבחרתם.

   ```sh
   docker compose up -d --build
   ```

   אם ל־Docker יש גישה לכרטיס מסך של NVIDIA, אפשר להאיץ את החיפוש ואת יצירת התשובות באמצעות הפקודה הבאה במקום הקודמת. השתמשו בה גם בעת שדרוג כדי לשמור על ההאצה.

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
   ```

   כדי לחזור לעבודה עם המעבד הראשי, הריצו את הפקודה הראשונה באותה תיקיית פרויקט. שמרו על אמצעי האחסון של Docker כדי להשתמש שוב במודלים שכבר הורדתם.

6. להפעלה עם המעבד הראשי אפשר גם להשתמש בסקריפטים הבאים.

   ```powershell
   .\start_localrag.bat
   ```

   ```bash
   bash start_localrag.sh
   ```

   מצב פיתוח מופעל במפורש:

   ```powershell
   .\start_localrag.bat dev
   ```

   ```bash
   bash start_localrag.sh dev
   ```

7. פתח את הממשק ב-`http://localhost:7860`.

ממשק Web פועל ללא סיסמה. Compose קושר את היציאות של Web ושל Ollama לכתובת `127.0.0.1` במחשב הזה. לגישה למסמכים ממחשבים אחרים, השתמשו [בשרת עם מפתחות גישה](docs/server/linux-nas.ru.md#удалённый-доступ-обновление-и-резервная-копия).

### Linux או נתיב מותאם אישית

אם אינך משתמש בנתיב ברירת המחדל של Windows, הגדר את המשתנים הבאים:

- `HOST_FS_ROOT`
- `HOST_FS_MOUNT`
- `DOCS_PATH`
- `HOST_DOCS_PATH`

האפליקציה מציגה את נתיב ה-host ב-UI, בעוד שבתוך הקונטיינר נעשה שימוש בנתיב הפנימי הממופה.

## הפניה להגדרות

| משתנה | תפקיד | ברירת מחדל |
| --- | --- | --- |
| `APP_VERSION` | גרסת האפליקציה ב-UI וב-API | `0.11.1` |
| `LLM_MODEL` | מודל ברירת המחדל לתשובות | `gemma4:12b-it-qat` |
| `EMBED_MODEL` | מודל embeddings | `intfloat/multilingual-e5-large` |
| `HOST_FS_ROOT` | שורש host שממופה לקונטיינר | `C:/` |
| `HOST_FS_MOUNT` | נקודת mount בתוך הקונטיינר | `/hostfs/c` |
| `DOCS_PATH` | נתיב המסמכים הפנימי בקונטיינר | `/hostfs/c/Temp/PDF` |
| `HOST_DOCS_PATH` | נתיב המסמכים שמוצג ב-UI | `C:\Temp\PDF` |
| `OLLAMA_BASE_URL` | כתובת Ollama שבה האפליקציה משתמשת | `http://ollama:11434` |

## חיפוש בקובצי PDF סרוקים

בשימוש ב־Docker יש להגדיר `LOCALRAG_PDF_OCR=1` בקובץ `.env` עבור Web או בקובץ `.env.server` עבור Server ולהריץ שוב את פקודת Compose הרגילה עם `--build`. זיהוי הטקסט ברוסית ובאנגלית מתבצע במחשב המקומי. התוצאות מפנות לעמוד המקורי בקובץ. שינוי ההגדרה גורם לבנייה מחדש של האינדקס. אם הוגדר שירות API לחישוב וקטורים, גם הטקסט שזוהה נשלח אליו בזמן בניית האינדקס.

## חיבור מודלים דרך API

ב־Web וב־Server אפשר לבחור בנפרד שירות לתשובות ושירות לחיפוש עם API תואם OpenAI. כברירת מחדל שני המודלים פועלים מקומית.

- לתשובות הגדירו את `LLM_MODEL` ואת `LOCALRAG_ANSWER_API_BASE_URL` ובמידת הצורך גם את `LOCALRAG_ANSWER_API_KEY`. השירות יקבל את השאלה, ההנחיות, הקטעים שנמצאו ושמות המקורות.
- לחיפוש הגדירו את `EMBED_MODEL` ואת `LOCALRAG_EMBEDDING_API_BASE_URL` ובמידת הצורך גם את `LOCALRAG_EMBEDDING_API_KEY`. השירות יקבל טקסט ושמות קבצים בזמן יצירת האינדקס, שיכולה להתחיל כבר בהפעלה, ובהמשך את שאילתות החיפוש. שינוי המודל או כתובת השירות לחיפוש מחייב בנייה מחדש של האינדקס.

לפני ההפעלה בדקו את תיקיית המסמכים. הגדירו לכל שירות את שם המודל המדויק ואת כתובת הבסיס, למשל `https://models.example.org/v1`, בקובץ `.env` עבור Web או `.env.server` עבור Server. שמרו על סודיות המפתחות. [דרישות ה־API](docs/server/api-v1-contract.md#optional-model-apis).

בחיבור חדש ל־API, ‏Web משתמש בתיקייה שב־`HOST_DOCS_PATH`. בדקו אותה לפני ההפעלה מחדש.

## איכות, בדיקות ושער Release

הריצו את הבדיקות המקומיות מתיקיית השורש של הפרויקט.

```sh
pytest -q
```

בדקו את קובצי ההערכה באופן מקומי. הפקודה אינה טוענת מודל ואינה שולחת שאלות.

```sh
python scripts/benchmark_contract.py --seed eval/benchmarks/rag_eval_extended.v3.json --manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --preflight
```

בגרסה 3.0.0 שאלה 30 עוסקת במספר המהדורה של ספר לימוד הקריאה שיצא ב־1987. עם הקבצים המצורפים צפוי קוד יציאה 1. השאלות עדיין ממתינות לבדיקה עצמאית וחבילת המקורות הפרטית אינה כלולה בהפצה הציבורית. קוד 2 מציין שגיאה בקלט.

בצעו בנפרד את בדיקות [Server v2](docs/server/server-v1-evaluation.md) ו־[Web v2](docs/server/web-v2-evaluation.md) עבור אותה גרסה מועמדת. בכל ממשק יש לאסוף את כל 30 התשובות ולבדוק כל טענה באופן עצמאי. ב־Web צריך גם לקשר כל תשובה לתוצאות האחזור המקורי. משימת ה־CI האופציונלית בודקת דוח Web קיים.

[בדיקת העשן של Web](RELEASE.md#release-smoke-checklist) שולחת שאלה אחת למופע פעיל. הריצו אותה רק בסביבת בדיקה מאושרת עם המודל ותיקיית המסמכים הצפויים.

## נקודות קצה של API

נקודות הקצה הבאות שייכות ליישום הווב המקומי. לחיבור לשרת השתמשו ב־[API v1](docs/server/api-v1-contract.md).

- `GET /` — ממשק ווב
- `POST /api/ask` — שליחת שאלה
- `GET /api/status` — מצב האינדקס
- `GET /api/health` — JSON של liveness/readiness
- `GET /api/meta` — גרסה ומטא-דאטה של runtime
- `GET /api/models` — רשימת מודלים מותקנים
- `POST /api/reindex` — הפעלת אינדוקס מחדש
- `GET /docs` — Swagger UI

## קבצים חשובים בפרויקט

- `main.py` — אפליקציית FastAPI ו-web endpoints
- `app/app.py` — אחזור, אינדוקס, קריאות למודלים ולוגיקת runtime
- `web/` — templates, styles ולוגיקת frontend
- `tests/` — בדיקות API, retrieval, roles ו-eval
- `scripts/model_eval.py` — הרצת eval מורחב
- `scripts/assert_eval_gate.py` — בדיקת ספי quality לריליס
- `RELEASE.md` — checklist לשחרור והערות packaging

## רישיון

MIT

## Maintainer

Sergey360

- GitHub: <https://github.com/Sergey360/LocalRAG>
