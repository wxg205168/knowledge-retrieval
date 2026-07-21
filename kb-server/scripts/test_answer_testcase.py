#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""临时:验证用例查询走"用例直出"而非 prose。容器外跑(host 10090)。"""
import sys, json, time, urllib.request

BASE = "http://localhost:10090"
Q = sys.argv[1] if len(sys.argv) > 1 else "上交所基金申赎测试用例"
DOMAIN = sys.argv[2] if len(sys.argv) > 2 else "sse"


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


d = post("/api/v1/knowledge/answer", {"query": Q, "domains": [DOMAIN], "top_k": 10})
data = d.get("data") or {}
sid = data.get("session_id")
print("session_id:", sid, "initial_status:", data.get("status"))
if not sid:
    print("resp:", json.dumps(d, ensure_ascii=False)[:500]); sys.exit(1)

# 轮询 stream 直到 done
final = None
for _ in range(40):
    time.sleep(2)
    s = get(f"/api/v1/knowledge/answer/stream?session_id={sid}&offset=0")
    sd = s.get("data") or s
    final = sd.get("final")
    if final:
        break
print("=== answer_kind:", (final or {}).get("answer_kind"))
af = (final or {}).get("answer_full") or ""
print("=== answer_full head (600) ===")
print(af[:600])
if af:
    print("... [total len:", len(af), "]")