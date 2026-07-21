#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""临时:全面探查一个 testcase xlsx——所有 sheet 的行数/表头/关键列识别/目标关键词命中。"""
import sys, re
import openpyxl

f = sys.argv[1]
KW = sys.argv[2] if len(sys.argv) > 2 else "经手费|佣金|费用|手续费|费率|收费"
pat = re.compile(KW)

wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
print("sheets:", wb.sheetnames)
total = 0
for sn in wb.sheetnames:
    ws = wb[sn]
    rows = list(ws.iter_rows(values_only=True))
    print(f"\n=== sheet={sn} rows={len(rows)} ===")
    # 表头候选:前 20 行里第一个含≥2非空且像表头的行
    for i in range(min(len(rows), 20)):
        cells = [str(c).strip() if c is not None else "" for c in rows[i]]
        nonempty = [c for c in cells if c]
        if len(nonempty) >= 3:
            print(f"  header候选 row{i}: {cells[:12]}")
            break
    # 该 sheet 命中关键词的行
    hits = 0
    samples = []
    for r in rows:
        blob = " ".join(str(c) for c in r if c is not None)
        if pat.search(blob):
            hits += 1
            if len(samples) < 4:
                samples.append([str(c)[:30] if c is not None else "" for c in r[:8]])
    print(f"  关键词[{KW}] 命中行: {hits}")
    for s in samples:
        print("   ", s)
    total += len(rows)
print(f"\n总行数(所有sheet): {total}")