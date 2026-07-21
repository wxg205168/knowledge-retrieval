#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理中文键遗留数据(域命名统一为 code 作标识符、中文纯显示后的一次性清扫)。

背景见 memory/domain-naming-chinese-vs-lowercase.md:
历史上 RULE/ES 接受中文域,出现过 `上交所_rule_store` 这类中文键 ES 索引,
以及 `kb:domain:meta:上交所`、`rag:exp:上交所:*` 等中文键 Redis 记录。
现在已统一:ingest/检索入参 name→code 归一,展示边界 code→name 映射,
中文不再作存储键。本脚本把残留的中文键数据清掉。

默认 dry-run(只打印将删除什么),确认无误加 --apply 真删。

用法(容器内,FLASK_ENV 已设):
    python scripts/cleanup_chinese_domain_keys.py            # 预览
    python scripts/cleanup_chinese_domain_keys.py --apply     # 真删
"""
import os
import re
import sys
import json
from os import path

# 让脚本能 import src 下的模块(容器内 /app,本地仓库根)
_HERE = path.dirname(path.abspath(__file__))
_SRC = path.join(_HERE, "..", "src")
sys.path.insert(0, _SRC)

CODE_RE = re.compile(r"^[a-z0-9]+$")


def _is_chinese_key(s: str) -> bool:
    """非小写 code 视为中文键遗留(含中文/大写/含下划线等历史变体)。"""
    return not bool(CODE_RE.match(s or ""))


def _bootstrap_conf():
    from commons.confs import Configer, DefaultConfigerInitializer
    # 脚本可能在仓库 scripts/ 子目录(本地)或容器 /app 根下;找含 conf/ 的目录作 app_home
    candidates = [_HERE, path.join(_HERE, ".."), path.join(_HERE, "..", "..")]
    app_home = None
    for c in candidates:
        c = path.abspath(c)
        if path.isdir(path.join(c, "conf")):
            app_home = c
            break
    if app_home is None:
        raise RuntimeError("找不到 conf/ 目录(脚本需放在仓库 scripts/ 或容器 /app 下)")
    env_name = os.environ.get("FLASK_ENV", "")
    if not env_name:
        cands = [f for f in os.listdir(path.join(app_home, "conf")) if f.startswith("config-") and f.endswith(".json")]
        if not cands:
            raise RuntimeError("未设 FLASK_ENV 且 conf/ 下无 config-*.json")
        env_name = cands[0][len("config-"):-len(".json")]
        print(f"[warn] FLASK_ENV 未设,兜底用 {env_name}")
    conf_file = path.join(app_home, "conf", f"config-{env_name}.json")
    with open(conf_file, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="cleanup_chinese_keys"))


def _get_redis(conf):
    """直接读 $.redis 建连接(不依赖 StrRedisBuilder 单例,后者需 app 级初始化)。"""
    import redis as _redis
    rc = conf.find_first_value("$.redis") or {}
    if not rc:
        return None
    try:
        return _redis.Redis(
            host=rc.get("host", "localhost"),
            port=int(rc.get("port", 6379)),
            db=int(rc.get("db", 0)),
            password=rc.get("password") or None,
            decode_responses=False,
        )
    except Exception as e:
        print(f"[Redis] 连接失败: {e}")
        return None


def cleanup_es(conf, apply: bool) -> int:
    """删除中文键 ES 索引(domain 段非 ^[a-z0-9]+$ 的 *_store 索引)。"""
    from rag.es_store_service import _DOMAIN_INDEX_SUFFIXES, _parse_es_conn
    from elasticsearch import Elasticsearch
    es_cfg = conf.find_first_value("$.es") or {}
    client = Elasticsearch(**_parse_es_conn(es_cfg))
    resp = client.indices.get(index="*_store")
    targets = []
    for idx_name in (resp or {}).keys():
        s = str(idx_name)
        if not s.endswith("_store"):
            continue
        domain = ""
        for suffix in _DOMAIN_INDEX_SUFFIXES:
            if s.endswith(suffix):
                domain = s[:-len(suffix)]
                break
        if domain and _is_chinese_key(domain):
            targets.append(s)
    print(f"\n[ES] 中文键索引 {len(targets)} 个:")
    for t in targets:
        print(f"  - {t}")
    if apply and targets:
        client.indices.delete(index=",".join(targets))
        print(f"[ES] 已删除 {len(targets)} 个索引")
    elif targets:
        print("[ES] (dry-run,未删;加 --apply 真删)")
    return len(targets)


def cleanup_redis_domain_meta(conf, apply: bool) -> int:
    """删除中文键的领域元数据 kb:domain:meta:<code>。"""
    r = _get_redis(conf)
    if r is None:
        print("[Redis:domain_meta] 不可用,跳过")
        return 0
    try:
        r.ping()
    except Exception as e:
        print(f"[Redis:domain_meta] ping 失败,跳过: {e}")
        return 0
    prefix = "kb:domain:meta:"
    targets = []
    for k in r.scan_iter(match=f"{prefix}*", count=500):
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        code = ks[len(prefix):]
        if _is_chinese_key(code):
            targets.append(ks)
    print(f"\n[Redis:domain_meta] 中文键 {len(targets)} 个:")
    for t in targets:
        print(f"  - {t}")
    if apply and targets:
        r.delete(*targets)
        print(f"[Redis:domain_meta] 已删除 {len(targets)} 个")
    elif targets:
        print("[Redis:domain_meta] (dry-run,未删;加 --apply 真删)")
    return len(targets)


def cleanup_redis_exp(conf, apply: bool) -> int:
    """删除中文键的检索经验记忆 rag:exp:<domain>:<md5>(陈旧路由经验)。"""
    r = _get_redis(conf)
    if r is None:
        print("[Redis:exp] 不可用,跳过")
        return 0
    try:
        r.ping()
    except Exception as e:
        print(f"[Redis:exp] ping 失败,跳过: {e}")
        return 0
    prefix = "rag:exp:"
    targets = []
    for k in r.scan_iter(match=f"{prefix}*", count=500):
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        # 形如 rag:exp:{domain}:{md5} 或 rag:exp:_all:{md5}
        rest = ks[len(prefix):]
        parts = rest.split(":", 1)
        domain = parts[0] if parts else ""
        if domain and domain != "_all" and _is_chinese_key(domain):
            targets.append(ks)
    print(f"\n[Redis:exp] 中文键 {len(targets)} 个:")
    for t in targets[:50]:
        print(f"  - {t}")
    if len(targets) > 50:
        print(f"  ... 另有 {len(targets)-50} 个省略")
    if apply and targets:
        r.delete(*targets)
        print(f"[Redis:exp] 已删除 {len(targets)} 个")
    elif targets:
        print("[Redis:exp] (dry-run,未删;加 --apply 真删)")
    return len(targets)


def main():
    apply = "--apply" in sys.argv
    print(f"=== 清理中文键遗留 (apply={apply}) ===")
    conf = _bootstrap_conf()
    n_es = cleanup_es(conf, apply)
    n_meta = cleanup_redis_domain_meta(conf, apply)
    n_exp = cleanup_redis_exp(conf, apply)
    total = n_es + n_meta + n_exp
    print(f"\n=== 汇总: 中文键索引 {n_es} / domain_meta {n_meta} / exp {n_exp} / 共 {total} ===")
    if not apply and total:
        print("以上为预览。确认后执行: python scripts/cleanup_chinese_domain_keys.py --apply")
    elif apply:
        print("清理完成。")


if __name__ == "__main__":
    main()