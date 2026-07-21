FROM docker.elastic.co/elasticsearch/elasticsearch:8.18.0

# 安装 IK 分词插件（obf 启用时 obf_bootstrap 需 ik_smart 做活体断言）。
# 离线/无外网时允许跳过：ES 索引本身用自定义 obf_analyzer，不依赖 IK 即可建索引；
# 仅当后续要启用混淆时才需要 IK，故下载失败不阻断镜像构建。
RUN bin/elasticsearch-plugin install --batch \
        https://release.infinilabs.com/analysis-ik/stable/elasticsearch-analysis-ik-8.18.0.zip \
    || echo "IK plugin install skipped (no network) — ES still usable; enable obf later requires IK"