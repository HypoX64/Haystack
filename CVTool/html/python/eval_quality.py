# -*- coding: utf-8 -*-
"""质量评估：抽样检查候选人物的合理性（用真实DB结果）。"""
import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import db, engine


def main():
    rows = db.q("SELECT * FROM dirs WHERE status='ready' ORDER BY image_total DESC")
    print(f"待确认目录: {len(rows)}\n")

    # 统计：是否有明确主角（第一个候选占比显著领先）
    strong = 0
    weak = 0
    nocand = 0
    ratios = []

    samples = []
    for r in rows:
        item = engine._build_candidate(r)
        cands = item["candidates"]
        if not cands:
            nocand += 1
            continue
        top = cands[0]
        ratios.append(top["ratio"])
        gap = top["ratio"] - (cands[1]["ratio"] if len(cands) > 1 else 0)
        if top["ratio"] >= 0.4 and gap >= 0.15:
            strong += 1
        else:
            weak += 1
        samples.append((r["name"], item["image_processed"], len(cands),
                        top["photo_count"], round(top["ratio"] * 100, 1),
                        round(gap * 100, 1)))

    print(f"有明确主角(占比>=40%且领先>=15%): {strong}")
    print(f"主角不明确（合影多/混杂）       : {weak}")
    print(f"无人脸候选                       : {nocand}")
    if ratios:
        ratios.sort()
        print(f"首位候选占比: 中位数 {ratios[len(ratios)//2]*100:.0f}%  "
              f"均值 {sum(ratios)/len(ratios)*100:.0f}%")

    print("\n=== 明细（按照片数降序，前25个）===")
    print(f"{'目录':24s} {'照片':>4s} {'候选':>4s} {'首位张数':>6s} {'占比':>6s} {'领先':>6s}")
    for name, imgs, nc, pc, ratio, gap in samples[:25]:
        print(f"{name[:22]:24s} {imgs:>4d} {nc:>4d} {pc:>6d} {ratio:>5.1f}% {gap:>5.1f}%")


if __name__ == "__main__":
    main()
