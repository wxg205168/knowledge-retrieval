# kb-server 部署手册

> 中文版。English: [DEPLOY.en.md](DEPLOY.en.md)。

本手册覆盖 kb-server 从零部署到端到端验证的全流程。README.md 是速览，本文件是完整操作手册。

## 1. 前置条件

| 项 | 要求 |
|----|------|
| Docker | ≥ 24.0（需支持 `docker compose` v2 + `depends_on.condition: service_healthy`） |
| Docker Compose | v2 插件（`docker compose` 子命令） |
| 内存 | ≥ 6 GB（kb-server + ES + PG + Redis + MinIO 合计建议留 4 GB） |
| 磁盘 | ≥ 20 GB（ES 索引 + PG 数据 + MinIO 归档 + 日志） |
| 网络 | 构建期需能拉取 `python:3.11-slim`、`postgres:16`、`redis:7`、`minio/minio`、`docker.elastic.co/.../elasticsearch`；运行期需能访问你配置的 `$.reranker` / `$.llm-model` / `$.embedding` 外接推理服务 |

> 离线环境：除 `python:3.11-slim`（kb-server 基镜走 docker.io）外，其余镜像分别来自 docker.elastic.co / docker hub 官方。离线时预先 `docker pull` 所需镜像并改 `Dockerfile` 的 `FROM`，或在可联网机器 `docker build` 后 `docker save` 导入。ES 的 IK 分词插件下载失败不阻断构建（见 §8）。

## 2. 端口与组件

| 端口 | 服务 | 来源 | 暴露 |
|------|------|------|------|
| 10090 | kb-server（gunicorn + gevent） | 本仓库 `./Dockerfile` | 是 |
| 9200 | Elasticsearch | 本仓库 `docker/elasticsearch/Dockerfile`（装 IK 插件） | 是 |
| 5432 | PostgreSQL | `postgres:16` | 是 |
| 6379 | Redis | `redis:7` | 是 |
| 9000 / 9001 | MinIO API / Console | `minio/minio` | 否（仅容器间，需要可改 compose 暴露） |

镜像清单（自定义镜像均有对应 Dockerfile，官方镜像直接 pull）：

| 服务 | 镜像 | 构建来源 |
|------|------|----------|
| kb-server | `kb-server-kb-server:latest` | `./Dockerfile` |
| kb-es | `kb-server-kb-es:latest` | `docker/elasticsearch/Dockerfile` |
| kb-postgres | `postgres:16` | 官方 pull |
| kb-redis | `redis:7` | 官方 pull |
| kb-minio | `minio/minio:RELEASE.2024-09-13T20-26-02Z` | 官方 pull |

## 3. 外接推理服务（必须先就绪）

kb-server **不打包** embedding / reranker / LLM，需在 `conf/config-dev.json` 配置可达地址：

- `$.reranker`：cross-encoder 重排 HTTP 服务。**留空 → 降级纯 BM25，接口仍通**（首部署可不配）。
- `$.llm-model` + `$.llm-model-text-default`：入库摘要 + 问答生成 + RAG 闭环 LLM。`llm-model-text-default` 指向 `$.llm-model` 里的一个段名（如 `glm52`），段内填 `model_name` / `base_url` / `api_key` / `temperature`。
- `$.embedding`：向量模型 HTTP 推理服务（启用向量召回时需要；只用 ES 关键词 + PG 结构化检索可不配）。

> 问答能力依赖 `$.llm-model`。不配 LLM，检索仍可用，但 `/api/v1/knowledge/answer` 无最终生成（回退提示 LLM 不可用）。

## 4. 配置文件 `conf/config-dev.json`

仓库**不提交**真实配置（含 key），只提供脱敏模板：

```bash
cp conf/config-dev.example.json conf/config-dev.json
# 编辑 conf/config-dev.json，填入你的 reranker / llm-model / embedding 地址与 key
```

关键字段：

| 路径 | 说明 |
|------|------|
| `$.redis.host/port/db` | 票据/trace/流存储。compose 下默认 `kb-redis:6379/0` |
| `$.es.hosts` | 关键词检索。compose 下 `["http://kb-es:9200"]` |
| `$.postgres.*` | 结构化知识（TESTCASE/API/MAPPING/QA）。compose 下 `kb-postgres:5432`，user/pass/db 均默认 `kb` |
| `$.raw_store.*` | 原始文件归档（MinIO）。compose 下 `http://kb-minio:9000`，默认 `minioadmin`；`seed` 留空可起，归档读写前需注入随机 seed |
| `$.reranker` | 外接 rerank 服务（见 §3） |
| `$.llm-model` / `$.llm-model-text-default` | LLM（见 §3） |
| `$.embedding` | 向量模型（见 §3） |
| `$.obf` | 内容混淆。`vocab_path` 空 → 休眠明文（服务可正常起）。启用见 §8 |
| `$.agentic_rag.*` | 检索闭环：planner / rewriter / orchestrator / loop / kg / structured |
| `$.answer.*` | 最终 LLM 生成：`enabled` / `max_context_chunks` / `generation_temperature` / `stream_ttl` |
| `$.swagger-enabled` | `true` 时 `/swagger` 可访问 |

> 配置改了不用重新 build 镜像——`docker-compose.yml` 把 `./conf` 挂载进 `/app/conf`，`docker compose restart kb-server` 即生效。

## 5. 构建与启动

```bash
cp .env.example .env
cp conf/config-dev.example.json conf/config-dev.json
# 编辑 conf/config-dev.json 填入外接服务地址与 key

# 构建（首次约 5~10 分钟，主要在 pip install 解析器依赖）
docker compose build

# 启动全栈
docker compose up -d
```

启动顺序由 `depends_on.condition: service_healthy` 串联：

```
kb-es ────────┐
kb-postgres ──┤
kb-redis ─────┼→ kb-server
kb-minio ─────┘
```

### 5.1 等待就绪

```bash
docker compose ps                        # kb-server 行应为 Up (healthy)
docker compose logs -f kb-es             # 出现 "started" 即就绪
docker compose logs -f kb-server         # 出现 gunicorn "Listening at 0.0.0.0:10090" 即起
```

### 5.2 首次冒烟

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:10090/swagger   # 200
curl -s http://localhost:10090/api/v1/knowledge/domains                  # {"request_id":...,"status":200,"data":[...]}
```

## 6. 端到端验证（建域 → 入库 → 检索 → 问答 → 删除）

### 6.1 建域

```bash
curl -s -X POST http://localhost:10090/api/v1/knowledge/domains/create \
  -H 'Content-Type: application/json' -d '{"domain":"sse"}'
curl -s http://localhost:10090/api/v1/knowledge/domains            # 应含 "sse"
```

### 6.2 入库一个小 txt

`/knowledge/add` 每个文件对象需带 `domain`、`tags`、`is_base64`，`content` 为 base64 编码的文件内容：

```bash
B64=$(printf '北交所普通交易买入委托流程：客户端提交委托，回报确认，撮合成交。' | base64 -w0)
curl -s -X POST http://localhost:10090/api/v1/knowledge/add \
  -H 'Content-Type: application/json' \
  -d "{\"files\":[{\"domain\":\"sse\",\"tags\":\"demo\",\"file_name\":\"hello.txt\",\"content\":\"$B64\",\"is_base64\":\"true\"}]}"
# 返回里取 ticket
```

轮询票椐（POST + JSON body，非 GET query）：

```bash
curl -s -X POST http://localhost:10090/api/v1/knowledge/add/task/status \
  -H 'Content-Type: application/json' -d '{"ticket":"<ticket>"}'
# status=done 即入库完成
```

### 6.3 检索（原始）

```bash
curl -s -X POST http://localhost:10090/plugin/rag/recall-raw \
  -H 'Content-Type: application/json' \
  -d '{"query":"普通交易买入","domain":"sse","mode":"direct","level":"chunk","top_k":5}'
```

### 6.4 智能问答（流式）

```bash
# 1) 提交问题，拿 session_id
SID=$(curl -s -X POST http://localhost:10090/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"query":"普通交易买入的流程","domains":["sse"]}' \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['data']['session_id'])")
echo "session=$SID"

# 2) 轮询流（SSE：text token / event:citations 证据 / event:trace 链路 / final）
curl -N "http://localhost:10090/api/v1/knowledge/answer/stream?session_id=$SID&offset=0"

# 3) 完成后取合并 trace（检索闭环 + 生成耗时）
curl -s "http://localhost:10090/api/v1/knowledge/answer/trace?session_id=$SID" | python3 -m json.tool
```

回答形态按意图自适应：总结/原理/对比 → 自然语言带 `[n]` 引用；列举/查用例 → markdown 表格；计数 → 自然语言复述。证据（`citations` 事件）下发检索全部结果供核对。

### 6.5 删除

```bash
curl -s -X POST http://localhost:10090/api/v1/knowledge/del \
  -H 'Content-Type: application/json' -d '{"domain":"sse","filenames":["hello.txt"]}'
```

## 7. 常见问题

| 现象 | 排查 |
|------|------|
| `docker compose build` 卡在 IK 插件下载 | 网络问题，构建会跳过 IK（ES 仍可用，仅启用 obf 时需 IK）；联网后重 build |
| `/knowledge/domains` 超时无响应 | kb-es / kb-postgres 未就绪；`docker compose ps` 看健康状态，`docker compose logs kb-es` 排查 |
| `/knowledge/answer` 返回"answer generation 未启用（LLM 不可用）" | `$.llm-model` 未配或不可达；填好 `base_url` / `api_key` 后 `docker compose restart kb-server` |
| 检索结果差 | 配 `$.reranker`；或检查 `$.es` 索引是否建成、入库是否完成（票椐 status=done） |
| 端口冲突 | 改 `docker-compose.yml` 的 `ports` 映射，同步改前端 `VITE_API_BASE` |

## 8. 启用内容混淆（obf）

默认 `$.obf.vocab_path` 为空 → **休眠明文**（服务可正常启动）。

启用步骤：

1. 确保 ES 里已装 IK 插件（`docker/elasticsearch/Dockerfile` 构建时装 `analysis-ik-8.18.0`，离线则跳过——需联网重 build）。
2. 跑活体校准（需 ES 可达）：
   ```bash
   docker compose exec kb-server python -m rag.obf.selfcheck
   # 读取输出里的 [INFO] 行：ik_version 与 ik_probe_tokens
   ```
3. 把校准值回填 `conf/config-dev.json` 的 `$.obf`：
   ```json
   "obf": {
     "vocab_path": "/app/pkg/obf/vocab.bin",
     "ik_version": "<校准值>",
     "ik_probe_tokens": ["<校准值>..."],
     "analyzer": "ik_smart"
   }
   ```
4. 重启 `kb-server`：`docker compose restart kb-server`。启动期 IK 断言通过即加载码表，`pkg/obf/vocab.bin` 首写创建。

## 9. 运维

```bash
docker compose logs -f kb-server         # 跟日志
docker compose restart kb-server         # 改 conf 后生效
docker compose down                      # 停全栈（卷保留）
docker compose down -v                   # 停并清卷（ES/PG/MinIO 数据全丢，谨慎）
docker compose exec kb-server python -c "..."   # 容器内调试
```

PG / ES / MinIO / Redis 数据均落在命名卷（`kb_postgres_data` / `kb_es_data` / `kb_minio_data` / `kb_redis_data`），`docker compose down` 不丢；`-v` 才清。