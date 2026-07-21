# Securities Knowledge Retrieval

> [中文版](README.md) | English

A **securities-industry–oriented** knowledge base retrieval project.

This project structures knowledge according to the characteristics of securities-industry documents and applies retrieval optimization by business type. It improves the accuracy of LLM knowledge retrieval, reduces irrelevant recall, and raises answer quality.

> This project provides only the knowledge-organization and retrieval approach. It does **not** include any industry business data.

---

## Features

- 📚 Knowledge-base construction tailored to the securities industry
- 📄 Business-rule document management
- ✅ Test-case knowledge management
- 🔌 API-document management
- 🔍 Categorized retrieval for higher recall accuracy
- 🤖 Usable as a RAG (Retrieval-Augmented Generation) knowledge base
- ⚡ Easy to extend with new document types

---

## Knowledge Categories

The following categories are currently supported:

```
Knowledge Base
│
├── Business Rules        业务规则文档
│
├── Test Cases            测试用例
│
├── API Documents         接口说明
│
└── (Extensible)          可扩展其它文档类型
```

Different document types can use different chunking strategies, indexing methods, and recall strategies, improving overall retrieval quality.

---

## Use Cases

- Securities testing platforms
- AI Q&A
- LLM testing
- RAG knowledge bases
- Enterprise knowledge management
- Intelligent test-case generation
- API Q&A
- Business-rule Q&A

---

## Goals

By managing knowledge by business category, the project aims to:

- Improve retrieval accuracy
- Reduce cross-category false recall
- Improve LLM answer quality
- Support continuous expansion of securities-industry knowledge
- Support enterprise-grade knowledge management

---

## Project Structure

The project consists of two independently deployable subprojects:

```
knowledge-base/
│
├── kb-server/                    Backend: knowledge-base service (ingestion pipeline + Agentic RAG retrieval loop + streaming intelligent Q&A)
│   ├── README.md                  overview + architecture
│   ├── DEPLOY.md                  full deployment guide (build → up → end-to-end verification)
│   ├── Dockerfile                 kb-server image
│   ├── docker-compose.yml         kb-server + Elasticsearch + PostgreSQL + Redis + MinIO
│   ├── docker/elasticsearch/      kb-es image (ES 8.18 + IK analyzer plugin)
│   ├── conf/                      configuration (includes sanitized template config-dev.example.json)
│   ├── src/                       server source
│   └── 数据样本/                   sample data (optional, for quick trial)
│
├── kb-web/                       Frontend: intelligent Q&A / ingestion / domain-management UI (Vite + React + TypeScript)
│   ├── README.md                  development & deployment
│   ├── Dockerfile                 multi-stage build (node build → nginx serve)
│   ├── nginx.conf.template        nginx config template (envsubst injects backend address)
│   └── src/                       frontend source
│
└── README.md                      this file
```

Suggested knowledge-organization layout (users place their own industry data by category):

```
docs/
├── business_rules/      business-rule documents
├── test_cases/          test cases
├── api_documents/       API documents
└── ...                  extensible to other types
```

---

## Quick Start

1. **Deploy the backend**: see [kb-server/DEPLOY.md](kb-server/DEPLOY.md). A single `docker compose up -d` brings up the full stack (kb-server + ES + PostgreSQL + Redis + MinIO); follow the guide to create a domain → ingest → retrieve → run intelligent Q&A end-to-end.
2. **Deploy the frontend**: see [kb-web/README.md](kb-web/README.md). `docker build -t kb-web . && docker run -e BACKEND=kb-server:10090 -p 8080:80 kb-web`.
3. **Ingest your data**: place your own securities-industry documents under `docs/` by category, and ingest them via kb-server's `/api/v1/knowledge/add`.

---

## License

This project is released under the **MIT License**.

Any individual or organization may:

- Use
- Study
- Reference
- Copy
- Modify
- Redistribute
- Use commercially

No authorization from the author is required, but please retain the License notice.

See: [LICENSE](LICENSE)

---

## Disclaimer

This project provides only the knowledge-organization and retrieval implementation; it does **not** include any securities business data.

Users are responsible for ensuring that any data they import complies with the requirements of their organization and applicable laws and regulations.

The author assumes no liability for any outcomes arising from commercial use.

---

## Contributing

Contributions welcome:

- Issues
- Pull requests
- New industry-knowledge category proposals
- Retrieval-optimization suggestions
- Documentation improvements

Let's improve securities-industry knowledge retrieval together.