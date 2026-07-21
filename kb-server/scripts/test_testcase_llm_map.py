#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""临时验证脚本:用真实 conf 跑 parse_testcase 的 LLM 表头映射,看 ETF 文件能否识别。

用法(容器内,需 docker cp 进 /app/):
    python /tmp/test_testcase_llm_map.py <xlsx绝对路径>
"""
import os, sys
from os import path

_HERE = path.dirname(path.abspath(__file__))


def _bootstrap_conf():
    from commons.confs import Configer, DefaultConfigerInitializer
    candidates = [_HERE, path.join(_HERE, "..")]
    app_home = None
    for c in candidates:
        c = path.abspath(c)
        if path.isdir(path.join(c, "conf")):
            app_home = c
            break
    if app_home is None:
        raise RuntimeError("找不到 conf/")
    env_name = os.environ.get("FLASK_ENV", "")
    if not env_name:
        cands = [f for f in os.listdir(path.join(app_home, "conf")) if f.startswith("config-") and f.endswith(".json")]
        env_name = cands[0][len("config-"):-len(".json")]
    import json
    with open(path.join(app_home, "conf", f"config-{env_name}.json"), "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return Configer(cfg, DefaultConfigerInitializer(None, log_file_name="test_tc_llm_map"))


def main():
    fpath = sys.argv[1] if len(sys.argv) > 1 else "/app/ETF基金申赎测试用例.xlsx"
    conf = _bootstrap_conf()
    from rag.structured_etl import parse_testcase
    data = open(fpath, "rb").read()
    print(f"[run] parsing {fpath} with LLM header mapping ...")
    rows = parse_testcase(data, path.basename(fpath), source_file=path.basename(fpath), conf=conf)
    print(f"[done] rows={len(rows)}")
    # 概览:case_id 分布 + 首尾几行
    from collections import Counter
    c = Counter(r.get("case_id") for r in rows)
    print(f"[case_id 分布] {len(c)} 个用例: {dict(c)}")
    print("[首 3 行]")
    for r in rows[:3]:
        print({k: r.get(k) for k in ("case_id","scenario","test_name","step_no","step","expected")}, "payload_keys=", list((r.get("payload") or {}).keys()))
    print("[末 2 行]")
    for r in rows[-2:]:
        print({k: r.get(k) for k in ("case_id","scenario","test_name","step_no","step","expected")})


if __name__ == "__main__":
    main()