# kb-web —— 行业语料智能问答前端

> 中文版。English: [README.en.md](README.en.md)。

Vite + React 18 + TypeScript + Antd + TailwindCSS 的单页应用，对接 [kb-server](../kb-server) 知识库后端的智能问答 / 入库 / 域管理界面。

## 开发

```bash
npm install
# .env.development 配置后端地址（开发用）
echo 'VITE_API_BASE=http://localhost:10090' > .env.development
npm run dev      # http://localhost:5173
```

`VITE_API_BASE` 为空时前端发**相对 `/api` 请求**，需同源反代（见部署节）。

## 部署（Docker，推荐）

前端构建为静态 SPA，用 nginx 托管并反代 `/api` 到 kb-server。后端地址在**运行时**注入，无需重新构建。

```bash
# 构建镜像（VITE_API_BASE 留空 → 走 nginx 同源反代，推荐）
docker build -t kb-web .

# 运行，通过 BACKEND 环境变量指向 kb-server
#   同机 compose 网络：BACKEND=kb-server:10090（默认）
#   跨机：BACKEND=192.168.1.10:10090
docker run -d -p 8080:80 -e BACKEND=kb-server:10090 --name kb-web kb-web
```

访问 `http://localhost:8080`。

> `BACKEND` 在容器启动时由 nginx 官方镜像的 envsubst 注入到 nginx 配置，改后端地址**无需重新 build**，重启容器即可。

### 前后端同栈（docker compose）

把 kb-web 接到 kb-server 的 compose 网络，前端容器 `BACKEND=kb-server:10090` 直连。在 kb-server 的 `docker-compose.yml` 追加：

```yaml
  kb-web:
    image: kb-web:latest
    build: ../kb-web        # 指向 kb-web 目录
    environment:
      - BACKEND=kb-server:10090
    ports:
      - "8080:80"
    depends_on:
      - kb-server
```

然后 `docker compose up -d kb-web`。

### 跨域部署

若前端与后端不同域，构建时直接把后端地址编进静态包（不走 nginx 反代）：

```bash
docker build --build-arg VITE_API_BASE=http://your-backend-host:10090 -t kb-web .
docker run -d -p 8080:80 --name kb-web kb-web
```

此时 nginx 不再反代 `/api`（前端直连 `VITE_API_BASE`），需后端开启 CORS（kb-server 已带 `flask-cors`）。

## 配置

| 环境变量 | 阶段 | 默认 | 说明 |
|----------|------|------|------|
| `VITE_API_BASE` | 构建时 (`--build-arg`) | 空 | 后端地址。空 → 相对 `/api`，由 nginx 反代；非空 → 前端直连该地址（跨域，需 CORS） |
| `BACKEND` | 运行时 (`-e`) | `kb-server:10090` | nginx 反代 `/api` 的上游。仅 `VITE_API_BASE` 为空时生效 |

## 本地构建（不用 Docker）

```bash
npm install
npm run build      # 产出 dist/
# 用任意静态服务器托管 dist，并反代 /api → kb-server:10090
npm run preview    # 或本地预览（不反代，需配 VITE_API_BASE）
```

## 目录结构

```
kb-web/
├── Dockerfile                 # 多阶段：node 构建 → nginx 托管
├── nginx.conf.template        # nginx 配置模板（envsubst 注入 BACKEND）
├── .dockerignore
├── package.json
├── vite.config.ts
├── tailwind.config.js
├── index.html
├── docs/
└── src/
    ├── main.tsx / App.tsx     # 入口 + 路由
    ├── pages/                  # Workspace / Search / Overview / Admin
    ├── components/             # AnswerCard / ChatFlow / PipelineTimeline ...
    ├── api/                    # 后端 API 客户端（client.ts 读 VITE_API_BASE）
    ├── theme/                  # tokens / glass.css
    └── types/                  # api 类型
```