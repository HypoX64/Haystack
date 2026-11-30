# -*- coding: utf-8 -*-
"""端到端冒烟测试：小目录抽样跑通 扫描→特征→聚类→候选 全流程。

用法: python smoke_test.py [根目录] [每个目录图片上限]
"""
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config

# 把测试库与正式库隔离
TEST_DB = os.path.join(config.DATA_DIR, "smoke.db")
TEST_FACE = os.path.join(config.DATA_DIR, "smoke_faces")
TEST_THUMB = os.path.join(config.DATA_DIR, "smoke_thumbs")
os.makedirs(TEST_FACE, exist_ok=True)
os.makedirs(TEST_THUMB, exist_ok=True)

config.DB_PATH = TEST_DB
config.FACE_DIR = TEST_FACE
config.THUMB_DIR = TEST_THUMB

from core import db, engine

ROOT = sys.argv[1] if len(sys.argv) > 1 else r"E:\phone\person"
MAXIMG = int(sys.argv[2]) if len(sys.argv) > 2 else 12
config.MAX_IMAGES_PER_DIR = MAXIMG


def main():
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    for f in os.listdir(TEST_FACE):
        os.remove(os.path.join(TEST_FACE, f))
    for f in os.listdir(TEST_THUMB):
        os.remove(os.path.join(TEST_THUMB, f))

    # 挑几个典型目录：照片适中、有代表性
    subs = engine.list_subdirs(ROOT)
    picked = []
    for name, path in subs:
        imgs = engine.list_images(path)
        if 5 <= len(imgs) <= 60:
            picked.append((name, path))
        if len(picked) >= 4:
            break
    if not picked:
        picked = subs[:3]

    print(f"测试目录 {len(picked)} 个: {[p[0] for p in picked]}")

    # 构造临时根目录，仅含选中的子目录（软链接在 Windows 需要权限，这里改用直接注册）
    t0 = time.time()
    from core import face_engine
    face_engine.warmup()

    for name, path in picked:
        row = engine.ensure_dir_row(name, path, name)
        st = engine.process_dir(row, force=True)
        print(f"  {name}: 状态={st}")

    # 打印候选
    print("\n===== 候选人物结果 =====")
    items = engine.pending_list()
    for it in items:
        print(f"\n[{it['name']}] 照片 {it['image_processed']}/{it['image_total']}  "
              f"人脸 {it['face_count']}  候选 {it['candidate_count']} 个")
        for c in it["candidates"][:5]:
            mark = " <== 推荐" if c["recommended"] else ""
            print(f"    rank{c['rank']}: {c['photo_count']} 张照片 "
                  f"占比 {c['ratio']*100:.1f}%  脸数 {c['face_count']}  "
                  f"质量 {c['quality']}{mark}")

    # 确认第一个候选
    if items:
        first = items[0]
        if first["candidates"]:
            res = engine.confirm_dir(first["dir_id"], first["candidates"][0]["rank"],
                                     first["name"])
            print(f"\n确认测试: {res}")
        else:
            engine.confirm_dir(first["dir_id"], -1, first["name"])
            print(f"\n确认测试(无人脸): 已标记")

    # 拒绝测试
    if len(items) > 1:
        engine.reject_dir(items[1]["dir_id"])
        print(f"拒绝测试: {items[1]['name']} 已标记跳过")

    print(f"\n统计: {engine.stats()}")
    print(f"总耗时: {time.time() - t0:.1f}s  (每目录上限 {MAXIMG} 张)")

    # 二次增量扫描验证：应全部跳过
    print("\n===== 增量扫描验证 =====")
    t1 = time.time()
    for name, path in picked:
        row = db.q1("SELECT * FROM dirs WHERE path=?", (path,))
        r = engine.process_dir(row, force=False)
        print(f"  {name}: {r}")
    print(f"增量扫描耗时: {time.time()-t1:.2f}s（应接近 0，全部跳过）")

    # 校验输出文件
    faces = [f for f in os.listdir(TEST_FACE)]
    thumbs = [f for f in os.listdir(TEST_THUMB)]
    print(f"\n人脸小图 {len(faces)} 个, 缩略图 {len(thumbs)} 个")
    assert len(faces) > 0, "未生成人脸小图"
    print("\n[PASS] 端到端流程验证通过")


if __name__ == "__main__":
    main()
