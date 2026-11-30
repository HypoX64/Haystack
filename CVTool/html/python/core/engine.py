# -*- coding: utf-8 -*-
"""索引引擎：扫描目录 → 抽人脸特征 → 文件夹内聚类 → 产出人物候选。

设计要点
1. 增量：以 (路径) 为唯一键，已处理过的图片不重复处理；
2. 断点续跑：每个目录处理完立即落库，中途停止不丢成果；
3. 拒绝标记：status='rejected' 的目录在后续扫描中被永久跳过；
4. 采样：超大目录按 mtime 取最新 N 张，控制耗时；
5. 已确认目录补图：新增照片只推理新增的部分，结论保留；
   重聚类会重排簇序号，因此主人公必须靠脸 id 追踪，不能沿用序号。
"""
import io
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np

import config
from core import blobs
from core import cluster as cluster_mod
from core import db
from core import face_engine
from core import settings
from core import sidecar


# ---------------------------------------------------------------- 全局状态
class ScanState:
    # 速度估算窗口：只用最近这么多秒的样本算吞吐。
    # 用全程平均会把启动预热、模型加载的慢速摊进来，
    # 导致刚开跑时剩余时间离谱地长。
    SPEED_WINDOW = 25.0

    def __init__(self):
        self.lock = threading.RLock()
        self.running = False
        self.phase = "idle"          # idle / counting / scanning / clustering / done / stopped / error
        self.root = ""
        self.total_dirs = 0
        self.done_dirs = 0
        self.current_dir = ""
        self.total_images = 0        # 本次需要实际推理的图片数
        self.done_images = 0
        self.skipped_images = 0      # 命中缓存的图片，不计入分母
        self.message = ""
        self.stop_flag = threading.Event()
        self.started_at = 0.0
        self.finished_at = 0.0
        self._samples = []           # [(ts, done_images)]

    def bump_done(self, n=1):
        """累加已完成图片数并采样速度。

        采样限流到 0.5 秒一条：多线程每张都记会让锁变成瓶颈，
        而算剩余时间并不需要那么细的粒度。
        """
        with self.lock:
            self.done_images += n
            now = time.time()
            if not self._samples or now - self._samples[-1][0] >= 0.5:
                self._samples.append((now, self.done_images))
                if len(self._samples) > 80:
                    del self._samples[:-80]

    def _speed(self, now):
        """最近窗口内的处理速度（张/秒）。样本不足时返回 0。"""
        if len(self._samples) < 2:
            return 0.0
        recent = [s for s in self._samples if now - s[0] <= self.SPEED_WINDOW]
        if len(recent) < 2:
            recent = self._samples[-2:]
        dt = recent[-1][0] - recent[0][0]
        dd = recent[-1][1] - recent[0][1]
        if dt <= 0.5 or dd <= 0:
            return 0.0
        return dd / dt

    def snapshot(self):
        with self.lock:
            now = time.time()
            elapsed = (self.finished_at or now) - self.started_at \
                if self.started_at else 0

            total = self.total_images
            done = self.done_images

            # 进度只按图片数算。按目录数算会在目录大小差异大时
            # 严重失真（一个 500 张的目录和一个 3 张的目录权重相同）。
            percent = round(min(100.0, done / total * 100), 1) if total else 0.0

            speed = self._speed(now) if self.running else 0.0
            remaining = max(0, total - done)
            eta = round(remaining / speed, 1) if speed > 0 and remaining else None

            return {
                "running": self.running,
                "phase": self.phase,
                "root": self.root,
                "total_dirs": self.total_dirs,
                "done_dirs": self.done_dirs,
                "current_dir": self.current_dir,
                "total_images": total,
                "done_images": done,
                "skipped_images": self.skipped_images,
                "message": self.message,
                "elapsed": round(elapsed, 1),
                "percent": percent,
                "speed": round(speed, 2),
                "eta": eta,
            }


STATE = ScanState()


def log(msg):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)
    with STATE.lock:
        STATE.message = msg


# ---------------------------------------------------------------- 工具
def list_subdirs(root):
    """列出根目录下的一级子目录（跳过隐藏目录）。"""
    out = []
    try:
        for name in sorted(os.listdir(root)):
            p = os.path.join(root, name)
            if os.path.isdir(p) and not name.startswith(".") and not name.startswith("$"):
                out.append((name, p))
    except Exception as e:
        log(f"列举子目录失败: {root} -> {e}")
    return out


def list_images(dir_path):
    """递归列出目录下所有图片文件（含子目录）。"""
    imgs = []
    for cur, dirs, files in os.walk(dir_path):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not d.startswith("$")]
        for f in files:
            if f.startswith("."):
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in config.IMAGE_EXTS:
                imgs.append(os.path.join(cur, f))
    return imgs


def pick_images(dir_path, limit=None):
    """挑选待处理图片。超大目录按 mtime 取最新的一批。

    limit 为 None 时取当前配置值：默认参数会在函数定义时固化，
    界面调整每目录采样上限将失效。
    """
    if limit is None:
        limit = config.MAX_IMAGES_PER_DIR

    imgs = list_images(dir_path)
    if len(imgs) <= limit:
        return imgs

    def _mtime(p):
        try:
            return os.path.getmtime(p)
        except Exception:
            return 0

    imgs.sort(key=_mtime, reverse=True)
    return imgs[:limit]


def ensure_dir_row(name, path, rel):
    row = db.q1("SELECT * FROM dirs WHERE path=?", (path,))
    if row:
        # 相对路径只是展示用，但根目录从单个变成多个后，
        # 老记录的 rel 缺了根名前缀，会出现两个同名条目无法区分。
        if row["rel"] != rel:
            db.x("UPDATE dirs SET rel=? WHERE id=?", (rel, row["id"]))
            row = db.q1("SELECT * FROM dirs WHERE id=?", (row["id"],))
        return row

    # 库中无记录时，尝试从照片目录下的 .cvtool/ 恢复结论。
    # 这样清理过 data/、换了机器或拷走整个照片目录后，
    # 已确认/已拒绝的目录不会退回待确认队列。
    status = "pending"
    subject = None
    meta = sidecar.read_meta(path)
    if meta:
        status = meta["status"]
        subject = meta.get("name")

    db.x(
        "INSERT INTO dirs(path,name,rel,status,subject_name,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (path, name, rel, status, subject, db.now()),
    )
    return db.q1("SELECT * FROM dirs WHERE path=?", (path,))


def export_sidecar(dir_id):
    """把某目录的当前结论写入照片目录下的 .cvtool/。

    旁路文件是可移植副本，写不进去（只读盘/权限不足）不影响主流程，
    因此这里吞掉所有异常，仅记录日志。
    """
    row = db.q1("SELECT * FROM dirs WHERE id=?", (dir_id,))
    if not row or row["status"] not in ("confirmed", "rejected"):
        return False, "状态无需导出"

    cluster = row["subject_cluster"]
    embed = None
    portrait_bytes = None
    vec_info = {"mode": None, "mode_label": "未指定人物", "face_count": 0,
                "cached": False, "dim": 0}
    if cluster is not None:
        # 代表向量按用户的聚合方式算（高质量单脸 / 全部平均 / 质量加权）。
        # 早期版本固定取质量最高的单脸，现在交给 subject_vector 统一处理，
        # 顺带获得缓存：同一模式重复导出不会再算一遍。
        try:
            v = subject_vector(row)
            if v is not None:
                embed = v.tolist()
        except Exception as e:
            log(f"代表向量计算失败 {row['path']}: {e}")
        vec_info = subject_vector_info(row)

        f = db.q1(
            "SELECT face_file FROM faces WHERE dir_id=? AND cluster_id=? "
            "ORDER BY quality DESC LIMIT 1",
            (dir_id, cluster),
        )
        if f and f["face_file"]:
            # 小图存在索引库的 blobs 表里，磁盘上没有文件可复制。
            # 早期版本用 FACE_DIR 拼路径，缓存入库后该路径必然不存在，
            # 会导致旁路静默缺少代表脸，因此改为直接取字节。
            portrait_bytes, _etag = blobs.get(blobs.face_key(f["face_file"]))

    ok, msg = sidecar.write_meta(
        row["path"],
        row["subject_name"] or row["name"],
        row["status"],
        cluster=cluster,
        face_count=row["face_count"] or 0,
        image_count=row["image_total"] or 0,
        embed=embed,
        portrait_bytes=portrait_bytes,
        vector_mode=vec_info["mode"],
        vector_faces=vec_info["face_count"],
    )
    if not ok:
        log(f"旁路写入失败 {row['path']}: {msg}")
    return ok, msg


def export_all_sidecar():
    """把全部已确认/已拒绝目录的结论导出到各自照片目录。

    用于给历史数据补写旁路副本，或换机后重新生成。
    """
    rows = db.q(
        "SELECT id FROM dirs WHERE status IN ('confirmed','rejected') ORDER BY id"
    )
    exported = 0
    failed = 0
    errors = []
    for r in rows:
        try:
            ok, msg = export_sidecar(r["id"])
            if ok:
                exported += 1
            else:
                failed += 1
                if len(errors) < 5:
                    errors.append(msg)
        except Exception as e:
            failed += 1
            if len(errors) < 5:
                errors.append(str(e))
    return {
        "total": len(rows),
        "exported": exported,
        "failed": failed,
        "errors": errors,
    }


# ---------------------------------------------------------------- 单目录处理
def _reusable(existing, sig, force):
    """这张图能否直接复用已有结果。

    三个条件缺一不可：已有记录、处理过、且向量签名一致。
    少了签名比对，切换模型后旧向量会被当成有效结果留下，
    两套空间混在一起算余弦相似度必然出错。
    """
    return bool(
        existing
        and existing["status"] in ("done", "noface", "error")
        and existing["model"] == sig
        and not force
    )


def plan_dir(dir_row, force=False, sig=None):
    """预扫一个目录：取图片清单并判定哪些需要真正推理。

    只读文件系统与数据库，不写任何状态。因此可以在扫描开始前
    把所有目录跑一遍，得到准确的总数，进度条才不会先冲高再回落。

    返回 {imgs, pending, skipped, stale}
      imgs     该目录参与本次扫描的图片（已按采样上限截取）
      pending  需要推理的 [(path, existing_row)]
      skipped  命中缓存、无需推理的张数
      stale    因向量模型变更而需要重算的张数
    """
    if sig is None:
        sig = config.vector_sig()

    imgs = pick_images(dir_row["path"])

    # 一次性把该目录的处理记录读出来。上万张图逐条 SELECT 会让
    # 预扫阶段慢到无法接受，这里用一次查询建映射。
    rows = {
        r["path"]: r
        for r in db.q(
            "SELECT id, path, status, model FROM images WHERE dir_id=?",
            (dir_row["id"],),
        )
    }

    pending = []
    skipped = 0
    stale = 0
    for ipath in imgs:
        existing = rows.get(ipath)
        if _reusable(existing, sig, force):
            skipped += 1
            continue
        if existing and existing["model"] and existing["model"] != sig:
            stale += 1
        pending.append((ipath, existing))

    return {"imgs": imgs, "pending": pending, "skipped": skipped, "stale": stale}


def process_dir(dir_row, force=False, plan=None):
    """处理单个目录：抽特征 → 聚类 → 产出候选。返回状态字符串。

    已确认目录走补图路径：只推理新增图片，保留用户的确认结论。
    其余情况走常规重算，产出候选并把状态置 ready。

    plan 为 plan_dir() 的结果。传入可避免重复扫盘与查库；
    不传则本地现算，保证单独调用（如 smoke_test）也能工作。
    """
    status = dir_row["status"]

    if status == "confirmed" and not force:
        p = plan if plan is not None else plan_dir(dir_row, force=force)
        return _supplement_confirmed_dir(dir_row, p)

    # 用户已拒绝：跳过（除非强制）
    if status == "rejected" and not force:
        return status

    p = plan if plan is not None else plan_dir(dir_row, force=force)
    return _rebuild_dir(dir_row, p, force=force, auto_plan=plan is None)


def _rebuild_dir(dir_row, plan, force=False, auto_plan=False):
    """常规重算：抽特征 → 聚类 → 产出候选，结束时把状态置 ready。

    已确认目录也会走到这里，但只在两种情况下：
    用户勾了强制重算，或识别模型已变（旧结论不再可信）。
    """
    did = dir_row["id"]
    path = dir_row["path"]

    db.x("UPDATE dirs SET status='scanning', updated_at=? WHERE id=?", (db.now(), did))

    sig = config.vector_sig()

    imgs = plan["imgs"]
    pending_imgs = plan["pending"]

    with STATE.lock:
        STATE.current_dir = dir_row["name"]
        # 主流程的进度总数由 scan() 预统计统一设定并已包含本目录，
        # 这里不能再累加，否则分母会被重复计入。
        # 只有单独调用（未预统计）时才补上分母，保证进度仍有意义。
        if auto_plan:
            STATE.total_images += len(pending_imgs)
        if plan["skipped"]:
            STATE.skipped_images += plan["skipped"]

    if not imgs:
        db.x(
            "UPDATE dirs SET status='empty', image_total=0, image_processed=0, "
            "updated_at=? WHERE id=?", (db.now(), did),
        )
        return "empty"

    # processed 是目录级统计（含命中缓存的），与进度条的 done_images 不同：
    # 后者只统计本次真正推理的张数，否则分母与分子口径不一致会算出错误的百分比。
    skipped_by_model = plan["stale"]
    if skipped_by_model:
        log(f"{dir_row['name']}: {skipped_by_model} 张图因模型变更需重算"
            f"（{sig} 与旧向量不同）")

    processed = plan["skipped"] + _run_pending_images(did, pending_imgs)

    if STATE.stop_flag.is_set():
        db.x("UPDATE dirs SET updated_at=? WHERE id=?", (db.now(), did))
        return "stopped"

    # ---- 聚类 ----
    records, embs = _load_cluster_input(did, dir_row["name"])

    if not records:
        db.x(
            "UPDATE dirs SET status='ready', image_total=?, image_processed=?, "
            "face_count=0, vector_model=?, updated_at=? WHERE id=?",
            (len(imgs), processed, sig, db.now(), did),
        )
        return "ready"

    ranked = _apply_clusters(did, records, embs)

    # 主角判定：排名第一的簇且其出现在 >= MIN_CLUSTER_SIZE 张照片中才算"有人物"
    # 否则视为"未识别出明确主角"，交由用户在候选里人工指定
    subject_cluster = None
    top = ranked[0] if ranked else None
    if top and top["photo_count"] >= config.MIN_CLUSTER_SIZE:
        subject_cluster = 0

    db.x(
        "UPDATE dirs SET status='ready', image_total=?, image_processed=?, "
        "face_count=?, subject_cluster=?, vector_model=?, updated_at=? WHERE id=?",
        (len(imgs), processed, len(records), subject_cluster, sig, db.now(), did),
    )
    return "ready"


def _run_pending_images(dir_id, pending_imgs):
    """并发推理待处理图片，返回真正处理过的张数。

    GPU 推理会释放 GIL，多线程能显著提升吞吐，所以这里用线程池。
    单张失败只记日志不中断：一张坏图不该让整个目录作废。
    """
    if not pending_imgs:
        return 0

    def _task(item):
        ipath, existing = item
        if STATE.stop_flag.is_set():
            return "stopped", ipath
        try:
            _process_one_image(dir_id, ipath, existing)
            return "ok", ipath
        except Exception:
            return "error", ipath

    processed = 0
    workers = max(1, min(config.DIR_WORKERS, len(pending_imgs)))
    if workers == 1 or config.DIR_WORKERS <= 1:
        for item in pending_imgs:
            if STATE.stop_flag.is_set():
                break
            st, ipath = _task(item)
            if st == "error":
                log(f"图片处理异常 {os.path.basename(ipath)}")
            processed += 1
            STATE.bump_done()
        return processed

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_task, item) for item in pending_imgs]
        for fut in as_completed(futures):
            st, ipath = fut.result()
            if st == "stopped":
                continue
            if st == "error":
                log(f"图片处理异常 {os.path.basename(ipath)}")
            processed += 1
            STATE.bump_done()
    return processed


def _load_cluster_input(dir_id, name):
    """读取参与聚类的人脸向量，返回 (records, embs)。

    只取当前向量签名的人脸：跨模型的向量空间不同，混在一起算余弦
    相似度会得到看似正常、实则无意义的结果，必须按签名严格隔离。
    """
    sig = config.vector_sig()
    faces = db.q(
        "SELECT id,image_id,embed,quality,bbox,det_score FROM faces "
        "WHERE dir_id=? AND model=?",
        (dir_id, sig),
    )
    stale_count = db.q1(
        "SELECT COUNT(*) AS c FROM faces WHERE dir_id=? AND (model IS NULL OR model<>?)",
        (dir_id, sig),
    )["c"] or 0
    if stale_count:
        log(f"{name}: 隔离 {stale_count} 条旧模型向量，不参与聚类")

    records = []
    embs = []
    for f in faces:
        if not f["embed"]:
            continue
        arr = np.frombuffer(f["embed"], dtype=np.float32)
        if arr.size != 512:
            continue
        embs.append(arr)
        records.append({
            "face_id": f["id"],
            "image_id": f["image_id"],
            "quality": f["quality"] or 0.0,
            "bbox": f["bbox"],
            "det_score": f["det_score"] or 0.0,
        })
    return records, embs


def _apply_clusters(dir_id, records, embs):
    """聚类并把簇序号写回 faces 表，返回 ranked。"""
    labels = cluster_mod.cluster_embeddings(embs)
    ranked = cluster_mod.rank_clusters(records, labels)

    # faces.cluster_id 存的就是可能性排名，0 最可能
    updates = []
    for rank, c in enumerate(ranked):
        for r in c["faces"]:
            updates.append((rank, r["face_id"]))
    if updates:
        db.xmany("UPDATE faces SET cluster_id=? WHERE id=?", updates)
    return ranked


def _supplement_confirmed_dir(dir_row, plan):
    """给已确认目录补新增图片，保留用户的确认结论。

    与常规重算的关键差别在结尾：重聚类会重新编号簇，
    subject_cluster 这个排名序号重排后不再指向同一个人。
    因此必须先记下原主人公的脸 id，重聚类后再按脸把身份找回来，
    最后写回 confirmed，而不是把目录打回 ready 让用户重认一遍。
    """
    did = dir_row["id"]
    name = dir_row["name"]
    sig = config.vector_sig()

    # 识别模型已变：旧向量不可比，簇结构会整体改变，原结论不再可信。
    # 这种情况必须让用户复核，不能悄悄保留。
    if plan["stale"]:
        log(f"{name}: 识别模型已变更，退回常规重算以便复核")
        return _rebuild_dir(dir_row, plan)

    pending = plan["pending"]
    if not pending:
        return "confirmed"      # 没有新图片，保持原状，连状态都不用动

    # 记下原主人公的脸 id：这是重聚类后唯一可靠的身份锚点。
    old_cluster = dir_row["subject_cluster"]
    owner_ids = set()
    if old_cluster is not None:
        owner_ids = {
            r["id"] for r in db.q(
                "SELECT id FROM faces WHERE dir_id=? AND cluster_id=? AND model=?",
                (did, old_cluster, sig),
            )
        }

    db.x("UPDATE dirs SET status='scanning', updated_at=? WHERE id=?", (db.now(), did))
    try:
        done = _run_pending_images(did, pending)
        if STATE.stop_flag.is_set():
            # 中断：新图已入库但簇编号还没更新。
            # 必须恢复 confirmed，否则目录会永远卡在 scanning。
            db.x("UPDATE dirs SET status='confirmed', updated_at=? WHERE id=?",
                 (db.now(), did))
            return "confirmed"

        imgs = plan["imgs"]
        processed = plan["skipped"] + done
        records, embs = _load_cluster_input(did, name)

        if not records:
            db.x(
                "UPDATE dirs SET status='confirmed', image_total=?, image_processed=?, "
                "face_count=0, subject_cluster=NULL, vector_model=?, updated_at=? "
                "WHERE id=?",
                (len(imgs), processed, sig, db.now(), did),
            )
            export_sidecar(did)
            return "confirmed"

        ranked = _apply_clusters(did, records, embs)
        cluster = _match_owner_cluster(ranked, owner_ids)

        db.x(
            "UPDATE dirs SET status='confirmed', image_total=?, image_processed=?, "
            "face_count=?, subject_cluster=?, vector_model=?, updated_at=? WHERE id=?",
            (len(imgs), processed, len(records), cluster, sig, db.now(), did),
        )

        # 簇号可能变了，旧的代表向量缓存必须作废。
        # 留着会继续返回上一个候选算出的向量，而且这种错误完全静默。
        db.x("DELETE FROM dir_vectors WHERE dir_id=?", (did,))
        try:
            subject_vector(db.q1("SELECT * FROM dirs WHERE id=?", (did,)), refresh=True)
        except Exception as e:
            log(f"补图后重算代表向量失败 {name}: {e}")
        export_sidecar(did)

        if old_cluster is not None and cluster != old_cluster:
            log(f"{name}: 补 {done} 张新图，主人公簇 {old_cluster} → {cluster}")
        else:
            log(f"{name}: 补 {done} 张新图，主人公结论保留")
        return "confirmed"
    except Exception:
        # 任何异常都不能把已确认目录留在 scanning
        db.x("UPDATE dirs SET status='confirmed', updated_at=? WHERE id=?",
             (db.now(), did))
        raise


def _match_owner_cluster(ranked, owner_ids):
    """在重聚类结果里找回原主人公所在的簇，返回新的簇序号。

    重聚类会重新编号，排名序号已不能代表身份，只能靠脸来认。
    取与原主人公脸集合重叠最多的新簇：同一个人即使因新增照片
    被拆簇或并簇，多数旧脸仍会落在同一个簇里。
    """
    if not ranked:
        return None
    if not owner_ids:
        # 原本确认的就是"无人脸"。用户既然下过这个结论，
        # 补图也不该自动改写，保持没有主人公。
        return None

    best_rank = None
    best_hit = 0
    for rank, c in enumerate(ranked):
        hit = len({f["face_id"] for f in c["faces"]} & owner_ids)
        if hit > best_hit:
            best_hit = hit
            best_rank = rank

    if best_rank is None:
        # 一张旧脸都没匹配上（旧脸被清理过），退回排名第一的簇，
        # 总比把目录变成"没有主人公"更接近用户原意。
        return 0
    return best_rank


def _process_one_image(dir_id, ipath, existing_row):
    """处理单张图片：抽人脸、存特征、存小图与缩略图。"""
    st = os.stat(ipath)
    name = os.path.basename(ipath)
    stem = os.path.splitext(name)[0]
    safe = _safe_name(stem)[:60]

    img = face_engine.load_image(ipath)
    if img is None:
        if existing_row:
            db.x("UPDATE images SET status='error',updated_at=? WHERE id=?",
                 (db.now(), existing_row["id"]))
            return
        db.x(
            "INSERT OR REPLACE INTO images(dir_id,path,size,mtime,status,updated_at) "
            "VALUES(?,?,?,?,'error',?)",
            (dir_id, ipath, st.st_size, st.st_mtime, db.now()),
        )
        return

    # 缩略图：编码后直接进 blobs 表，不落盘。
    # 文件名仍保留在 images.thumb 里当 key，读取时统一加前缀。
    thumb_name = f"d{dir_id}_{st.st_size}_{safe}.jpg"
    thumb_data = face_engine.encode_thumb(img)
    thumb_value = None
    if thumb_data:
        blobs.put_many([(blobs.thumb_key(thumb_name), blobs.KIND_THUMB, thumb_data)])
        thumb_value = thumb_name

    faces = face_engine.detect_and_embed(img)
    # 本次推理所用识别模型的签名。必须逐条记到人脸上，
    # 否则切换模型后无法区分哪些向量属于哪套空间。
    sig = config.vector_sig()

    if existing_row:
        img_id = existing_row["id"]
        db.x("DELETE FROM faces WHERE image_id=?", (img_id,))
        db.x(
            "UPDATE images SET status=?, size=?, mtime=?, face_count=?, thumb=?, "
            "model=?, updated_at=? WHERE id=?",
            ("done" if faces else "noface", st.st_size, st.st_mtime,
             len(faces), thumb_value, sig, db.now(), img_id),
        )
    else:
        cur = db.x(
            "INSERT OR REPLACE INTO images(dir_id,path,size,mtime,status,face_count,"
            "thumb,model,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (dir_id, ipath, st.st_size, st.st_mtime,
             "done" if faces else "noface", len(faces),
             thumb_value, sig, db.now()),
        )
        img_id = cur.lastrowid

    if not faces:
        return

    rows = []
    blob_rows = []
    for idx, f in enumerate(faces):
        face_name = f"d{dir_id}_{img_id}_{idx}.jpg"
        data = face_engine.encode_face_image(f["face_img"])
        if not data:
            continue
        blob_rows.append((blobs.face_key(face_name), blobs.KIND_FACE, data))
        bb = f["bbox"]
        rows.append((
            dir_id, img_id, None,
            f"{bb[0]},{bb[1]},{bb[2]},{bb[3]}",
            f["det_score"], f["quality"], face_name,
            f["embed"].tobytes(), sig, db.now(),
        ))
    blobs.put_many(blob_rows)
    db.xmany(
        "INSERT INTO faces(dir_id,image_id,cluster_id,bbox,det_score,quality,"
        "face_file,embed,model,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        rows,
    )


def _safe_name(s):
    keep = []
    for ch in s:
        if ch.isalnum() or ch in "-_()（）":
            keep.append(ch)
        else:
            keep.append("_")
    return "".join(keep) or "x"


# ---------------------------------------------------------------- 主流程
def _collect_subdirs(roots):
    """汇总多个根目录下的一级子目录，返回 [(name, path, rel)]。

    rel 前面带上根目录名：多个根下很容易出现同名子目录（例如都有 "2024"），
    只用相对路径会让界面上出现两个无法区分的条目，也让筛选词命中不明。
    """
    out = []
    seen = set()
    for r in roots:
        base = os.path.basename(os.path.normpath(r)) or r
        for name, path in list_subdirs(r):
            key = os.path.normcase(path)
            if key in seen:      # 一个根套在另一个根里时可能重复
                continue
            seen.add(key)
            rel = os.path.join(base, os.path.relpath(path, r))
            out.append((name, path, rel))
    return out


def scan(roots, force=False, only_pending=True):
    """扫描一个或多个根目录下的所有一级子目录。

    Args:
        roots: 根目录，单个字符串或列表（如 ["E:\\\\phone\\\\person", "D:\\\\photos"]）
        force: 强制重算已确认/已拒绝目录（已确认目录会退回待确认）
        only_pending: True=只处理有新内容的目录（增量，默认）；
                      False=处理所有非拒绝目录
    """
    if isinstance(roots, str):
        roots = [roots]
    roots = [os.path.abspath(str(r).strip().strip('"')) for r in (roots or []) if str(r).strip()]
    if not roots:
        raise ValueError("未提供照片根目录")

    # 一次性校验全部目录，避免扫了一半才发现另一个盘不存在
    missing = [r for r in roots if not os.path.isdir(r)]
    if missing:
        raise ValueError("目录不存在: " + "、".join(missing))

    STATE.stop_flag.clear()
    with STATE.lock:
        STATE.running = True
        # 先标 loading：加载模型要十几秒，这段时间若显示"扫描中 0/0"
        # 会让人以为卡死了。前端据 phase 给出对应文案。
        STATE.phase = "loading"
        STATE.root = " ; ".join(roots)
        STATE.done_dirs = 0
        STATE.done_images = 0
        STATE.skipped_images = 0
        STATE.total_images = 0
        STATE.total_dirs = 0
        STATE.current_dir = ""
        STATE.started_at = time.time()
        STATE.finished_at = 0.0
        STATE._samples = []

    try:
        # 记下这批索引用的是哪组参数与哪个模型，界面据此判断是否需要重扫
        settings.mark_applied()

        # 已加载实例与当前配置可能不一致（改配置文件未重启、或切换后未重建）。
        # 不对齐就会用旧模型的网络算新模型的向量，结果静默错配。
        loaded = face_engine.loaded_signature()
        wanted = config.vector_sig()
        if loaded and loaded != wanted:
            log(f"已加载模型({loaded}) 与配置({wanted}) 不一致，重建实例…")
            face_engine.reset_model()

        log("预热人脸模型…")
        face_engine.warmup()

        subs = _collect_subdirs(roots)
        with STATE.lock:
            STATE.total_dirs = len(subs)
            STATE.phase = "counting"
        log(f"发现 {len(subs)} 个子目录（{len(roots)} 个根目录），开始统计待处理照片…")

        # ---- 预统计 ----
        # 先把所有目录扫一遍算出准确分母，再开始推理。
        # 若像以前那样边扫边累加分母，分母会一直变大，
        # 表现为进度条先冲到很高的百分比再往回退，完全不可信。
        sig = config.vector_sig()
        plans = []           # [(name, row, plan|None)]，None 表示整目录跳过
        total_pending = 0
        total_skipped = 0
        counting_aborted = False

        for name, path, rel in subs:
            if STATE.stop_flag.is_set():
                counting_aborted = True
                break
            row = ensure_dir_row(name, path, rel)

            if row["status"] == "rejected" and not force:
                plans.append((name, row, None))
                continue

            # 增量模式先扫盘比对，没有新内容的目录整目录跳过。
            #
            # 这里不能按状态一刀切跳过 ready/confirmed/empty：
            # 这三类目录此后都可能新增照片，一刀切会让新图永远进不了索引
            # （已确认目录尤其严重，等于再也补不进照片）。
            # 代价是每个目录都要走一遍 os.walk，比只看状态慢，
            # 但这是"能发现新图片"的必要成本。
            p = plan_dir(row, force=force, sig=sig)
            if only_pending and not force and not p["pending"]:
                plans.append((name, row, None))
                continue

            total_pending += len(p["pending"])
            total_skipped += p["skipped"]
            plans.append((name, row, p))

            with STATE.lock:
                STATE.message = f"统计中… 已发现 {total_pending} 张待处理"

        with STATE.lock:
            STATE.total_images = total_pending
            STATE.skipped_images = total_skipped
            STATE.phase = "scanning"
        if counting_aborted:
            log("统计被中断")
        else:
            log(f"待处理 {total_pending} 张照片，命中缓存跳过 {total_skipped} 张，开始建立索引…")

        for name, row, p in plans:
            if STATE.stop_flag.is_set():
                break

            if p is None:
                # 整目录跳过：已拒绝 / 已确认 / 空目录 / 增量模式下已就绪
                with STATE.lock:
                    STATE.done_dirs += 1
                continue

            try:
                process_dir(row, force=force, plan=p)
            except Exception as e:
                tb = traceback.format_exc(limit=3)
                log(f"目录处理失败 {name}: {e}")
                db.x("UPDATE dirs SET status='error', error=?, updated_at=? WHERE id=?",
                     (f"{e}\n{tb}"[:2000], db.now(), row["id"]))

            with STATE.lock:
                STATE.done_dirs += 1
                log(f"[{STATE.done_dirs}/{STATE.total_dirs}] {name} 完成")

        with STATE.lock:
            STATE.phase = "stopped" if STATE.stop_flag.is_set() else "done"
        log("扫描结束")
    except Exception as e:
        with STATE.lock:
            STATE.phase = "error"
        log(f"扫描异常: {e}")
        raise
    finally:
        with STATE.lock:
            STATE.running = False
            STATE.finished_at = time.time()


def start_scan_async(roots, force=False, only_pending=True):
    if STATE.running:
        return False
    t = threading.Thread(target=scan, args=(roots, force, only_pending), daemon=True)
    t.start()
    return True


def stop_scan():
    STATE.stop_flag.set()
    return True


# ---------------------------------------------------------------- 待确认队列
def pending_list(limit=None):
    """列出需要用户确认人物标识的目录（已产出候选但未确认）。"""
    rows = db.q(
        "SELECT * FROM dirs WHERE status='ready' ORDER BY rel ASC"
    )
    out = []
    for r in rows[:limit] if limit else rows:
        out.append(_build_candidate(r))
    return out


def _build_candidate(dir_row):
    """构造一个目录的候选人物列表（按可能性降序）。"""
    did = dir_row["id"]
    # 只取当前向量签名的人脸：旧模型的簇排名不代表当前模型下的相似关系，
    # 混进来会让封面与出现率失真。
    sig = config.vector_sig()
    faces = db.q(
        "SELECT id,image_id,cluster_id,face_file,quality,det_score,bbox "
        "FROM faces WHERE dir_id=? AND model=? AND cluster_id IS NOT NULL "
        "ORDER BY cluster_id ASC, quality DESC",
        (did, sig),
    )
    groups = {}
    for f in faces:
        groups.setdefault(f["cluster_id"], []).append(f)

    img_count = db.q1(
        "SELECT COUNT(*) AS c FROM images WHERE dir_id=? AND status IN ('done','noface')",
        (did,),
    )["c"] or 0

    all_cands = []
    for rank, recs in sorted(groups.items()):
        photo_ids = {r["image_id"] for r in recs}
        best = max(recs, key=lambda r: r["quality"] or 0)
        # 样张只取有实体文件的，避免前端拿到空路径
        samples = [r["face_file"] for r in recs if r["face_file"]]
        all_cands.append({
            "rank": rank,
            "photo_count": len(photo_ids),
            "face_count": len(recs),
            "ratio": round(len(photo_ids) / img_count, 4) if img_count else 0,
            "cover": best["face_file"],
            "quality": round(float(np.mean([r["quality"] or 0 for r in recs])), 3),
            "samples": samples[: config.CANDIDATE_SAMPLES],
            "sample_total": len(samples),
            "face_ids": [r["id"] for r in recs],
            "recommended": False,
        })

    # 按"出现在多少张照片"降序排列，再按质量分降序，与 cluster.rank_clusters 口径一致。
    #
    # 这里必须显式排序。此前是按 cluster_id 升序直接输出，而 cluster_id 只是
    # 聚类时簇被创建的顺序，与"谁更像该目录的主角"无关。结果是界面上的
    # 「最可能」标签实际标的是编号最小的簇，批量确认会因此大面积认错人。
    for c in all_cands:
        c["score"] = round(c["photo_count"] * (0.7 + 0.3 * min(1.0, c["quality"])), 4)
    all_cands.sort(key=lambda c: (-c["photo_count"], -c["score"]))

    # 候选裁剪：优先保留"出现在 >= MIN_CLUSTER_SIZE 张照片"的有效人物，
    # 有效人物不足时用单张脸的簇补齐，避免小目录无候选可选。
    valid = [c for c in all_cands if c["photo_count"] >= config.MIN_CLUSTER_SIZE]
    singles = [c for c in all_cands if c["photo_count"] < config.MIN_CLUSTER_SIZE]
    limit = config.MAX_CANDIDATES
    if len(valid) >= limit:
        shown = valid[:limit]
    else:
        shown = valid + singles[:limit - len(valid)]
    if shown:
        shown[0]["recommended"] = True

    return {
        "dir_id": did,
        "name": dir_row["name"],
        "rel": dir_row["rel"],
        "path": dir_row["path"],
        "image_total": dir_row["image_total"],
        "image_processed": dir_row["image_processed"],
        "face_count": dir_row["face_count"],
        "candidates": shown,
        "candidate_count": len(shown),
        "total_clusters": len(all_cands),
        "vector_sig": sig,
        # 该目录的索引是否由旧模型建立：True 表示需要重扫才有可信候选
        "vector_stale": (dir_row["vector_model"] or "") != sig,
    }


def dir_detail(dir_id):
    row = db.q1("SELECT * FROM dirs WHERE id=?", (dir_id,))
    if not row:
        return None
    data = _build_candidate(row)
    data["status"] = row["status"]
    data["subject_name"] = row["subject_name"]
    data["subject_cluster"] = row["subject_cluster"]
    # 该目录下所有照片缩略图
    imgs = db.q(
        "SELECT id,path,thumb,face_count,status FROM images WHERE dir_id=? "
        "ORDER BY id ASC", (dir_id,),
    )
    data["images"] = [
        {
            "id": i["id"],
            "name": os.path.basename(i["path"]),
            "thumb": i["thumb"],
            "face_count": i["face_count"],
            "status": i["status"],
        }
        for i in imgs
    ]
    return data


# ---------------------------------------------------------------- 人物代表向量
VECTOR_MODES = ("best", "mean", "weighted")

MODE_LABELS = {
    "best": "最高质量的脸",
    "mean": "全部平均",
    "weighted": "质量加权平均",
}


def _subject_mode():
    """取当前聚合方式。用 getattr 兜底，避免旧 config 缺该属性时崩。"""
    mode = getattr(config, "SUBJECT_VECTOR_MODE", "best")
    return mode if mode in VECTOR_MODES else "best"


def _load_embeds(dir_id, cluster_id, sig=None):
    """取出某簇内所有可用的人脸向量与质量分。

    必须按向量签名过滤：不同识别模型的 512 维向量空间不可比，
    混在一起平均会得到既不是 A 也不是 B 的、毫无意义的向量。
    """
    if sig is None:
        sig = config.vector_sig()
    rows = db.q(
        "SELECT embed, quality FROM faces "
        "WHERE dir_id=? AND cluster_id=? AND model=? AND embed IS NOT NULL",
        (dir_id, cluster_id, sig),
    )
    out = []
    for r in rows:
        try:
            v = np.frombuffer(r["embed"], dtype=np.float32)
        except (TypeError, ValueError):
            continue
        if v.size != 512:
            continue
        q = float(r["quality"] or 0.0)
        out.append((v, q))
    return out


def compute_subject_vector(dir_id, cluster_id, mode=None, sig=None):
    """按指定方式合成该目录的人物代表向量，返回 float32[512] 或 None。

    三种方式的差别只在"如何合并簇内多张脸的向量"：
      best     只取质量最高的一张，不做任何平均
      mean     等权算术平均
      weighted 以 quality 为权重的加权平均

    无论哪种都必须 L2 归一化：余弦相似度只在单位向量上才等于点积，
    未归一化的向量点积会被模长放大，导致相似度虚高。
    """
    if mode is None:
        mode = _subject_mode()
    if mode not in VECTOR_MODES:
        mode = "best"

    items = _load_embeds(dir_id, cluster_id, sig)
    if not items:
        return None

    if mode == "best":
        # 单脸：直接返回质量最高的那张，不做平均。
        # 这就是本项目此前的行为，保留为默认以保持结果可复现。
        best_v, _q = max(items, key=lambda t: t[1])
        v = np.asarray(best_v, dtype=np.float32)
    elif mode == "mean":
        v = np.mean(np.stack([it[0] for it in items]), axis=0)
    else:
        qs = np.asarray([it[1] for it in items], dtype=np.float32)
        # 质量分全为 0（异常数据）时退化为等权，否则权重全零会算出零向量
        if float(qs.sum()) <= 1e-8:
            v = np.mean(np.stack([it[0] for it in items]), axis=0)
        else:
            v = np.average(np.stack([it[0] for it in items]),
                           axis=0, weights=qs)

    v = np.asarray(v, dtype=np.float32)
    norm = float(np.linalg.norm(v))
    if norm <= 1e-8:
        # 方向完全抵消（几乎不会发生），返回 None 而不是零向量：
        # 零向量对任何输入的余弦相似度都是 0，会让检索静默失效。
        return None
    return v / norm


def subject_vector(dir_row, mode=None, refresh=False):
    """取该目录的人物代表向量，必要时重算并缓存。

    缓存键是 (dir_id)，命中条件除 dir_id 外还要求 mode 与 model 都与当前一致。
    这样用户切换聚合方式后，第一次读取就会自动用新方式重算并覆盖旧值，
    不需要额外的"重算全部"操作，也不需要重新推理图片。
    """
    if dir_row["subject_cluster"] is None:
        return None
    if mode is None:
        mode = _subject_mode()

    did = dir_row["id"]
    cid = dir_row["subject_cluster"]
    sig = config.vector_sig()

    if not refresh:
        row = db.q1(
            "SELECT cluster_id, mode, model, embed FROM dir_vectors WHERE dir_id=?",
            (did,),
        )
        # 必须同时校验 cluster_id：用户可能重新确认为另一个候选，
        # 若只看 mode/model，就会继续返回上一簇算出的向量，
        # 而这种错误完全静默——界面显示正常，向量却是别人的。
        if (row and row["cluster_id"] == cid
                and row["mode"] == mode and row["model"] == sig and row["embed"]):
            try:
                v = np.frombuffer(row["embed"], dtype=np.float32)
                if v.size == 512:
                    return v
            except (TypeError, ValueError):
                pass

    v = compute_subject_vector(did, cid, mode=mode, sig=sig)
    if v is None:
        return None

    n = len(_load_embeds(did, cid, sig))
    db.x(
        "INSERT OR REPLACE INTO dir_vectors"
        "(dir_id,cluster_id,mode,model,embed,face_count,updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (did, cid, mode, sig, v.tobytes(), n, db.now()),
    )
    return v


def subject_vector_info(dir_row):
    """给界面用的向量说明：当前方式、参与脸数、是否已缓存。"""
    if dir_row["subject_cluster"] is None:
        return {"mode": None, "mode_label": "未指定人物", "face_count": 0,
                "cached": False, "dim": 0}
    mode = _subject_mode()
    row = db.q1(
        "SELECT cluster_id, mode, model, face_count FROM dir_vectors WHERE dir_id=?",
        (dir_row["id"],),
    )
    sig = config.vector_sig()
    cached = bool(
        row and row["cluster_id"] == dir_row["subject_cluster"]
        and row["mode"] == mode and row["model"] == sig
    )
    # 未缓存时报实际可参与合成的脸数，而不是 0：
    # 用户问"这条向量用了多少张脸"，0 会让人误以为簇是空的。
    if cached:
        face_count = row["face_count"]
    else:
        face_count = len(_load_embeds(dir_row["id"], dir_row["subject_cluster"], sig))
    return {
        "mode": mode,
        "mode_label": MODE_LABELS.get(mode, mode),
        "face_count": face_count,
        "cached": cached,
        "dim": 512,
    }


def refresh_all_vectors():
    """按当前聚合方式重算所有已判定主人公的目录的代表向量。

    范围包含已确认与待确认目录：待确认目录的 subject_cluster 也是
    引擎自动判定的主角，导出旁路、日后跨目录检索都会用到它的向量。
    只算 confirmed 的话，用户切换方式后点重算会看到"0 个"，无从验证。

    严格说不是必需：读取时发现 mode 不匹配会自动重算。
    但一次性算完能让"切换是否生效"立刻可见。
    """
    rows = db.q("SELECT * FROM dirs WHERE subject_cluster IS NOT NULL")
    ok = 0
    failed = 0
    for r in rows:
        try:
            if subject_vector(r, refresh=True) is not None:
                ok += 1
            else:
                failed += 1
        except Exception as e:
            failed += 1
            log(f"重算向量失败 {r['name']}: {e}")
    mode = _subject_mode()
    return {"ok": True, "total": len(rows), "done": ok, "failed": failed,
            "mode": mode, "mode_label": MODE_LABELS.get(mode)}


# ---------------------------------------------------------------- 用户决策
def confirm_dir(dir_id, cluster_rank, subject_name=None, extra_face_ids=None):
    """确认某目录的人物标识。

    Args:
        dir_id: 目录 id
        cluster_rank: 选中的候选序号（对应 faces.cluster_id），-1 表示无人脸
        subject_name: 人物名，默认用文件夹名
        extra_face_ids: 额外合并进来的簇内人脸 id（跨簇合并）
    """
    row = db.q1("SELECT * FROM dirs WHERE id=?", (dir_id,))
    if not row:
        return None
    name = subject_name or row["name"]

    if cluster_rank is None or cluster_rank < 0:
        db.x(
            "UPDATE dirs SET status='confirmed', subject_cluster=NULL, "
            "subject_name=?, updated_at=? WHERE id=?",
            (name, db.now(), dir_id),
        )
        export_sidecar(dir_id)
        return {"ok": True, "subject_name": name, "cluster": None}

    # 主簇必须真实存在于本目录。无论是否合并都要校验：
    # 若指向一个没有脸的簇号，候选列表按 faces 分组算不出它，
    # 界面会显示"已确认"却看不到人物，等于把结论写进了空处。
    owns_main = db.q1(
        "SELECT COUNT(*) AS c FROM faces WHERE dir_id=? AND cluster_id=?",
        (dir_id, cluster_rank),
    )["c"] or 0
    if not owns_main:
        return {"ok": False, "error": "主候选不存在，请刷新后重试"}

    # 跨簇合并：把 extra_face_ids 对应的簇并入主簇
    if extra_face_ids:
        # 查询必须限定 dir_id：只按 id 查的话，若传入的 face_id 属于其他目录、
        # 而它的簇号又恰好等于本目录某个簇号，就会把本目录那一簇误并进来。
        # 前端只会传当前目录的 face_ids，但接口层不该依赖调用方守规矩。
        placeholders = ",".join("?" * len(extra_face_ids))
        rows = db.q(
            f"SELECT cluster_id FROM faces WHERE dir_id=? AND id IN ({placeholders})",
            (dir_id, *extra_face_ids),
        )
        ranks = {r["cluster_id"] for r in rows if r["cluster_id"] is not None}
        for rk in ranks:
            if rk != cluster_rank:
                db.x("UPDATE faces SET cluster_id=? WHERE dir_id=? AND cluster_id=?",
                     (cluster_rank, dir_id, rk))

    db.x(
        "UPDATE dirs SET status='confirmed', subject_cluster=?, subject_name=?, "
        "updated_at=? WHERE id=?",
        (cluster_rank, name, db.now(), dir_id),
    )
    new_row = db.q1("SELECT * FROM dirs WHERE id=?", (dir_id,))
    # 换簇后旧缓存必须作废。subject_vector 命中时也校验 cluster_id，
    # 这里主动删除是为了不留一条指向上一个候选的残留记录。
    db.x("DELETE FROM dir_vectors WHERE dir_id=?", (dir_id,))
    try:
        subject_vector(new_row, refresh=True)
    except Exception as e:
        log(f"确认后生成代表向量失败 {name}: {e}")
    export_sidecar(dir_id)
    return {"ok": True, "subject_name": name, "cluster": cluster_rank,
            "vector": subject_vector_info(new_row)}

def confirm_all_recommended():
    """把待确认目录一次性按首位候选确认。

    每位取该目录出现照片数最多的候选（即界面排第一、带「最可能」标签的那个），
    人物名直接用文件夹名，等价于用户对每个目录双击第一个候选。

    无人脸的目录跳过而不是顺手标记成"无人脸"：
    批量替用户下这个结论不合适，那些目录仍需要单独判断。

    单个目录出错只记录不中断，避免一个坏数据让整批回滚。
    """
    rows = db.q("SELECT * FROM dirs WHERE status='ready' ORDER BY rel ASC")
    total = len(rows)
    done = 0
    skipped = []
    failed = []

    for r in rows:
        try:
            cands = _build_candidate(r)["candidates"]
            if not cands:
                skipped.append(r["name"])
                continue
            confirm_dir(r["id"], cands[0]["rank"], r["name"])
            done += 1
        except Exception as e:
            failed.append({"name": r["name"], "error": str(e)})
            log(f"批量确认失败 {r['name']}: {e}")

    return {
        "ok": True,
        "total": total,
        "confirmed": done,
        "skipped": len(skipped),
        "skipped_names": skipped[:10],
        "failed": len(failed),
        "errors": failed[:5],
    }


def reject_dir(dir_id, reason=None):
    """用户拒绝为该目录建立索引，后续扫描永久跳过。"""
    db.x(
        "UPDATE dirs SET status='rejected', error=?, updated_at=? WHERE id=?",
        (reason or "user_rejected", db.now(), dir_id),
    )
    export_sidecar(dir_id)
    return {"ok": True}

def restore_dir(dir_id):
    """撤销拒绝，重新进入候选队列。

    必须同时清除照片目录下的旁路文件，否则下次扫描会
    从旁路恢复成"已拒绝"，撤销操作等于失效。
    """
    row = db.q1("SELECT path FROM dirs WHERE id=?", (dir_id,))
    db.x("UPDATE dirs SET status='ready', error=NULL, updated_at=? WHERE id=?",
         (db.now(), dir_id),)
    if row:
        sidecar.clear_meta(row["path"])
    return {"ok": True}


def rename_subject(dir_id, name):
    db.x("UPDATE dirs SET subject_name=?, updated_at=? WHERE id=?",
         (name, db.now(), dir_id))
    # 已确认的目录改名后，旁路副本要跟着更新，避免两边不一致
    export_sidecar(dir_id)
    return {"ok": True}


# ---------------------------------------------------------------- 统计
def stats(root=None):
    def _c(sql, args=()):
        r = db.q1(sql, args)
        return r["c"] if r else 0

    where, args = "", ()
    if root:
        where = " WHERE path LIKE ?"
        args = (os.path.abspath(root) + os.sep + "%",)

    return {
        "dirs_total": _c("SELECT COUNT(*) AS c FROM dirs" + where, args),
        "dirs_confirmed": _c(
            "SELECT COUNT(*) AS c FROM dirs WHERE status='confirmed'" if not root
            else "SELECT COUNT(*) AS c FROM dirs WHERE status='confirmed' AND path LIKE ?",
            args),
        "dirs_pending": _c(
            "SELECT COUNT(*) AS c FROM dirs WHERE status='ready'" if not root
            else "SELECT COUNT(*) AS c FROM dirs WHERE status='ready' AND path LIKE ?",
            args),
        "dirs_rejected": _c(
            "SELECT COUNT(*) AS c FROM dirs WHERE status='rejected'" if not root
            else "SELECT COUNT(*) AS c FROM dirs WHERE status='rejected' AND path LIKE ?",
            args),
        "dirs_empty": _c(
            "SELECT COUNT(*) AS c FROM dirs WHERE status='empty'" if not root
            else "SELECT COUNT(*) AS c FROM dirs WHERE status='empty' AND path LIKE ?",
            args),
        "images": _c("SELECT COUNT(*) AS c FROM images"),
        "faces": _c("SELECT COUNT(*) AS c FROM faces"),
        "state": STATE.snapshot(),
    }
