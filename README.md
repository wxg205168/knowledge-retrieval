# Securities Knowledge Retrieval

> 中文 | [English](README.en.md)

一个面向**证券行业**的知识库检索项目。

本项目针对证券行业文档特点，对知识进行结构化分类，并结合业务类型进行检索优化，提升大模型知识检索的准确率，降低无关内容召回，提高回答质量。

> 本项目仅提供知识组织与检索方案，不包含行业业务数据。

---

## 项目特点

- 📚 面向证券行业知识库建设
- 📄 支持业务规则文档管理
- ✅ 支持测试用例知识管理
- 🔌 支持接口说明文档管理
- 🔍 分类检索，提高知识召回准确率
- 🤖 可作为 RAG（Retrieval-Augmented Generation）知识库基础
- ⚡ 易于扩展新的文档类型

---

## 文档分类

目前支持以下知识分类：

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

不同类型文档可采用不同的切分策略、索引方式和召回策略，从而提高整体检索效果。

---

## 适用场景

- 证券测试平台
- AI 智能问答
- 测试大模型
- RAG 知识库
- 企业知识管理
- 测试用例智能生成
- 接口问答
- 业务规则问答

---

## 项目目标

通过业务分类管理知识，实现：

- 提高知识检索准确率
- 减少跨类别误召回
- 提升大模型回答质量
- 支持证券行业知识持续扩展
- 支持企业级知识管理

---

## 项目结构

本项目由前后端两个子项目组成，均可独立部署：

```
knowledge-base/
│
├── kb-server/                    后端：知识库服务（入库流水线 + Agentic RAG 检索闭环 + 智能问答流式生成）
│   ├── README.md                  速览 + 架构说明
│   ├── DEPLOY.md                  完整部署手册（build → up → 端到端验证）
│   ├── Dockerfile                 kb-server 镜像
│   ├── docker-compose.yml         kb-server + Elasticsearch + PostgreSQL + Redis + MinIO
│   ├── docker/elasticsearch/      kb-es 镜像（ES 8.18 + IK 分词插件）
│   ├── conf/                      配置（含脱敏模板 config-dev.example.json）
│   ├── src/                       服务源码
│   └── 数据样本/                   示例数据（可选，用于快速体验）
│
├── kb-web/                       前端：智能问答 / 入库 / 域管理界面（Vite + React + TypeScript）
│   ├── README.md                  开发与部署说明
│   ├── Dockerfile                 多阶段构建（node 构建 → nginx 托管）
│   ├── nginx.conf.template        nginx 配置模板（envsubst 注入后端地址）
│   └── src/                       前端源码
│
└── README.md                      本文件
```

知识组织建议结构（使用者按此分类放入自己的行业数据）：

```
docs/
├── business_rules/      业务规则文档
├── test_cases/          测试用例
├── api_documents/       接口说明
└── ...                  可扩展其它类型
```

---

## 快速开始

1. **部署后端**：见 [kb-server/DEPLOY.md](kb-server/DEPLOY.md)。一键 `docker compose up -d` 起全栈（kb-server + ES + PostgreSQL + Redis + MinIO），按手册建域 → 入库 → 检索 → 智能问答完成端到端验证。
2. **部署前端**：见 [kb-web/README.md](kb-web/README.md)。`docker build -t kb-web . && docker run -e BACKEND=kb-server:10090 -p 8080:80 kb-web`。
3. **导入数据**：按 `docs/` 分类放入你自己的证券行业文档，通过 kb-server 的 `/api/v1/knowledge/add` 入库。

---

## 开源协议

本项目采用 **MIT License**。

任何个人或组织均可：

- 使用（Use）
- 学习（Study）
- 引用（Reference）
- 复制（Copy）
- 修改（Modify）
- 二次开发（Redistribute）
- 商业使用（Commercial Use）

无需获得作者授权，但请保留 License 声明。

详情请参阅：[LICENSE](LICENSE)

---

## 免责声明

本项目仅提供知识组织及检索实现方案，不包含任何证券业务数据。

使用者应自行保证导入数据符合所在机构及相关法律法规要求。

项目作者不对任何商业使用产生的结果承担责任。

---

## 欢迎贡献

欢迎提交：

- Issue
- Pull Request
- 新的行业知识分类方案
- 检索优化建议
- 文档完善

共同完善证券行业知识检索能力。# knowledge-retrieval
