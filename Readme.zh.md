<div align="center">
<table border="0">
<tr>
<td width="140" valign="top">
  <img src="assets/LocalRAG-logo-s.png" width="112" alt="LocalRAG 标志" style="border-radius: 10px;">
</td>
<td valign="middle">
  <h1>LocalRAG</h1>
  <p><strong>面向私有文档问答的本地优先多语言 RAG</strong></p>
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

LocalRAG 是一个本地 Retrieval-Augmented Generation 应用，用于在你自己的电脑上针对私有文件进行问答。它也是一个独立的工程项目，重点在于本地 AI 系统、多语言 UX、检索质量、可解释性以及发布流程纪律。

## 界面预览

![LocalRAG 主界面](assets/screenshots/localrag-home-en.png)

## 为什么要做这个项目

很多 RAG 演示在干净的示例数据集上看起来不错，但面对真实的本地文件夹就会失效：格式混杂、OCR 噪声、多语言内容、文件名不统一，以及来源追踪能力不足。LocalRAG 的目标就是更诚实地解决这些问题。

项目从一开始就围绕这些实际约束来设计：

- 默认在本地处理文档
- 多语言问答是核心需求
- 回答必须可解释并能追溯到来源
- 检索必须能应对 OCR 较重的 PDF 和混合语料
- 发布检查要衡量答案质量，而不仅仅是服务能否启动

## 技术栈

### 后端与 API

- `Python 3.13`
- `FastAPI`
- 服务端渲染的 `Jinja2` 模板
- 用于局部界面刷新的 `HTMX` endpoints
- 用于前端行为和设置状态的 `vanilla JavaScript`

### RAG 管线

- `Ollama` 用于本地 LLM 推理
- `FAISS` 用于持久化向量搜索
- `intfloat/multilingual-e5-large` 用于 embeddings
- 在合适场景下使用 `LangChain` splitters/loaders
- 自定义的混合检索、重排和来源优先级启发式
- 包含文件路径、页码和行号范围的 provenance

### 产品与 UX 层

- 多语言 UI：`English`、`Russian`、`Dutch`、`Chinese`、`Hebrew`
- 将界面语言与回答语言分离
- 内置回答角色：`分析师`、`工程师`、`档案员`
- 共享自定义角色支持独立 prompt、语言、模型、风格和插图
- 内置 Ollama 模型管理器与文档文件夹选择器

### 交付与质量

- `Docker Compose`
- `pytest`
- release smoke checks
- 带 quality gate 断言的扩展 RAG eval runner
- `GitLab CI` 用于开发阶段的构建和发布检查
- 集成 `Kiwi TCMS` 进行结构化测试管理

## 架构概览

```mermaid
flowchart LR
    A["文档\nPDF DOCX TXT Markdown HTML Code"] --> B["加载器与切分器"]
    B --> C["向量嵌入\n本地或 API"]
    C --> D["FAISS 索引"]
    Q["用户问题"] --> E["混合检索与重排"]
    D --> E
    E --> F["Role-aware prompt builder"]
    F --> G["Ollama 或回答 API"]
    G --> H["回答"]
    E --> I["Source provenance\n文件 页面 行号"]
    I --> H
```

高层流程如下：

1. 加载并规范化本地文件。
2. 将内容切分为块并附加元数据。
3. 生成 embeddings 并持久化 FAISS 索引。
4. 通过混合评分检索候选块。
5. 应用基于角色的提示构建和回答语言规则。
6. 返回回答以及可追溯的来源上下文。

## 我实现了什么

这个项目的价值不只是技术栈本身，更在于工程细节。

- 基于 FastAPI、Ollama 和 FAISS 构建了一个多语言本地 RAG 应用。
- 增加了 host path 到 container path 的映射，使 UI 展示真实系统路径，而 Docker 使用内部挂载路径。
- 在上下文面板中实现了包含文件路径、页码和精确行号范围的 source provenance。
- 增加了回答角色系统，支持可编辑的 master prompt 和服务端共享自定义角色。
- 为每个角色增加了回答语言、模型、风格和插图等默认值。
- 直接在 UI 中集成了 Ollama 模型管理器，支持安装、删除和浏览器默认模型选择。
- 通过混合评分和 source-aware 启发式提升了 OCR-heavy PDF 以及 title/cover 查询的检索质量。
- 增加了可重复运行的 eval pipeline 和 release quality gate，而不是只依赖 smoke tests。
- 将开发流程接入 Kiwi TCMS，用于正式化测试管理。

## 工程关注点

这个项目体现了我重视的工程取舍：

- 文件和 FAISS 索引保存在本机。连接模型 API 后，所选服务会收到相应的数据。
- `Grounded answers`：来源可追溯比炫目的生成更重要。
- `Multilingual product thinking`：界面语言和回答语言是两个不同层面。
- `Pragmatic release discipline`：测试、smoke、eval 和 quality gate 都重要。
- `Real-world retrieval quality`：混合语料和不完美 OCR 是一等约束，而不是边角问题。

## 核心特性

- 面向 PDF、DOCX、TXT、Markdown、HTML、JSON、CSV、YAML 以及源代码文件的本地问答。
- 在上下文面板中展示带 provenance、页码和行号范围的混合检索结果。
- 界面语言与回答语言分离。
- 内置回答角色：分析师、工程师、档案员。
- 支持编辑 role prompts、role artwork 以及服务端共享自定义角色。
- 设置窗口内置 Ollama 模型管理器。
- 使用 30 个问题分别评估 Server 和 Web。两项验收均未完成。

## 项目默认运行配置

当前面向发布的默认值：

- 应用版本：`0.11.1`
- 默认回答模型：`gemma4:12b-it-qat`
- Embedding 模型：`intfloat/multilingual-e5-large`
- Windows 主机文档路径：`C:\Temp\PDF`
- 容器内文档路径：`/hostfs/c/Temp/PDF`
- 应用地址：`http://localhost:7860`
- API 文档：`http://localhost:7860/docs`

新安装时默认使用 [Gemma 4 12B QAT](https://ollama.com/library/gemma4:12b-it-qat)（下载大小为 7.2 GB）。配置较低的电脑可选用 [Gemma 4 E4B QAT](https://ollama.com/library/gemma4:e4b-it-qat)（6.1 GB）。启动 Web 前，在 `.env` 中设置 `LLM_MODEL=gemma4:e4b-it-qat` 即可。工作站还可选择 [Qwen 4](https://ollama.com/library/qwen4/tags)（37 GB）或 [Qwen 3.8](https://ollama.com/library/qwen3.8/tags)（18–19 GB）。升级时会保留已指定的模型。

若想在 Web 首次启动时使用 Qwen 4，请在运行 Compose 前将 `LLM_MODEL=qwen4:35b-a3b` 写入 `.env`。如果已固定 Ollama 版本，请改为 `OLLAMA_TAG=0.40.26`。Web 将下载所选的本地模型。也可以稍后在“模型”中下载 Qwen 4 并将其设为默认模型。有关 Server 的说明，请参阅[电脑安装指南](docs/server/linux-nas.ru.md#выбор-модели-ответов)。

全新安装 Web 时，可以在 [Qwen 4 配置示例](.env.qwen4.example) 中指定文档目录，然后另存为 `.env`。升级时请保留原有配置。

嵌入模型目录包含 `intfloat/multilingual-e5-large`（稳定默认）、`BAAI/bge-m3`、`Alibaba-NLP/gte-multilingual-base`、`Qwen/Qwen3-Embedding-0.6B` 和可选的 `google/embeddinggemma-300m`。更换模型或适配器版本会重新构建 FAISS 索引；EmbeddingGemma 还要求先接受 Hugging Face 许可证。

## 快速开始

自行搭建服务器时，请参阅[配备 NVIDIA 显卡的电脑上的 Docker Desktop 安装指南](docs/server/linux-nas.ru.md#пк-с-nvidia-и-docker-desktop)或 [Linux 和 NAS 快速入门指南](docs/server/linux-nas.ru.md#первый-запуск-на-cpu)（均为俄语）。在电脑上可以直接使用已有的 Ollama 模型和 E5 缓存。

如果 [LocalRAG Server](docs/server/linux-nas.ru.md) 已在运行，请在新的 Python 3.10 或更高版本环境中，从项目根目录执行以下命令。请将示例地址和密钥文件路径替换为实际的服务器地址和查询密钥文件路径。请向管理员确认哪些服务会处理文档和问题。本地 Web 应用的启动步骤见下文。

```sh
python -m pip install .
localrag ask "报告的提交期限是什么时候？" --language zh --server https://rag.example.org --key-file ~/secrets/query.key
```

后续如需省略服务器地址和密钥文件路径，可执行一次 `localrag init --server https://rag.example.org --key-file ~/secrets/query.key`。

### Windows 默认流程

1. 安装 Docker Desktop。
2. 克隆仓库：

   ```sh
   git clone https://github.com/Sergey360/LocalRAG.git
   cd LocalRAG
   ```

3. 检查 `.env.example`；只有在需要覆盖默认值时才创建 `.env`。
4. 将文档放入 `C:\Temp\PDF`。
5. 启动 LocalRAG Web。默认使用 CPU 进行检索和生成回答。内存需求和运行速度取决于所选模型。

   ```sh
   docker compose up -d --build
   ```

   如果 Docker 可以访问 NVIDIA 显卡，请用以下命令替代上一条命令，为检索和回答生成启用 GPU 加速。升级时也请使用此命令以保留 GPU 加速。

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
   ```

   如需切回 CPU，请在同一项目目录下执行第一条命令。保留 Docker 数据卷即可继续使用已下载的模型。

6. 也可以使用以下脚本在 CPU 模式下启动。

   ```powershell
   .\start_localrag.bat
   ```

   ```bash
   bash start_localrag.sh
   ```

   开发模式需要显式指定：

   ```powershell
   .\start_localrag.bat dev
   ```

   ```bash
   bash start_localrag.sh dev
   ```

7. 打开 `http://localhost:7860`。

Web 无需密码。Compose 将 Web 和 Ollama 的端口绑定到本机的 `127.0.0.1`。如需从其他计算机访问文档，请使用[带访问密钥的 Server](docs/server/linux-nas.ru.md#удалённый-доступ-обновление-и-резервная-копия)。

### Linux 或自定义路径

如果你不使用 Windows 默认路径，请调整以下变量：

- `HOST_FS_ROOT`
- `HOST_FS_MOUNT`
- `DOCS_PATH`
- `HOST_DOCS_PATH`

应用在 UI 中显示主机路径，而容器内部使用映射后的内部路径。

## 配置参考

| 变量 | 作用 | 默认值 |
| --- | --- | --- |
| `APP_VERSION` | 在 UI 和 API 中显示的版本号 | `0.11.1` |
| `LLM_MODEL` | 默认回答模型 | `gemma4:12b-it-qat` |
| `EMBED_MODEL` | Embedding 模型 | `intfloat/multilingual-e5-large` |
| `HOST_FS_ROOT` | 挂载到容器中的主机根目录 | `C:/` |
| `HOST_FS_MOUNT` | 容器内挂载点 | `/hostfs/c` |
| `DOCS_PATH` | 容器内文档路径 | `/hostfs/c/Temp/PDF` |
| `HOST_DOCS_PATH` | UI 中显示的主机文档路径 | `C:\Temp\PDF` |
| `OLLAMA_BASE_URL` | 应用使用的 Ollama 地址 | `http://ollama:11434` |

## 搜索扫描版 PDF

使用 Docker 时，请在 Web 的 `.env` 或 Server 的 `.env.server` 中设置 `LOCALRAG_PDF_OCR=1`，然后在原来的 Compose 启动命令中加上 `--build` 并重新运行。LocalRAG 在本机识别俄文和英文，搜索结果会标明原始 PDF 的页码。更改此设置会重建索引。如果启用了向量嵌入 API，建索引时识别出的文字也会发送给该服务。

## 通过 API 连接模型

Web 和 Server 都可以为回答和检索分别配置兼容 OpenAI 的 API。默认情况下，两种模型都在本地运行。

- 回答模型使用 `LLM_MODEL` 和 `LOCALRAG_ANSWER_API_BASE_URL`。如需密钥，请设置 `LOCALRAG_ANSWER_API_KEY`。服务会收到问题、指令、检索到的段落和来源名称。
- 检索模型使用 `EMBED_MODEL` 和 `LOCALRAG_EMBEDDING_API_BASE_URL`。如需密钥，请设置 `LOCALRAG_EMBEDDING_API_KEY`。建立索引时，服务会收到文档文本和文件名，这一过程可能在启动时就开始。检索时还会发送查询内容。更换检索模型或服务地址后，需要重新建立索引。

请在启动前确认文档目录。Web 使用 `.env`，Server 使用 `.env.server`。为每项服务填写准确的模型名称和基础地址，例如 `https://models.example.org/v1`。请妥善保管密钥。[API 要求](docs/server/api-v1-contract.md#optional-model-apis)。

首次连接 API 或更改地址时，Web 使用 `HOST_DOCS_PATH` 指定的目录。重启前请确认此目录。

## 质量、测试与发布门禁

在项目根目录运行本地测试。

```sh
pytest -q
```

离线检查基准文件。此命令不会加载模型或发送问题。

```sh
python scripts/benchmark_contract.py --seed eval/benchmarks/rag_eval_extended.v3.json --manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --preflight
```

在 3.0.0 版题集中，第 30 题询问 1987 年出版的《识字课本》是第几版。使用随附文件时，命令预计返回 1。题集尚待独立审核，公开发行包也不包含私有来源资料包。返回 2 表示输入有误。

请对同一候选版本分别执行 [Server v2](docs/server/server-v1-evaluation.md) 和 [Web v2](docs/server/web-v2-evaluation.md) 评估。每个接口都需要收集全部 30 个答案，并由独立审核人员逐项核实其中的陈述。Web 还需要将每个答案与原始检索结果关联。可选的 CI 任务检查已有的 Web 报告。

[Web 冒烟测试](RELEASE.md#release-smoke-checklist) 会向运行中的实例发送一个问题。请仅在获准的测试环境中使用预期的模型和文档目录运行此测试。

## API 端点

以下端点属于本地 Web 应用。服务器客户端使用 [API v1](docs/server/api-v1-contract.md)。

- `GET /` — Web 界面
- `POST /api/ask` — 提问
- `GET /api/status` — 索引状态
- `GET /api/health` — 存活与就绪 JSON
- `GET /api/meta` — 版本和运行时元数据
- `GET /api/models` — 已安装模型列表
- `POST /api/reindex` — 触发重新索引
- `GET /docs` — Swagger UI

## 值得关注的项目文件

- `main.py` — FastAPI 应用和 Web 端点
- `app/app.py` — 检索、索引、模型调用和运行时逻辑
- `web/` — 模板、样式和前端逻辑
- `tests/` — API、retrieval、role 和 eval 相关测试
- `scripts/model_eval.py` — 扩展评测执行脚本
- `scripts/assert_eval_gate.py` — release 质量阈值检查脚本
- `RELEASE.md` — 发布清单与打包说明

## 许可证

MIT

## Maintainer

Sergey360

- GitHub: <https://github.com/Sergey360/LocalRAG>
