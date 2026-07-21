# -*- coding: utf-8 -*-
"""启动期 IK 版本断言（设计稿 §7.2）。

防 IK 升级/换包导致分词漂移（已落库混淆体解不出）：启动期两层校验，任一不符即
抛 IkMismatchError 拒绝启动。
  1) IK 插件版本 == 固定期望版本（读 `_cat/plugins`）
  2) 固定探针串经 ik_smart 切分 == 期望 token 串（`_analyze`）

期望值（版本号、探针 token 序列）由首次接入真 IK 时校准回填，作为常量传入；不硬编
猜测值——本机 ES 不可达，无法现测。

解耦：调用方注入 plugins_fn()/analyze_fn(text) 回调，本模块不依赖 elasticsearch 库。
"""
from __future__ import annotations

from typing import Callable, List, Optional, Tuple

from .errors import ObfError

PluginsFn = Callable[[], List[dict]]
AnalyzeFn = Callable[[str], List[dict]]

# 固定探针串（中文+无明显歧义，跨 IK 版本稳定）
_PROBE_TEXT = "证券交易所测试"


class IkMismatchError(ObfError):
    """IK 插件版本或探针分词结果与锁定值不符，拒绝启动。"""


def ik_plugin_version(plugins_fn: PluginsFn) -> Optional[str]:
    """从 `_cat/plugins` 结果中找 IK 插件版本。无则返回 None。"""
    for row in plugins_fn():
        comp = (row.get("component") or row.get("name") or "")
        if "analysis-ik" in comp:
            return row.get("version")
    return None


def probe_tokens(analyze_fn: AnalyzeFn, text: str = _PROBE_TEXT) -> Tuple[str, ...]:
    """探针串经 analyze_fn 切分得到的归一化 token 序列（按起始偏移排序）。"""
    toks = analyze_fn(text)
    toks = sorted(toks, key=lambda t: t.get("start_offset", 0))
    return tuple(t.get("token", "") for t in toks if t.get("token"))


def assert_ik(plugins_fn: PluginsFn, analyze_fn: AnalyzeFn,
              expected_version: str,
              expected_probe_tokens: Tuple[str, ...],
              probe_text: str = _PROBE_TEXT) -> None:
    """启动期断言：IK 版本与探针分分均匹配锁定值，否则抛 IkMismatchError。"""
    ver = ik_plugin_version(plugins_fn)
    if ver != expected_version:
        raise IkMismatchError(
            f"IK 插件版本不符：期望 {expected_version!r}，实际 {ver!r}"
        )
    got = probe_tokens(analyze_fn, probe_text)
    if got != tuple(expected_probe_tokens):
        raise IkMismatchError(
            f"IK 探针分词不符：期望 {tuple(expected_probe_tokens)!r}，实际 {got!r}"
        )