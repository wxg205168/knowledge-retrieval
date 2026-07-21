# kb-web — Industry-Corpus Intelligent Q&A Frontend

A Vite + React 18 + TypeScript + Antd + TailwindCSS single-page app that talks to the [kb-server](../kb-server) knowledge-base backend for intelligent Q&A, ingestion, and domain management.

> English version. 中文版见 [README.md](README.md).

## Development

```bash
npm install
# configure the backend address (dev)
echo 'VITE_API_BASE=http://localhost:10090' > .env.development
npm run dev      # http://localhost:5173
```

When `VITE_API_BASE` is empty, the frontend issues **relative `/api` requests**, which require a same-origin reverse proxy (see Deploy).

## Deploy (Docker, recommended)

The frontend builds to a static SPA served by nginx, which also reverse-proxies `/api` to kb-server. The backend address is injected **at runtime** — no rebuild needed to change it.

```bash
# Build the image (VITE_API_BASE empty → uses nginx same-origin reverse proxy, recommended)
docker build -t kb-web .

# Run, pointing at kb-server via the BACKEND env var
#   same-host compose network: BACKEND=kb-server:10090 (default)
#   cross-host: BACKEND=192.168.1.10:10090
docker run -d -p 8080:80 -e BACKEND=kb-server:10090 --name kb-web kb-web
```

Open `http://localhost:8080`.

> `BACKEND` is injected into the nginx config at container start by the official nginx image's envsubst; changing the backend address needs **no rebuild** — just restart the container.

### Same stack as backend (docker compose)

Attach kb-web to kb-server's compose network; the frontend container connects directly with `BACKEND=kb-server:10090`. Append to kb-server's `docker-compose.yml`:

```yaml
  kb-web:
    image: kb-web:latest
    build: ../kb-web        # path to the kb-web directory
    environment:
      - BACKEND=kb-server:10090
    ports:
      - "8080:80"
    depends_on:
      - kb-server
```

Then `docker compose up -d kb-web`.

### Cross-domain deployment

If frontend and backend are on different domains, bake the backend address into the static bundle at build time (bypass the nginx reverse proxy):

```bash
docker build --build-arg VITE_API_BASE=http://your-backend-host:10090 -t kb-web .
docker run -d -p 8080:80 --name kb-web kb-web
```

In this mode nginx no longer proxies `/api` (the frontend calls `VITE_API_BASE` directly); the backend must enable CORS (kb-server ships with `flask-cors`).

## Configuration

| Env var | Stage | Default | Description |
|---------|-------|---------|-------------|
| `VITE_API_BASE` | build (`--build-arg`) | empty | Backend address. Empty → relative `/api`, reverse-proxied by nginx; non-empty → frontend calls that address directly (cross-domain, needs CORS) |
| `BACKEND` | runtime (`-e`) | `kb-server:10090` | nginx reverse-proxy upstream for `/api`. Effective only when `VITE_API_BASE` is empty |

## Local build (without Docker)

```bash
npm install
npm run build      # outputs dist/
# serve dist/ with any static server and reverse-proxy /api → kb-server:10090
npm run preview    # or preview locally (no reverse proxy — set VITE_API_BASE)
```

## Directory Layout

```
kb-web/
├── Dockerfile                 # multi-stage: node build → nginx serve
├── nginx.conf.template        # nginx config template (envsubst injects BACKEND)
├── .dockerignore
├── package.json
├── vite.config.ts
├── tailwind.config.js
├── index.html
├── docs/
└── src/
    ├── main.tsx / App.tsx     # entry + routing
    ├── pages/                 # Workspace / Search / Overview / Admin
    ├── components/            # AnswerCard / ChatFlow / PipelineTimeline ...
    ├── api/                   # backend API client (client.ts reads VITE_API_BASE)
    ├── theme/                 # tokens / glass.css
    └── types/                 # api types
```