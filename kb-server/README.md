# kb-server —— 独立知识库服务

> 中文版。English: [README.en.md](README.en.md)。

自包含、可独立部署的知识库后端：**入库流水线（解析→切分→向量化→落库→问答生成）+ Agentic RAG 检索闭环 + 智能问答流式生成**，自带 Docker Compose 全栈（kb-server + Elasticsearch + PostgreSQL + Redis + MinIO），一键 `docker compose up` 即起。

> 部署操作完整步骤见 **[DEPLOY.md](DEPLOY.md)**。本文件是速览 + 架构说明。

## 能力概览

| 能力 | 入口 | 说明 |
|------|------|------|
| 智能问答（流式） | `POST /api/v1/knowledge/answer` | 客户问题 → Agentic RAG 检索闭环 → 一次最终 LLM 推理 → SSE 流式带 `[n]` 引用回答 |
| 智能问答链路回放 | `GET /api/v1/knowledge/answer/trace` | 检索闭环 trace（规划/改写/分级/筛选/重排逐轮） |
| 原始检索 | `POST /plugin/rag/recall` / `recall-raw` | AgenticRecaller / SearchPipeline |
| 入库 | `POST /api/v1/knowledge/add` | 解析→切分→摘要→向量化→落库→问答生成，线程驱动，票椐状态走 Redis |
| 入库状态 | `POST /api/v1/knowledge/add/task/status` | 票椐轮询 |
| 域管理 | `/api/v1/knowledge/domains[/create\|/delete\|/files]` | 域（知识库命名空间）CRUD |
| 删除 | `POST /api/v1/knowledge/del` | 按 filename / tag 删除 |

知识类型：**TESTCASE（测试用例）/ API（接口）/ MAPPING（表字段映射）/ QA / RULE（条款）**，前四类走 PostgreSQL 结构化精确匹配，RULE 与自由文本走 Elasticsearch。

## 架构

```
                      ┌──────────── kb-server (gunicorn + gevent, :10090) ────────────┐
                      │  Flask + flask-restx                                           │
                      │  api/  async_tasks/  services/  rag/  commons/                  │
                      └──────┬───────────────┬───────────────┬───────────────┬─────────┘
                             │               │               │               │
        结构化(TESTCASE/API/MAPPING/QA)   RULE+自由文本     票椐/trace/流      原始文件归档
                             ▼               ▼               ▼               ▼
                       kb-postgres       kb-es(8.18+IK)   kb-redis         kb-minio
                       (pg16)            (9200)          (6379)          (9000/9001)

  外接推理服务（不打包，需在 conf/config-dev.json 配置可达地址）：
    $.reranker       —— cross-encoder 重排（可选，留空→降级纯 BM25）
    $.llm-model      —— 入库摘要 / 问答生成 / RAG 闭环 LLM
    $.embedding      —— 向量化（启用向量召回时需要）
```

**Phase 5 起 Milvus/etcd 已移除**，向量检索（如启用）走外接 embedding 服务，结构化与全文检索走 PG + ES。

## 目录结构

```
kb-server/
├── Dockerfile                 # kb-server 镜像（python:3.11-slim + gunicorn + gevent，:10090）
├── docker-compose.yml         # kb-server + kb-es + kb-postgres + kb-redis + kb-minio
├── docker/elasticsearch/Dockerfile   # kb-es 镜像（ES 8.18 + IK 分词插件，离线可跳过）
├── requirements.txt           # KB-only 依赖
├── .env / .env.example         # FLASK_ENV / LOG_NAME
├── .gitignore                  # 忽略真实 config-dev.json / .env / vocab.bin
├── conf/
│   ├── config-dev.example.json # 脱敏配置模板（提交进仓库）
│   └── config-dev.json         # 真实配置（含外接服务 key，git 忽略，本地从 example 拷贝填写）
├── pkg/obf/                   # vocab.bin 挂载点（obf 启用时由模块首写创建）
├── scripts/                   # 一次性回填/校验脚本（KG / API narrative / RULE tree 等）
├── docs/                      # 设计文档
└── src/
    ├── wsgi.py                # gunicorn 入口（gevent monkey-patch）
    ├── app.py                 # slim 启动：config + Redis + 动态注册 api/async_tasks
    ├── api/                   # knowledge_* / rag_resource
    ├── async_tasks/           # 入库流水线线程任务
    ├── services/              # file_storage_adapters / TFileTypeEnum
    ├── rag/                   # Agentic RAG 闭环 / 检索 / 生成 / obf / KG
    └── commons/               # confs / logs / redis_builder / flask_objs ...
```

## 快速启动

```bash
cp .env.example .env
cp conf/config-dev.example.json conf/config-dev.json   # 然后填入你的 reranker / llm-model / embedding 地址与 key
docker compose build
docker compose up -d
# 等 kb-es / kb-postgres / kb-redis 健康（约 30~60s），kb-server 起来后：

# 建一个域
curl -s -X POST http://localhost:10090/api/v1/knowledge/domains/create \
  -H 'Content-Type: application/json' -d '{"domain":"sse"}'

# 列域
curl -s http://localhost:10090/api/v1/knowledge/domains

# 智能问答（流式，先拿 session_id）
curl -s -X POST http://localhost:10090/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"query":"深交所普通交易买入的测试用例是怎么做的","domains":["szse"],"knowledge_types":["TESTCASE"]}'
```

Swagger：`http://localhost:10090/swagger`（`swagger-enabled: true` 时）。

> 完整的建域 → 入库 → 检索 → 问答 → 删除端到端验证见 [DEPLOY.md](DEPLOY.md)。

## 配置要点

`conf/config-dev.json`（从 `config-dev.example.json` 拷贝后填写）：

| 路径 | 说明 |
|------|------|
| `$.redis` / `$.es` / `$.postgres` / `$.raw_store` | compose 内部组件，默认指向 `kb-redis` / `kb-es:9200` / `kb-postgres` / `kb-minio:9000`，一般无需改 |
| `$.reranker` | 外接 rerank 推理服务（url / api_key / model）；**留空 → 降级纯 BM25，接口仍通** |
| `$.llm-model` + `$.llm-model-text-default` | 入库摘要 + 问答生成 + RAG 闭环 LLM；`llm-model-text-default` 指向 `$.llm-model` 里的一个段名 |
| `$.embedding` | 向量模型 HTTP 推理服务（启用向量召回时需要） |
| `$.obf` | 内容混淆。`vocab_path` 空休眠明文；启用见 DEPLOY.md §obf |
| `$.agentic_rag.*` | 检索闭环：planner / rewriter / orchestrator / loop / kg / structured |
| `$.answer.*` | 最终 LLM 生成：`enabled` / `max_context_chunks` / `generation_temperature` / `stream_ttl` |

配置改了**不用重新 build**：`docker-compose.yml` 把 `./conf` 挂载进 `/app/conf`，`docker compose restart kb-server` 即生效。

## 安全提示

- **`conf/config-dev.json` 含真实外接服务 API key，已加入 `.gitignore`，切勿提交。** 仓库只保留脱敏的 `config-dev.example.json`。
- 当前 `auth: none`（与原项目一致），多租户 / 鉴权为范围外；如需对外暴露请自行加网关鉴权。
- `raw_store.seed` 是原始文件归档的 HMAC-SHA256 解密凭据，生产请用随机值并外部注入，丢失则历史归档不可解。

## 范围外

- per-tenant obf `.so` 编译交付（`build_obf.sh`）。
- 多租户 / 鉴权。
- 外接推理服务（embedding / reranker / LLM / PDF 解析）的部署——这些由使用者自备并在 config 里配置。