# -*- coding: utf-8 -*-
"""目录旁路元数据（照片目录下的 .cvtool/）。

作用：把每个照片目录的确认结论写一份到目录自身，作为可移植副本。
中央数据库仍是运行时权威，旁路文件不是替代品，而是用于两种情况：

  1) 用户清理了 data/ 或换了机器，结论仍能从照片目录恢复；
  2) 照片目录整体拷贝到别处时，结论跟着走。

代价极小：一个 JSON（含 512 维向量）约 10 KB，一张 160px 代表脸约 10 KB。

重要约束：照片可能位于只读介质、网络盘或受保护目录，
所有写入必须静默降级，绝不能因为写不了旁路文件而中断索引流程。
"""
import json
import os
import shutil
import time

SIDECAR_DIR = ".cvtool"
META_NAME = "subject.json"
PORTRAIT_NAME = "portrait.jpg"
VERSION = 1


def dir_paths(photo_dir):
    """返回 (.cvtool 目录, 元数据路径, 代表脸路径)。"""
    base = os.path.join(photo_dir, SIDECAR_DIR)
    return base, os.path.join(base, META_NAME), os.path.join(base, PORTRAIT_NAME)


def read_meta(photo_dir):
    """读取旁路元数据。不存在、损坏或字段不全时返回 None。"""
    _base, meta_path, _p = dir_paths(photo_dir)
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("name") or data.get("status") not in ("confirmed", "rejected"):
        return None
    return data


def _hide(path):
    """给 .cvtool 目录打隐藏属性，避免干扰用户浏览照片。失败无妨。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)  # HIDDEN
    except Exception:
        pass


def clear_meta(photo_dir):
    """删除旁路元数据（撤销拒绝时调用，避免下次扫描又恢复成已拒绝）。"""
    base, meta_path, portrait_path = dir_paths(photo_dir)
    for p in (meta_path, portrait_path, meta_path + ".tmp"):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    # 目录空了就一并移除，不留空壳
    try:
        if os.path.isdir(base) and not os.listdir(base):
            os.rmdir(base)
    except OSError:
        pass
    return True


def write_meta(photo_dir, name, status, cluster=None, face_count=0,
               image_count=0, embed=None, portrait_src=None,
               portrait_bytes=None, vector_mode=None, vector_faces=0):
    """写入旁路元数据。

    portrait_bytes 优先于 portrait_src：小图已迁入索引库的 blobs 表，
    磁盘上不再有可用文件，调用方直接把字节传进来即可。
    保留 portrait_src 是为了兼容尚未迁移的旧数据。

    vector_mode / vector_faces 记录 embed 是怎么合成的
    （best / mean / weighted，以及参与的脸数）。不记录的话，
    日后换过聚合方式就再也分不清这条向量代表哪种含义。

    返回 (ok: bool, message: str)。任何异常都被吞掉并转成失败结果，
    由调用方决定是否提示，不影响主流程。
    """
    if not os.path.isdir(photo_dir):
        return False, "目录不存在"
    if status not in ("confirmed", "rejected"):
        return False, "状态无需导出"

    has_portrait = bool(portrait_bytes) or (
        portrait_src and os.path.isfile(portrait_src)
    )
    base, meta_path, portrait_path = dir_paths(photo_dir)
    try:
        os.makedirs(base, exist_ok=True)
        payload = {
            "version": VERSION,
            "name": name,
            "status": status,
            "cluster": cluster,
            "face_count": face_count,
            "image_count": image_count,
            "embed": [round(float(x), 6) for x in embed] if embed else None,
            "vector_mode": vector_mode,
            "vector_faces": vector_faces,
            "portrait": PORTRAIT_NAME if has_portrait else None,
            "updated_at": time.time(),
            "source": "cvtool",
        }
        # 先写临时文件再原子替换，避免中途断电留下半截 JSON
        tmp = meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, meta_path)
        _hide(base)
    except OSError as e:
        return False, f"写入失败: {e}"

    if portrait_bytes:
        try:
            with open(portrait_path, "wb") as f:
                f.write(portrait_bytes)
        except OSError:
            # 代表脸写不进去不影响结论本身，仅少了预览图
            return True, "已写入（代表脸写入失败）"
    elif has_portrait:
        try:
            shutil.copyfile(portrait_src, portrait_path)
        except OSError:
            return True, "已写入（代表脸复制失败）"

    return True, "已写入"
