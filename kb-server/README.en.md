# kb-server — Standalone Knowledge Base Service

A self-contained, independently deployable knowledge-base backend: **ingestion pipeline (parse → split → embed → store → Q&A generation) + Agentic RAG retrieval loop + streaming intelligent Q&A**, bundled with a full Docker Compose stack (kb-server + Elasticsearch + PostgreSQL + Redis + MinIO). One `docker compose up` brings it up.

> English version. 中文版见 [README.md](README.md). Full step-by-step deployment in **[DEPLOY.en.md](DEPLOY.en.md)**. This file is an overview + architecture reference.

## Capabilities

| Capability | Endpoint | Description |
|------------|----------|-------------|
| Intelligent Q&A (streaming) | `POST /api/v1/knowledge/answer` | User question → Agentic RAG retrieval loop → one final LLM reasoning pass → SSE streaming answer with inline `[n]` citations |
| Q&A trace replay | `GET /api/v1/knowledge/answer/trace` | Retrieval-loop trace (planning / rewriting / grading / filtering / reranking per round) |
| Raw retrieval | `POST /plugin/rag/recall` / `recall-raw` | AgenticRecaller / SearchPipeline |
| Ingestion | `POST /api/v1/knowledge/add` | parse → split → summarize → embed → store → Q&A generation, thread-driven, ticket state in Redis |
| Ingestion status | `POST /api/v1/knowledge/add/task/status` | ticket polling |
| Domain management | `/api/v1/knowledge/domains[/create\|/delete\|/files]` | domain (knowledge namespace) CRUD |
| Delete | `POST /api/v1/knowledge/del` | delete by filename / tag |

Knowledge types: **TESTCASE / API / MAPPING / QA / RULE**. The first four use PostgreSQL structured exact-match; RULE and free text use Elasticsearch.

## Architecture

```
                      ┌──────────── kb-server (gunicorn + gevent, :10090) ────────────┐
                      │  Flask + flask-restx                                           │
                      │  api/  async_tasks/  services/  rag/  commons/                  │
                      └──────┬───────────────┬───────────────┬───────────────┬─────────┘
                             │               │               │               │
        structured (TESTCASE/API/MAPPING/QA)  RULE+free text  ticket/trace/stream  raw-file archive
                             ▼               ▼               ▼               ▼
                       kb-postgres       kb-es(8.18+IK)   kb-redis         kb-minio
                       (pg16)            (9200)          (6379)          (9000/9001)

  External inference services (not packaged; configure reachable endpoints in conf/config-dev.json):
    $.reranker       — cross-encoder rerank (optional; empty → fallback to pure BM25)
    $.llm-model      — LLM for ingestion summaries / Q&A generation / RAG loop
    $.embedding      — vectorization (required only if vector recall is enabled)
```

**As of Phase 5, Milvus/etcd has been removed.** Vector recall (if enabled) goes through an external embedding service; structured and full-text retrieval use PostgreSQL + Elasticsearch.

## Directory Layout

```
kb-server/
├── Dockerfile                 # kb-server image (python:3.11-slim + gunicorn + gevent, :10090)
├── docker-compose.yml         # kb-server + kb-es + kb-postgres + kb-redis + kb-minio
├── docker/elasticsearch/Dockerfile   # kb-es image (ES 8.18 + IK plugin; offline-safe)
├── requirements.txt           # KB-only dependencies
├── .env / .env.example         # FLASK_ENV / LOG_NAME
├── .gitignore                  # ignores real config-dev.json / .env / vocab.bin
├── conf/
│   ├── config-dev.example.json # sanitized config template (committed)
│   └── config-dev.json         # real config (contains external keys; git-ignored; copy from example and fill in)
├── pkg/obf/                   # vocab.bin mount point (created by the obf module on first enable)
├── scripts/                   # one-off backfill/verification scripts (KG / API narrative / RULE tree, etc.)
├── docs/                      # design docs
└── src/
    ├── wsgi.py                # gunicorn entry (gevent monkey-patch)
    ├── app.py                 # slim startup: config + Redis + dynamic registration of api/async_tasks
    ├── api/                   # knowledge_* / rag_resource
    ├── async_tasks/           # ingestion pipeline thread tasks
    ├── services/              # file_storage_adapters / TFileTypeEnum
    ├── rag/                   # Agentic RAG loop / retrieval / generation / obf / KG
    └── commons/               # confs / logs / redis_builder / flask_objs ...
```

## Quick Start

```bash
cp .env.example .env
cp conf/config-dev.example.json conf/config-dev.json   # then fill in your reranker / llm-model / embedding endpoints and keys
docker compose build
docker compose up -d
# Wait for kb-es / kb-postgres / kb-redis to be healthy (~30–60s); once kb-server is up:

# Create a domain
curl -s -X POST http://localhost:10090/api/v1/knowledge/domains/create \
  -H 'Content-Type: application/json' -d '{"domain":"sse"}'

# List domains
curl -s http://localhost:10090/api/v1/knowledge/domains

# Intelligent Q&A (streaming — first obtain a session_id)
curl -s -X POST http://localhost:10090/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"query":"深交所普通交易买入的测试用例是怎么做的","domains":["szse"],"knowledge_types":["TESTCASE"]}'
```

Swagger UI: `http://localhost:10090/swagger` (when `swagger-enabled: true`).

> Full end-to-end verification (create domain → ingest → retrieve → Q&A → delete) in [DEPLOY.en.md](DEPLOY.en.md).

## Configuration

`conf/config-dev.json` (copied from `config-dev.example.json` and filled in):

| Path | Description |
|------|-------------|
| `$.redis` / `$.es` / `$.postgres` / `$.raw_store` | in-stack components, default to `kb-redis` / `kb-es:9200` / `kb-postgres` / `kb-minio:9000`; usually no change needed |
| `$.reranker` | external rerank service (url / api_key / model); **empty → fallback to pure BM25, endpoints still work** |
| `$.llm-model` + `$.llm-model-text-default` | ingestion summary + Q&A generation + RAG-loop LLM; `llm-model-text-default` names a section under `$.llm-model` |
| `$.embedding` | vector-model HTTP inference service (required only if vector recall is enabled) |
| `$.obf` | content obfuscation. Empty `vocab_path` → dormant plaintext; enabling see DEPLOY.en.md §obf |
| `$.agentic_rag.*` | retrieval loop: planner / rewriter / orchestrator / loop / kg / structured |
| `$.answer.*` | final LLM generation: `enabled` / `max_context_chunks` / `generation_temperature` / `stream_ttl` |

Editing config **does not require rebuilding** — `docker-compose.yml` bind-mounts `./conf` into `/app/conf`; `docker compose restart kb-server` applies changes.

## Security Notes

- **`conf/config-dev.json` contains real external-service API keys and is in `.gitignore` — never commit it.** Only the sanitized `config-dev.example.json` is tracked.
- `auth: none` (consistent with the original project). Multi-tenancy / auth is out of scope; put a gateway with auth in front if you expose it publicly.
- `raw_store.seed` is the HMAC-SHA256 decryption credential for raw-file archives. Use a random value in production and inject it externally; losing it makes historical archives undecryptable.

## Out of Scope

- Per-tenant obf `.so` compilation delivery (`build_obf.sh`).
- Multi-tenancy / auth.
- Deployment of external inference services (embedding / reranker / LLM / PDF parsers) — these are user-provided and configured in config.