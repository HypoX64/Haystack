# -*- coding: utf-8 -*-
"""存储管理：统计各层占用、执行分级清理。

设计原则：把"能重建的"和"不能重建的"分开对待。
  - cache / models 属于可重建内容，允许一键清空；
  - store 是权威数据，不提供删除入口，只能通过 /api/reset 显式放弃。
"""
import os
import shutil

import config
from core import blobs, db


# ---------------------------------------------------------------- 统计
def _dir_stat(path):
    """返回 (文件数, 总字节)。目录不存在返回 (0, 0)。"""
    files = 0
    size = 0
    if not os.path.isdir(path):
        return 0, 0
    for root, _dirs, names in os.walk(path):
        for n in names:
            try:
                size += os.path.getsize(os.path.join(root, n))
                files += 1
            except OSError:
                pass
    return files, size


def _file_stat(path):
    if os.path.isfile(path):
        try:
            return 1, os.path.getsize(path)
        except OSError:
            pass
    return 0, 0


def usage():
    """分层统计，返回可直接渲染给前端的数据结构。"""
    items = []

    # 缓存图片现在存在库里，先取出来避免与库文件大小重复计算
    blob_bytes = blobs.total_bytes()

    # ---- 权威数据：索引库（含 WAL 伴生文件）----
    db_files = 0
    db_size = 0
    for suffix in ("", "-wal", "-shm"):
        f, s = _file_stat(config.DB_PATH + suffix)
        db_files += f
        db_size += s
    # 参数配置同属权威数据：记录用户的显式选择，删掉无法还原
    cfg_path = os.path.join(config.STORE_DIR, "settings.json")
    f, s = _file_stat(cfg_path)
    db_files += f
    db_size += s

    # 库文件同时装着向量和图片，这里拆开显示，
    # 否则用户会以为"索引数据库"占了几百 MB 全是向量。
    items.append({
        "key": "store",
        "group": "store",
        "name": "索引数据库",
        "path": config.DB_PATH,
        "files": db_files,
        "bytes": max(0, db_size - blob_bytes),
        "removable": False,
        "desc": "确认结果、人脸向量与扫描状态（不含图片缓存）。删除后无法恢复，只能重新扫描",
    })

    # ---- 缓存：缩略图 ----
    items.append({
        "key": "thumbs",
        "group": "cache",
        "name": "照片缩略图",
        "path": f"{config.DB_PATH} · blobs(thumb)",
        "files": blobs.count(blobs.KIND_THUMB),
        "bytes": blobs.total_bytes(blobs.KIND_THUMB),
        "removable": True,
        "desc": "列表预览用，存于索引库的 blobs 表。删除后重新扫描会自动重建",
    })

    # ---- 缓存：人脸小图 ----
    items.append({
        "key": "faces",
        "group": "cache",
        "name": "人脸小图",
        "path": f"{config.DB_PATH} · blobs(face)",
        "files": blobs.count(blobs.KIND_FACE),
        "bytes": blobs.total_bytes(blobs.KIND_FACE),
        "removable": True,
        "desc": "候选人物与封面图用，存于索引库的 blobs 表。删除后重新扫描会自动重建",
    })

    # ---- 兼容：迁移遗留的散文件 ----
    legacy = blobs.file_cache_stats()
    legacy_files = sum(v["files"] for v in legacy.values())
    if legacy_files:
        items.append({
            "key": "legacy",
            "group": "cache",
            "name": "遗留缓存文件",
            "path": config.CACHE_DIR,
            "files": legacy_files,
            "bytes": sum(v["bytes"] for v in legacy.values()),
            "removable": True,
            "desc": "旧版本散落在磁盘上的小图。下次启动会自动导入数据库并清理",
        })

    # ---- 模型：项目预留目录 + 实际位置 ----
    files, size = _dir_stat(config.MODEL_DIR)
    items.append({
        "key": "models_local",
        "group": "models",
        "name": "人脸模型（项目内）",
        "path": config.MODEL_DIR,
        "files": files,
        "bytes": size,
        "removable": True,
        "desc": "项目预留目录，当前通常为空",
    })

    files, size = _dir_stat(config.MODEL_REAL_DIR)
    items.append({
        "key": "models_home",
        "group": "models",
        "name": "人脸模型（用户主目录）",
        "path": config.MODEL_REAL_DIR,
        "files": files,
        "bytes": size,
        "removable": True,
        "desc": "insightface 实际缓存位置。删除后下次启动需重新下载",
    })

    groups = {
        "store": sum(i["bytes"] for i in items if i["group"] == "store"),
        "cache": sum(i["bytes"] for i in items if i["group"] == "cache"),
        "models": sum(i["bytes"] for i in items if i["group"] == "models"),
    }
    groups["total"] = groups["store"] + groups["cache"] + groups["models"]

    return {"items": items, "groups": groups}


# ---------------------------------------------------------------- 清理
def _clear_dir(path):
    """清空目录内容但保留目录本身，返回删除的文件数。"""
    removed = 0
    if not os.path.isdir(path):
        return 0
    for name in os.listdir(path):
        p = os.path.join(path, name)
        try:
            if os.path.isdir(p):
                cnt = sum(len(fs) for _r, _d, fs in os.walk(p))
                shutil.rmtree(p)
                removed += cnt
            else:
                os.remove(p)
                removed += 1
        except OSError:
            pass
    return removed


def clean(level):
    """分级清理。

    level:
      cache  仅清可重建的缩略图与人脸小图
      models 仅清人脸模型
      all    两者都清（不含权威数据）

    返回 {ok, level, removed, usage}
    """
    if level not in ("cache", "models", "all"):
        return {"ok": False, "error": "无效的清理级别"}

    removed = 0
    notes = []

    if level in ("cache", "all"):
        removed += blobs.clear(blobs.KIND_THUMB)
        removed += blobs.clear(blobs.KIND_FACE)
        # 兼容遗留散文件：迁移没跑完或用户手工放进来的
        removed += _clear_dir(config.THUMB_DIR)
        removed += _clear_dir(config.FACE_DIR)
        # 数据库里的文件名引用必须一并置空，
        # 否则前端会继续请求已被删除的 key，出现破图。
        db.x("UPDATE images SET thumb=NULL")
        db.x("UPDATE faces SET face_file=NULL")
        notes.append("缩略图与人脸小图已清空，重新扫描可重建")

    if level in ("models", "all"):
        removed += _clear_dir(config.MODEL_DIR)
        removed += _clear_dir(config.MODEL_REAL_DIR)
        notes.append("模型已删除，下次启动会重新下载（约 325 MB）")

    return {
        "ok": True,
        "level": level,
        "removed": removed,
        "notes": notes,
        **usage(),
    }


# ---------------------------------------------------------------- 清空索引
def reset_index(remove_sidecar=False):
    """清除全部扫描产物，回到"从未扫描过"的状态。

    删除：
      - 索引库里的 dirs / images / faces 记录
      - 缩略图与人脸小图文件
      - 可选：每个照片目录下的 .cvtool/ 结论文件

    保留：识别参数、模型选择、根目录配置。
    这些是用户的偏好设置，不属于"扫描数据"，删了还得重新配一遍。

    为什么要提供删除 .cvtool 的选项：
    ensure_dir_row 在库里没有记录时会从 .cvtool/ 恢复结论，
    只清库不删旁路文件的话，重新扫描会把已确认的目录全部恢复回来，
    "彻底重来"的意图就落空了。
    """
    from core import settings

    # 先记下目录清单：清库之后就查不到了
    dirs = [r["path"] for r in db.q("SELECT path FROM dirs")]
    before = usage()
    freed = before["groups"].get("cache", 0)

    db.reset()
    removed = _clear_dir(config.THUMB_DIR) + _clear_dir(config.FACE_DIR)

    sidecar_files = 0
    sidecar_dirs = 0
    if remove_sidecar:
        for p in dirs:
            side = os.path.join(p, ".cvtool")
            if not os.path.isdir(side):
                continue
            cnt = sum(len(fs) for _r, _d, fs in os.walk(side))
            try:
                shutil.rmtree(side)
                sidecar_files += cnt
                sidecar_dirs += 1
            except OSError:
                pass

    # 库里已无向量，继续保留 applied 会让界面误报"需重扫"
    settings.clear_applied()

    return {
        "ok": True,
        "removed_files": removed,
        "sidecar_files": sidecar_files,
        "sidecar_dirs": sidecar_dirs,
        "freed_bytes": freed,
        **usage(),
    }
