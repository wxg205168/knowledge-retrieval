# -*- coding: utf-8 -*-
"""rag.obf 启动期接线（S7 + init 接线）。

进程级幂等 `bootstrap(conf)`，在服务构造时调用（VectorStoreService / ESStoreService /
ESSearchService 的 __init__ 末尾各调一次，幂等故只生效首调）：
  - 读 conf `$.obf`：{ vocab_path, ik_version, ik_probe_tokens, analyzer? }
      · 缺失/无 vocab_path → 混淆不启用（休眠，明文落盘/读盘），打告警——等价"未配置即关闭"。
  - 读 conf `$.es` 建 ES 客户端 → analyze_fn（`_analyze` ik_smart）/ plugins_fn（`_cat/plugins`）。
  - `ik_guard.assert_ik(期望版本, 期望探针 token)` → 不符抛 `IkMismatchError` 拒启。
  - `init(vocab_path, tokenizer=EsAnalyzeTokenizer(analyze_fn))`。

期望值（ik_version / ik_probe_tokens）由首次接入真 IK 时校准后写入 conf `$.obf`，**不硬编**
（本机 ES 不可达，无法现测；见 `rag.obf.selfcheck` 活体 `[INFO]` 行的校准输出）。

fail-closed：ES 不可达/连接失败或 IK 断言失败 → bootstrap 抛错 → 服务构造失败 → 拒绝以
未验证 IK 启动（宁可不服务，不可在未验证 IK 下静默写混淆体）。

本模块位于 rag/ 顶层、**不进 rag/obf/ 的 Cython 编译**，故可依赖 elasticsearch 库；编译后的
obf .so 仍只依赖标准库。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Tuple

from commons import logs

try:
    from elasticsearch import Elasticsearch
except Exception:  # pragma: no cover
    Elasticsearch = None  # type: ignore

from .obf import EsAnalyzeTokenizer, init
from .obf.ik_guard import assert_ik, IkMismatchError
from .obf.errors import ObfError

_booted = False  # 进程级幂等标记


def _parse_es_conn(conf: Dict[str, Any]) -> Dict[str, Any]:
    """与 es_store_service._parse_es_conn 同义的最小副本——内联以避免与 es_store_service 循环导入。"""
    hosts = (conf or {}).get("hosts", ["http://127.0.0.1:9200"])
    username = (conf or {}).get("username", "")
    password = (conf or {}).get("password", "")
    api_key = (conf or {}).get("api_key", "")
    kwargs: Dict[str, Any] = {"hosts": hosts}
    if api_key:
        kwargs["api_key"] = api_key
    elif username and password:
        kwargs["basic_auth"] = (username, password)
    if "ca_certs" in (conf or {}):
        kwargs["ca_certs"] = conf["ca_certs"]
    if "verify_certs" in (conf or {}):
        kwargs["verify_certs"] = conf["verify_certs"]
    return kwargs


def bootstrap_with(vocab_path: str,
                   analyze_fn: Callable[[str], List[dict]],
                   plugins_fn: Callable[[], List[dict]],
                   ik_version: str,
                   ik_probe_tokens: Tuple[str, ...],
                   analyzer_name: str = "ik_smart") -> None:
    """核心：IK 断言 + init。注入回调，便于离线测试（不建真 ES 客户端）。"""
    assert_ik(plugins_fn, analyze_fn, ik_version, tuple(ik_probe_tokens))
    init(vocab_path, tokenizer=EsAnalyzeTokenizer(analyze_fn, analyzer_name))


def bootstrap(conf: Any, force: bool = False) -> None:
    """启动期幂等接线：`$.obf` + `$.es` → IK 断言 → init。

    无 `$.obf.vocab_path` → 休眠（明文）+ 告警；已配置但 IK 不符/ES 不可达/缺校准值 → 抛错拒启。
    """
    global _booted
    if _booted and not force:
        return
    obf_cfg = (conf.find_first_value("$.obf") if conf is not None else None) or {}
    if not obf_cfg.get("vocab_path"):
        logs.warn("rag.obf 未配置（conf 缺 $.obf.vocab_path）→ 混淆未启用，明文落盘/读盘")
        _booted = True
        return
    if Elasticsearch is None:
        raise ObfError("rag.obf 启用需要 elasticsearch 库，但未安装")
    ik_version = obf_cfg.get("ik_version")
    ik_probe_tokens = obf_cfg.get("ik_probe_tokens")
    if not ik_version or not ik_probe_tokens:
        raise ObfError(
            "rag.obf 已配置但缺 ik_version/ik_probe_tokens——需先活体校准后回填 conf $.obf"
            "（见 rag.obf.selfcheck 活体 [INFO] 行）"
        )
    es_cfg = (conf.find_first_value("$.es") if conf is not None else None) or {}
    client = Elasticsearch(**_parse_es_conn(es_cfg))
    analyzer_name = obf_cfg.get("analyzer", "ik_smart")

    def analyze(text: str) -> List[dict]:
        return client.indices.analyze(body={"analyzer": analyzer_name, "text": text})["tokens"]

    def plugins() -> List[dict]:
        return client.cat.plugins(format="json")

    try:
        bootstrap_with(obf_cfg["vocab_path"], analyze, plugins,
                       ik_version, ik_probe_tokens, analyzer_name)
        _booted = True
        logs.info("rag.obf 启用：IK 断言通过，码表加载")
    except IkMismatchError as e:
        logs.error(f"rag.obf 启动期 IK 断言失败，拒绝启用混淆：{e}")
        raise


def reset_for_test() -> None:
    """仅测试用：重置进程级幂等标记与 obf 单例（便于在单进程内反复跑 bootstrap 用例）。"""
    global _booted
    _booted = False
    from .obf import core as _core
    _core._cb = None  # type: ignore[attr-defined]