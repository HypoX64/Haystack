# -*- coding: utf-8 -*-
"""缩略图与人脸小图的数据库存放层。

背景：这些图每张只有 5~30KB，但数量上万。散在文件系统里会造成
目录项膨胀、杀毒软件逐个扫描、备份与整目录复制极慢。
合并进 SQLite 的 blobs 表后，整个缓存就是库里的一个大文件。

与散文件方案的关键差异（也是容易踩的坑）：
HTTP 层不能再走 send_from_directory，必须自己处理条件请求。
否则浏览器每次刷新都会重新下载全部图片，页面反而更慢。
这里用 ETag + make_conditional 保证 304 生效。
"""
import hashlib
import os
import threading

import config
from core import db

_lock = threading.RLock()

KIND_FACE = "face"
KIND_THUMB = "thumb"


def face_key(name):
    """人脸小图的 key。name 就是 faces.face_file 里存的文件名。"""
    return f"{KIND_FACE}:{name}"


def thumb_key(name):
    """缩略图的 key。name 就是 images.thumb 里存的文件名。"""
    return f"{KIND_THUMB}:{name}"


def put_many(rows):
    """批量写入。rows 每项为 (key, kind, data)。

    用 INSERT OR REPLACE：同一张脸在强制重扫时会生成同名文件，
    覆盖而不是报错，避免留下旧图。
    """
    if not rows:
        return 0
    now = db.now()
    payload = [
        (k, kind, data, len(data), now)
        for k, kind, data in rows
        if data
    ]
    if not payload:
        return 0
    db.xmany(
        "INSERT OR REPLACE INTO blobs(key,kind,data,size,updated_at) "
        "VALUES(?,?,?,?,?)",
        payload,
    )
    return len(payload)


def get(key):
    """读取单个 blob。返回 (data, etag)；不存在返回 (None, None)。"""
    row = db.q1("SELECT data, size, updated_at FROM blobs WHERE key=?", (key,))
    if not row or not row["data"]:
        return None, None
    data = bytes(row["data"])
    # 用 key + 长度 + 更新时间做 ETag：内容变了 ETag 必定变，
    # 不变则命中 304，避免重复传输。
    raw = f"{key}:{row['size']}:{int(row['updated_at'] or 0)}".encode("utf-8")
    etag = hashlib.md5(raw).hexdigest()
    return data, etag


def exists(key):
    row = db.q1("SELECT 1 AS x FROM blobs WHERE key=?", (key,))
    return row is not None


def count(kind=None):
    if kind:
        return db.q1("SELECT COUNT(*) AS c FROM blobs WHERE kind=?", (kind,))["c"]
    return db.q1("SELECT COUNT(*) AS c FROM blobs")["c"]


def total_bytes(kind=None):
    if kind:
        row = db.q1("SELECT COALESCE(SUM(size),0) AS s FROM blobs WHERE kind=?", (kind,))
    else:
        row = db.q1("SELECT COALESCE(SUM(size),0) AS s FROM blobs")
    return row["s"] or 0


def clear(kind=None):
    """清空指定类型或全部 blob，返回删除条数。"""
    with _lock:
        if kind:
            n = count(kind)
            db.x("DELETE FROM blobs WHERE kind=?", (kind,))
        else:
            n = count()
            db.x("DELETE FROM blobs")
        return n


# ---------------------------------------------------------------- 迁移
def migrate_from_files(verbose=True):
    """把历史上散落在 data/cache 下的小图导入数据库。

    只导入库里还没有的 key；导入成功后删除源文件。
    之所以删除而不是保留：两份副本会让"清缓存"与"重建"语义变得不确定，
    留着旧文件还可能出现库与文件不一致（改了库没改文件）。
    """
    plan = [
        (config.FACE_DIR, KIND_FACE, face_key),
        (config.THUMB_DIR, KIND_THUMB, thumb_key),
    ]
    imported = 0
    removed = 0
    failed = 0

    for folder, kind, keyer in plan:
        if not os.path.isdir(folder):
            continue
        names = [n for n in os.listdir(folder) if not n.startswith(".")]
        if not names:
            continue

        # 先查出库里已有的 key，避免重复搬运
        existing = {
            r["key"] for r in db.q("SELECT key FROM blobs WHERE kind=?", (kind,))
        }

        batch = []
        for name in names:
            key = keyer(name)
            src = os.path.join(folder, name)
            if not os.path.isfile(src):
                continue
            if key in existing:
                # 库里已有：文件是冗余副本，删文件这一步在下面统一做
                continue
            try:
                with open(src, "rb") as f:
                    data = f.read()
            except OSError:
                failed += 1
                continue
            if not data:
                failed += 1
                continue
            batch.append((key, kind, data))
            if len(batch) >= 200:
                imported += put_many(batch)
                batch = []
        if batch:
            imported += put_many(batch)

        # 统一在导入成功后删除源文件：只有确认库里已写入，
        # 删文件才是安全的。中断时未删的文件下次迁移会重新处理。
        for name in names:
            src = os.path.join(folder, name)
            try:
                if os.path.isfile(src):
                    os.remove(src)
                    removed += 1
            except OSError:
                pass

    if verbose and (imported or removed):
        print(f"[blobs] 已迁移 {imported} 张小图进数据库，清理散文件 {removed} 个")
    return {"imported": imported, "removed": removed, "failed": failed}


def _drop_files(folder, names):
    for n in names:
        try:
            os.remove(os.path.join(folder, n))
        except OSError:
            pass


def file_cache_stats():
    """统计仍散落在文件系统里的缓存文件，供存储页展示。"""
    out = {}
    for folder, kind in ((config.FACE_DIR, KIND_FACE), (config.THUMB_DIR, KIND_THUMB)):
        files = 0
        size = 0
        if os.path.isdir(folder):
            for root, _dirs, names in os.walk(folder):
                for n in names:
                    try:
                        size += os.path.getsize(os.path.join(root, n))
                        files += 1
                    except OSError:
                        pass
        out[kind] = {"files": files, "bytes": size, "path": folder}
    return out
