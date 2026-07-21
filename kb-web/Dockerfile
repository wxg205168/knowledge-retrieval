# ===== Stage 1: 构建 SPA =====
FROM node:20-alpine AS build

WORKDIR /app

# 先拷依赖清单，利用 docker 层缓存
COPY package.json package-lock.json* ./
RUN npm ci

# 拷源码构建
COPY . .

# VITE_API_BASE：后端地址。留空 → 前端发相对 /api 请求，由 nginx 反代到后端（同源，推荐）。
# 若前后端不同域，传 --build-arg VITE_API_BASE=http://your-backend:10090 重新构建。
ARG VITE_API_BASE=""
ENV VITE_API_BASE=$VITE_API_BASE
RUN npm run build

# ===== Stage 2: nginx 托管 dist =====
FROM nginx:1.27-alpine

# 清掉默认配置；放 SPA + /api 反代模板（BACKEND 由运行时 envsubst 注入）
RUN rm -f /etc/nginx/conf.d/default.conf
COPY nginx.conf.template /etc/nginx/templates/default.conf.template

# 构建产物
COPY --from=build /app/dist /usr/share/nginx/html

# 运行时环境：后端上游地址。默认 kb-server:10090（与 kb-server compose 同网络）。
# 跨机器部署：docker run -e BACKEND=192.168.1.10:10090 ...
ENV BACKEND=kb-server:10090

EXPOSE 80

# nginx 官方镜像 entrypoint 会 envsubst /etc/nginx/templates/*.template → /etc/nginx/conf.d/，
# 仅替换已定义的环境变量（BACKEND），nginx 自身 $uri/$host 不受影响。