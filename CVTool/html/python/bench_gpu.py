# -*- coding: utf-8 -*-
"""GPU/CPU 性能基准：测量每张照片的检测+特征提取耗时。

用法: python bench_gpu.py [目录] [图片数]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from core import engine, face_engine


def run(limit=20):
    root = r"E:\phone\person\林文雯"
    imgs = engine.list_images(root)
    if not imgs:
        print("没有测试图片")
        return
    imgs = imgs[:limit]

    t0 = time.time()
    face_engine.warmup()
    warm_time = time.time() - t0

    # 预热几张（GPU 首次推理含图优化开销）
    for p in imgs[:3]:
        img = face_engine.load_image(p)
        if img is not None:
            face_engine.detect_and_embed(img)

    n_face = 0
    t1 = time.time()
    for p in imgs:
        img = face_engine.load_image(p)
        if img is None:
            continue
        faces = face_engine.detect_and_embed(img)
        n_face += len(faces)
    cost = time.time() - t1

    info = face_engine.device_info()
    print(f"设备: {info['device']}  GPU: {info.get('gpu', '-')}")
    print(f"模型预热: {warm_time:.1f}s")
    print(f"处理 {len(imgs)} 张图, 检出 {n_face} 张脸")
    print(f"总耗时: {cost:.2f}s")
    print(f"每张: {cost/len(imgs)*1000:.0f} ms")
    print(f"吞吐: {len(imgs)/cost:.1f} 张/秒")


if __name__ == "__main__":
    run(int(sys.argv[1]) if len(sys.argv) > 1 else 20)
