# kb-server Deployment Guide

This guide covers kb-server end-to-end, from zero to verified. README.en.md is the overview; this file is the complete operations manual.

> English version. 中文版见 [DEPLOY.md](DEPLOY.md).

## 1. Prerequisites

| Item | Requirement |
|------|-------------|
| Docker | ≥ 24.0 (needs `docker compose` v2 + `depends_on.condition: service_healthy`) |
| Docker Compose | v2 plugin (`docker compose` subcommand) |
| Memory | ≥ 6 GB (kb-server + ES + PG + Redis + MinIO together recommend ~4 GB) |
| Disk | ≥ 20 GB (ES index + PG data + MinIO archive + logs) |
| Network | Build-time: must be able to pull `python:3.11-slim`, `postgres:16`, `redis:7`, `minio/minio`, `docker.elastic.co/.../elasticsearch`. Runtime: must reach your configured `$.reranker` / `$.llm-model` / `$.embedding` external inference services |

> Offline: except `python:3.11-slim` (kb-server base image from docker.io), the other images come from docker.elastic.co / official Docker Hub. Pre-`docker pull` the images and adjust `FROM` in the `Dockerfile`, or build online then `docker save`/load. The ES IK plugin download failing does NOT block the build (see §8).

## 2. Ports & Components

| Port | Service | Source | Exposed |
|------|---------|--------|---------|
| 10090 | kb-server (gunicorn + gevent) | this repo `./Dockerfile` | yes |
| 9200 | Elasticsearch | this repo `docker/elasticsearch/Dockerfile` (IK plugin) | yes |
| 5432 | PostgreSQL | `postgres:16` | yes |
| 6379 | Redis | `redis:7` | yes |
| 9000 / 9001 | MinIO API / Console | `minio/minio` | no (in-stack only; edit compose to expose) |

Image manifest (custom images all have a Dockerfile; official images are pulled):

| Service | Image | Built from |
|---------|-------|------------|
| kb-server | `kb-server-kb-server:latest` | `./Dockerfile` |
| kb-es | `kb-server-kb-es:latest` | `docker/elasticsearch/Dockerfile` |
| kb-postgres | `postgres:16` | official pull |
| kb-redis | `redis:7` | official pull |
| kb-minio | `minio/minio:RELEASE.2024-09-13T20-26-02Z` | official pull |

## 3. External Inference Services (must be ready first)

kb-server does **not** package embedding / reranker / LLM. Configure reachable endpoints in `conf/config-dev.json`:

- `$.reranker`: cross-encoder rerank HTTP service. **Empty → fallback to pure BM25, endpoints still work** (can be left unconfigured for a first deployment).
- `$.llm-model` + `$.llm-model-text-default`: ingestion summary + Q&A generation + RAG-loop LLM. `llm-model-text-default` names a section under `$.llm-model` (e.g. `glm52`); the section holds `model_name` / `base_url` / `api_key` / `temperature`.
- `$.embedding`: vector-model HTTP inference service (required only if vector recall is enabled; not needed if you only use ES keyword + PG structured retrieval).

> Q&A depends on `$.llm-model`. Without an LLM, retrieval still works, but `/api/v1/knowledge/answer` has no final generation (falls back with an "LLM unavailable" notice).

## 4. Configuration file `conf/config-dev.json`

The repo **does not commit** the real config (it contains keys); only a sanitized template is provided:

```bash
cp conf/config-dev.example.json conf/config-dev.json
# edit conf/config-dev.json, fill in your reranker / llm-model / embedding endpoints and keys
```

Key fields:

| Path | Description |
|------|-------------|
| `$.redis.host/port/db` | ticket/trace/stream storage. Default under compose: `kb-redis:6379/0` |
| `$.es.hosts` | keyword retrieval. Default: `["http://kb-es:9200"]` |
| `$.postgres.*` | structured knowledge (TESTCASE/API/MAPPING/QA). Default: `kb-postgres:5432`, user/pass/db all `kb` |
| `$.raw_store.*` | raw-file archive (MinIO). Default: `http://kb-minio:9000`, `minioadmin`; `seed` may be empty to start, but inject a random seed before archive read/write |
| `$.reranker` | external rerank service (see §3) |
| `$.llm-model` / `$.llm-model-text-default` | LLM (see §3) |
| `$.embedding` | vector model (see §3) |
| `$.obf` | content obfuscation. Empty `vocab_path` → dormant plaintext (service starts normally). Enabling: see §8 |
| `$.agentic_rag.*` | retrieval loop: planner / rewriter / orchestrator / loop / kg / structured |
| `$.answer.*` | final LLM generation: `enabled` / `max_context_chunks` / `generation_temperature` / `stream_ttl` |
| `$.swagger-enabled` | `true` exposes `/swagger` |

> Editing config does not require rebuilding the image — `docker-compose.yml` bind-mounts `./conf` into `/app/conf`; `docker compose restart kb-server` applies changes.

## 5. Build & Start

```bash
cp .env.example .env
cp conf/config-dev.example.json conf/config-dev.json
# edit conf/config-dev.json to fill in external-service endpoints and keys

# Build (first time ~5–10 min, mostly pip install of parser deps)
docker compose build

# Start the whole stack
docker compose up -d
```

Startup order is chained via `depends_on.condition: service_healthy`:

```
kb-es ────────┐
kb-postgres ──┤
kb-redis ─────┼→ kb-server
kb-minio ─────┘
```

### 5.1 Wait for readiness

```bash
docker compose ps                        # kb-server row should be Up (healthy)
docker compose logs -f kb-es             # "started" appears when ready
docker compose logs -f kb-server         # gunicorn "Listening at 0.0.0.0:10090" means up
```

### 5.2 First smoke test

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:10090/swagger   # 200
curl -s http://localhost:10090/api/v1/knowledge/domains                  # {"request_id":...,"status":200,"data":[...]}
```

## 6. End-to-End Verification (create domain → ingest → retrieve → Q&A → delete)

### 6.1 Create a domain

```bash
curl -s -X POST http://localhost:10090/api/v1/knowledge/domains/create \
  -H 'Content-Type: application/json' -d '{"domain":"sse"}'
curl -s http://localhost:10090/api/v1/knowledge/domains            # should contain "sse"
```

### 6.2 Ingest a small txt

Each file object in `/knowledge/add` needs `domain`, `tags`, `is_base64`; `content` is base64-encoded file content:

```bash
B64=$(printf 'North Exchange normal trading buy-order flow: client submits order, report confirms, match trades.' | base64 -w0)
curl -s -X POST http://localhost:10090/api/v1/knowledge/add \
  -H 'Content-Type: application/json' \
  -d "{\"files\":[{\"domain\":\"sse\",\"tags\":\"demo\",\"file_name\":\"hello.txt\",\"content\":\"$B64\",\"is_base64\":\"true\"}]}"
# grab the ticket from the response
```

Poll the ticket (POST + JSON body, not GET query):

```bash
curl -s -X POST http://localhost:10090/api/v1/knowledge/add/task/status \
  -H 'Content-Type: application/json' -d '{"ticket":"<ticket>"}'
# status=done means ingestion finished
```

### 6.3 Raw retrieval

```bash
curl -s -X POST http://localhost:10090/plugin/rag/recall-raw \
  -H 'Content-Type: application/json' \
  -d '{"query":"normal trading buy","domain":"sse","mode":"direct","level":"chunk","top_k":5}'
```

### 6.4 Intelligent Q&A (streaming)

```bash
# 1) Submit the question, get a session_id
SID=$(curl -s -X POST http://localhost:10090/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"query":"normal trading buy flow","domains":["sse"]}' \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['session_id'])")
echo "session=$SID"

# 2) Drain the stream (SSE: text tokens / event:citations evidence / event:trace loop / final)
curl -N "http://localhost:10090/api/v1/knowledge/answer/stream?session_id=$SID&offset=0"

# 3) After completion, fetch the merged trace (retrieval loop + generation timing)
curl -s "http://localhost:10090/api/v1/knowledge/answer/trace?session_id=$SID" | python3 -m json.tool
```

The answer form adapts to intent: summary/principle/comparison → natural language with `[n]` citations; listing/view-testcase → markdown table; counting → natural-language restatement. Evidence (`citations` event) delivers all retrieval results for verification.

### 6.5 Delete

```bash
curl -s -X POST http://localhost:10090/api/v1/knowledge/del \
  -H 'Content-Type: application/json' -d '{"domain":"sse","filenames":["hello.txt"]}'
```

## 7. Troubleshooting

| Symptom | Triage |
|---------|--------|
| `docker compose build` stuck on IK plugin download | Network issue; build skips IK (ES still works; IK only needed when obf is enabled). Rebuild online later |
| `/knowledge/domains` times out with no response | kb-es / kb-postgres not ready; check `docker compose ps` health, inspect `docker compose logs kb-es` |
| `/knowledge/answer` returns "answer generation disabled (LLM unavailable)" | `$.llm-model` not configured or unreachable; fill `base_url` / `api_key` then `docker compose restart kb-server` |
| Poor retrieval quality | configure `$.reranker`; or check the ES index was built and ingestion finished (ticket status=done) |
| Port conflict | change `ports` in `docker-compose.yml`, and update the frontend `VITE_API_BASE` accordingly |

## 8. Enabling Content Obfuscation (obf)

By default `$.obf.vocab_path` is empty → **dormant plaintext** (service starts normally).

Enabling steps:

1. Ensure ES has the IK plugin (`docker/elasticsearch/Dockerfile` installs `analysis-ik-8.18.0` at build time; offline skips it — rebuild online).
2. Run the live calibration (ES must be reachable):
   ```bash
   docker compose exec kb-server python -m rag.obf.selfcheck
   # read the [INFO] lines in the output: ik_version and ik_probe_tokens
   ```
3. Fill the calibrated values into `$.obf` in `conf/config-dev.json`:
   ```json
   "obf": {
     "vocab_path": "/app/pkg/obf/vocab.bin",
     "ik_version": "<calibrated>",
     "ik_probe_tokens": ["<calibrated>..."],
     "analyzer": "ik_smart"
   }
   ```
4. Restart kb-server: `docker compose restart kb-server`. On startup, the IK assertion passes and the codebook loads; `pkg/obf/vocab.bin` is written on first use.

## 9. Operations

```bash
docker compose logs -f kb-server         # follow logs
docker compose restart kb-server         # apply conf changes
docker compose down                      # stop the stack (volumes kept)
docker compose down -v                   # stop and wipe volumes (ES/PG/MinIO data gone — use with care)
docker compose exec kb-server python -c "..."   # debug inside the container
```

PG / ES / MinIO / Redis data all live in named volumes (`kb_postgres_data` / `kb_es_data` / `kb_minio_data` / `kb_redis_data`); `docker compose down` keeps them; only `-v` wipes them.