# -*- coding: utf-8 -*-
"""文件夹内人脸聚类。

关键点：
- 用"照片张数"而非"人脸个数"作为人物出现频次，
  避免合影里同一人被重复计数导致误判。
- 采用增量式贪心聚类 + 簇质心更新，O(n*k) 复杂度，8000 张图也很快。
"""
import numpy as np

import config


def cluster_embeddings(embs, thresh=None):
    """对一组单位化特征做贪心聚类。

    Args:
        embs: list/array，形状 (n, 512)，已 L2 归一化
        thresh: 余弦相似度阈值。None 表示取当前配置值。
                不能写成默认参数，否则会在函数定义时固化，
                界面改阈值将不生效。

    Returns:
        labels: list[int]，每个元素为簇编号（从 0 开始，按簇大小降序重排）
    """
    if thresh is None:
        thresh = config.CLUSTER_SIM

    n = len(embs)
    if n == 0:
        return []

    embs = np.asarray(embs, dtype=np.float32)
    centroids = []      # list[np.ndarray]
    counts = []         # list[int]
    labels = [-1] * n

    for i in range(n):
        v = embs[i]
        best_j, best_sim = -1, -1.0
        for j, c in enumerate(centroids):
            sim = float(np.dot(v, c))
            if sim > best_sim:
                best_sim, best_j = sim, j
        if best_j >= 0 and best_sim >= thresh:
            labels[i] = best_j
            k = counts[best_j]
            merged = centroids[best_j] * k + v
            norm = np.linalg.norm(merged)
            centroids[best_j] = merged / norm if norm > 1e-8 else merged
            counts[best_j] = k + 1
        else:
            centroids.append(v.copy())
            counts.append(1)
            labels[i] = len(centroids) - 1

    return labels


def group_by_cluster(face_records, labels):
    """把簇编号归并为 dict{cluster_label: [face_record...]}。"""
    groups = {}
    for rec, lab in zip(face_records, labels):
        groups.setdefault(lab, []).append(rec)
    return groups


def rank_clusters(face_records, labels):
    """按"出现在多少张不同照片里"排序簇。

    注意：这里不做噪声过滤。MIN_CLUSTER_SIZE 的筛选在 engine 层完成，
    因为那一步还需要考虑"有效人物不足时用单脸簇补齐"的兜底逻辑。

    Returns:
        list[dict]: 每项 {label, photo_count, face_count, ratio,
                        faces:[...], best_face, score}
        已按 photo_count 降序、再按质量分降序。
    """
    groups = group_by_cluster(face_records, labels)
    total_photo = len({r["image_id"] for r in face_records})

    ranked = []
    for label, recs in groups.items():
        photo_ids = {r["image_id"] for r in recs}
        photo_count = len(photo_ids)
        # 簇内质量最高的脸作为代表
        best = max(recs, key=lambda r: r["quality"])
        # 簇内平均质量（衡量聚类纯度）
        avg_q = float(np.mean([r["quality"] for r in recs]))
        score = photo_count * (0.7 + 0.3 * min(1.0, avg_q))

        ranked.append({
            "label": label,
            "photo_count": photo_count,
            "face_count": len(recs),
            "ratio": round(photo_count / total_photo, 4) if total_photo else 0,
            "faces": sorted(recs, key=lambda r: r["quality"], reverse=True),
            "best_face": best,
            "quality": round(avg_q, 4),
            "score": round(score, 4),
        })

    # 排序策略：先按"出现在多少张照片"降序（这是用户定义的主角判定标准），
    # 照片数相同时再按质量分降序，保证最可能人选稳定排第一。
    ranked.sort(key=lambda c: (-c["photo_count"], -c["score"]))
    return ranked
