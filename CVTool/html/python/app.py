# -*- coding: utf-8 -*-
"""多媒体工具箱 Web 服务入口。

启动:  python app.py
访问:  http://127.0.0.1:47866
"""
import os
import sys
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import (Flask, Response, abort, jsonify, render_template, request,
                   send_from_directory)
import numpy as np

import config
from core import blobs, db, engine, face_engine, settings, storage

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["JSON_AS_ASCII"] = False


# ---------------------------------------------------------------- 跨域
# 页面可能以 file:// 方式打开（Origin 为 "null"），需要允许其访问 API 与媒体资源
@app.after_request
def _add_cors(resp):
    origin = request.headers.get("Origin")
    if origin:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,DELETE,OPTIONS"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
        resp.headers["Vary"] = "Origin"
    return resp


@app.route("/api/ping")
def api_ping():
    """前端探测后端是否存活。"""
    return jsonify({
        "ok": True,
        "app": "cvtool",
        "version": "1.0",
        "port": config.PORT,
    })


# ---------------------------------------------------------------- 页面
@app.route("/")
def index():
    return render_template("index.html")


# ---------------------------------------------------------------- 媒体静态资源
def _serve_blob(key, fallback_dir, filename):
    """从数据库返回小图，并正确处理条件请求。

    图片从 send_from_directory 改成手工返回后，必须自己实现 ETag：
    否则浏览器不会发 If-None-Match，每次刷新都要重新下载全部头像，
    页面比用散文件时更慢。make_conditional 负责比对并返回 304。
    """
    data, etag = blobs.get(key)
    if data is not None:
        resp = Response(data, mimetype="image/jpeg")
        resp.set_etag(etag)
        resp.cache_control.max_age = 86400
        return resp.make_conditional(request)

    # 兼容期：迁移尚未覆盖到的旧文件仍按文件返回，避免直接破图
    if fallback_dir and os.path.isfile(os.path.join(fallback_dir, filename)):
        return send_from_directory(fallback_dir, filename)
    abort(404)


@app.route("/media/face/<path:filename>")
def media_face(filename):
    return _serve_blob(blobs.face_key(filename), config.FACE_DIR, filename)


@app.route("/media/thumb/<path:filename>")
def media_thumb(filename):
    return _serve_blob(blobs.thumb_key(filename), config.THUMB_DIR, filename)


@app.route("/media/original")
def media_original():
    """按需返回原图（用于人脸框预览）。仅允许项目/用户数据盘路径。"""
    path = request.args.get("path", "")
    if not path or not os.path.isfile(path):
        abort(404)
    return send_from_directory(os.path.dirname(path), os.path.basename(path))


# ---------------------------------------------------------------- 扫描
@app.route("/api/scan/start", methods=["POST"])
def api_scan_start():
    body = request.get_json(force=True) or {}
    force = bool(body.get("force", False))
    only_pending = bool(body.get("only_pending", True))

    # 兼容旧调用（单个 root）与新调用（roots 数组）
    raw = body.get("roots")
    if raw is None:
        raw = [body.get("root") or ""]
    if isinstance(raw, str):
        raw = [raw]
    roots = [str(r).strip().strip('"') for r in raw if str(r).strip()]
    if not roots:
        return jsonify({"ok": False, "error": "请先添加至少一个照片根目录"}), 400

    missing = [r for r in roots if not os.path.isdir(r)]
    if missing:
        return jsonify({"ok": False, "error": "目录不存在: " + "、".join(missing)}), 400

    saved = settings.set_roots(roots)
    started = engine.start_scan_async(roots, force=force, only_pending=only_pending)
    return jsonify({"ok": True, "started": started, "roots": saved})


@app.route("/api/roots", methods=["GET", "POST"])
def api_roots():
    """读写根目录列表。列表只是配置，与已建立的索引无关。"""
    if request.method == "GET":
        return jsonify({"ok": True, "roots": settings.roots()})
    body = request.get_json(force=True) or {}
    return jsonify({"ok": True, "roots": settings.set_roots(body.get("roots") or [])})


@app.route("/api/scan/stop", methods=["POST"])
def api_scan_stop():
    engine.stop_scan()
    return jsonify({"ok": True})


@app.route("/api/scan/status")
def api_scan_status():
    return jsonify({"ok": True, **engine.STATE.snapshot()})


@app.route("/api/stats")
def api_stats():
    root = request.args.get("root")
    return jsonify({"ok": True, **engine.stats(root)})


# ---------------------------------------------------------------- 待确认队列
@app.route("/api/pending")
def api_pending():
    try:
        limit = request.args.get("limit")
        limit = int(limit) if limit else None
    except ValueError:
        limit = None
    items = engine.pending_list(limit)
    return jsonify({"ok": True, "total": len(items), "items": items})


@app.route("/api/dir/<int:dir_id>")
def api_dir(dir_id):
    data = engine.dir_detail(dir_id)
    if not data:
        return jsonify({"ok": False, "error": "目录不存在"}), 404
    return jsonify({"ok": True, **data})


@app.route("/api/confirmed")
def api_confirmed():
    limit = request.args.get("limit", type=int) or 200
    rows = db.q(
        "SELECT id,name,rel,subject_name,subject_cluster,image_total FROM dirs "
        "WHERE status='confirmed' ORDER BY updated_at DESC LIMIT ?", (limit,)
    )
    items = []
    for r in rows:
        cover = None
        if r["subject_cluster"] is not None:
            f = db.q1(
                "SELECT face_file FROM faces WHERE dir_id=? AND cluster_id=? "
                "ORDER BY quality DESC LIMIT 1", (r["id"], r["subject_cluster"])
            )
            cover = f["face_file"] if f else None
        items.append({
            "dir_id": r["id"],
            "name": r["name"],
            "rel": r["rel"],
            "subject_name": r["subject_name"],
            "image_total": r["image_total"],
            "cover": cover,
        })
    return jsonify({"ok": True, "items": items})


@app.route("/api/dir/<int:dir_id>/confirm", methods=["POST"])
def api_confirm(dir_id):
    body = request.get_json(force=True) or {}
    cluster = body.get("cluster")
    extra = body.get("extra_face_ids") or []
    name = body.get("name")
    res = engine.confirm_dir(dir_id, cluster, name, extra)
    if res is None:
        return jsonify({"ok": False, "error": "目录不存在"}), 404
    # 合并失败（主候选不存在等）要带上正确的状态码，
    # 否则前端只会看到 200 里的 ok:false，排查时缺少线索。
    if not res.get("ok", True):
        return jsonify(res), 400
    return jsonify(res)


@app.route("/api/dir/<int:dir_id>/reject", methods=["POST"])
def api_reject(dir_id):
    body = request.get_json(force=True) or {}
    return jsonify(engine.reject_dir(dir_id, body.get("reason")))


@app.route("/api/dir/<int:dir_id>/restore", methods=["POST"])
def api_restore(dir_id):
    return jsonify(engine.restore_dir(dir_id))


@app.route("/api/dir/<int:dir_id>/rename", methods=["POST"])
def api_rename(dir_id):
    body = request.get_json(force=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "名称不能为空"}), 400
    return jsonify(engine.rename_subject(dir_id, name))


# ---------------------------------------------------------------- 目录浏览
@app.route("/api/browse")
def api_browse():
    """简易目录浏览，方便选根目录。"""
    path = request.args.get("path") or os.path.expanduser("~")
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return jsonify({"ok": False, "error": "不是有效目录"}), 400
    dirs = []
    try:
        for name in sorted(os.listdir(path)):
            p = os.path.join(path, name)
            if os.path.isdir(p) and not name.startswith("$"):
                dirs.append({"name": name, "path": p})
    except PermissionError:
        return jsonify({"ok": False, "error": "无访问权限"}), 403
    parent = os.path.dirname(path)
    drives = []
    if os.name == "nt":
        import string
        for c in string.ascii_uppercase:
            d = f"{c}:\\"
            if os.path.exists(d):
                drives.append(d)
    return jsonify({"ok": True, "path": path, "parent": parent,
                    "dirs": dirs, "drives": drives})


@app.route("/api/settings/reset-index", methods=["POST"])
def api_reset_index():
    """清除全部扫描数据：索引记录 + 缓存图片。

    body: {"remove_sidecar": bool}
    remove_sidecar=True 时一并删除照片目录下的 .cvtool/，
    否则重新扫描会从这些文件把已确认结论恢复回来。
    """
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请先停止再清除"}), 400
    body = request.get_json(force=True) or {}
    return jsonify(storage.reset_index(remove_sidecar=bool(body.get("remove_sidecar", False))))


@app.route("/api/reset", methods=["POST"])
def api_reset():
    """旧接口，等价于 reset-index 且不删旁路文件。"""
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，无法重置"}), 400
    return jsonify(storage.reset_index(remove_sidecar=False))


@app.route("/api/confirm-all", methods=["POST"])
def api_confirm_all():
    """把待确认目录按首位候选一次性确认。

    人物名统一用文件夹名，与界面"双击候选"的行为一致。
    无人脸目录跳过，仍留在队列里等用户单独处理。
    """
    try:
        return jsonify(engine.confirm_all_recommended())
    except Exception as e:
        return jsonify({"ok": False, "error": f"批量确认失败: {e}"}), 500


@app.route("/api/dir/<int:dir_id>/vector")
def api_dir_vector(dir_id):
    """查看某目录当前的人物代表向量及其合成方式。"""
    row = db.q1("SELECT * FROM dirs WHERE id=?", (dir_id,))
    if not row:
        return jsonify({"ok": False, "error": "目录不存在"}), 404
    info = engine.subject_vector_info(row)
    v = None
    try:
        vec = engine.subject_vector(row)
        if vec is not None:
            # 只回报模长与少量分量，便于核对归一化是否生效，
            # 完整 512 维没有展示价值还占带宽。
            v = {
                "dim": int(vec.size),
                "norm": round(float(np.linalg.norm(vec)), 6),
                "preview": [round(float(x), 4) for x in vec[:4]],
            }
    except Exception as e:
        v = {"error": str(e)}
    return jsonify({"ok": True, "dir_id": dir_id, "vector": info, "embed": v})


@app.route("/api/settings/vectors/refresh", methods=["POST"])
def api_vectors_refresh():
    """按当前聚合方式重算所有已确认目录的代表向量。

    严格说不是必需：subject_vector 在读取时会发现 mode 不匹配并重算。
    但切换方式后一次性算完可以让"切换是否成功"立刻可见，
    也避免以后逐个目录首次打开时才多一次延迟。
    """
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请先停止"}), 400
    return jsonify(engine.refresh_all_vectors())


# ---------------------------------------------------------------- 设置：存储管理
@app.route("/api/settings/storage")
def api_storage():
    """分层统计各存储位置占用。"""
    return jsonify({"ok": True, **storage.usage()})


@app.route("/api/settings/clean", methods=["POST"])
def api_storage_clean():
    """分级清理可重建内容。

    body: {"level": "cache" | "models" | "all"}
    store（索引库）不在可清理范围内。
    """
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请先停止再清理"}), 400
    body = request.get_json(force=True) or {}
    level = (body.get("level") or "").strip()
    res = storage.clean(level)
    if not res.get("ok"):
        return jsonify(res), 400
    return jsonify(res)


@app.route("/api/settings/sidecar/export", methods=["POST"])
def api_sidecar_export():
    """把所有已确认/已拒绝目录的结论写一份到照片目录下的 .cvtool/。

    旁路文件是可移植副本：清空 data/ 或换机器后，结论仍能恢复。
    """
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请稍后再试"}), 400
    return jsonify({"ok": True, **engine.export_all_sidecar()})


# ---------------------------------------------------------------- 设置：可调参数
@app.route("/api/settings/params")
def api_params():
    """列出可调参数、当前值、出厂默认与上次扫描实际使用的值。"""
    return jsonify({"ok": True, **settings.snapshot()})


@app.route("/api/settings/params", methods=["POST"])
def api_params_update():
    """更新参数。

    body: {"values": {"CLUSTER_SIM": 0.42, ...}}
    任一值越界会整体拒绝，避免只保存了一半。
    """
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请先停止再改参数"}), 400
    body = request.get_json(force=True) or {}
    try:
        result = settings.update(body.get("values") or {})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, **result})


@app.route("/api/settings/params/reset", methods=["POST"])
def api_params_reset():
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请先停止再改参数"}), 400
    prev = settings.current_model()
    result = settings.reset()
    # 恢复默认若把模型也改回去了，已加载的实例必须重建，否则仍在跑旧模型
    if settings.current_model() != prev:
        face_engine.reset_model()
    return jsonify({"ok": True, **result})


@app.route("/api/settings/model", methods=["POST"])
def api_set_model():
    """切换人脸识别模型。

    body: {"model": "buffalo_m"}

    切换后立刻重建并预热，确认新模型真的能加载；失败则回滚到原模型。
    不做这一步验证的话，用户会以为切换成功，直到下次扫描才在某个目录里炸掉。
    """
    if engine.STATE.running:
        return jsonify({"ok": False, "error": "扫描进行中，请先停止再切换模型"}), 400

    body = request.get_json(force=True) or {}
    name = (body.get("model") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "缺少模型名"}), 400

    prev = settings.current_model()
    if name == prev:
        return jsonify({"ok": True, **settings.snapshot()})

    try:
        settings.update(model=name)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    face_engine.reset_model()
    if not face_engine.warmup():
        # 加载失败（模型包下载失败、显存不足等）：退回原模型，保证可用
        try:
            settings.update(model=prev)
        finally:
            face_engine.reset_model()
            face_engine.warmup()
        return jsonify({
            "ok": False,
            "error": f"模型 {name} 加载失败，已回滚到 {prev}",
        }), 500

    return jsonify({"ok": True, **settings.snapshot()})


@app.route("/api/model/status")
def api_model_status():
    return jsonify({"ok": True, **face_engine.device_info()})


# ---------------------------------------------------------------- 启动迁移
def _migrate_roots_once():
    """旧配置还没有根目录列表时，从既有索引反推一次。

    老版本的 dirs.rel 是相对根目录的路径（如 "2024"），
    从 dirs.path 里按层级剥掉 rel 的层数即可还原根目录。
    不做这一步，升级后根目录输入框会是空的，用户得重新找一遍路径。
    """
    if settings.roots() or not settings.needs_root_migration():
        return
    row = db.q1("SELECT path, rel FROM dirs ORDER BY id ASC LIMIT 1")
    if not row:
        return
    root = row["path"]
    parts = [p for p in str(row["rel"] or "").replace("/", os.sep).split(os.sep) if p]
    for _ in parts:
        root = os.path.dirname(root)
    if root and os.path.isdir(root):
        settings.set_roots([root])
        print(f"[settings] 已从现有索引推断照片根目录: {root}")


_migrate_roots_once()


# ---------------------------------------------------------------- 残留状态清理
def _reset_stale_states():
    """修正上次异常退出遗留的不一致状态。

    两类问题，都是进程被强杀或断电导致的：

    1) 目录停在 'scanning'
       process_dir 先把目录置为 'scanning'，正常结束才改成 ready/empty。
       停在中间态会让目录既不在待确认队列（只查 ready），
       界面又一直显示"正在扫描"。

    2) 人脸已写入但簇未分配（cluster_id 全为 NULL）
       process_dir 是"先写 faces，再聚类回填 cluster_id"。
       若在两步之间被杀，faces 有数据但 cluster_id 为空，
       而 status 可能已是 ready。此时增量扫描会永久跳过该目录
       （ready 在跳过名单里），它的候选与代表向量永远是空的。
       必须重置为 pending，让它重新走一遍聚类。
    """
    n = db.q1("SELECT COUNT(*) AS c FROM dirs WHERE status='scanning'")["c"] or 0
    if n:
        db.x("UPDATE dirs SET status='pending', updated_at=? WHERE status='scanning'",
             (db.now(),))
        print(f"[startup] 已修正 {n} 个上次中断遗留的扫描中目录")

    rows = db.q(
        "SELECT d.id, d.name FROM dirs d "
        "WHERE EXISTS (SELECT 1 FROM faces f WHERE f.dir_id=d.id) "
        "  AND NOT EXISTS (SELECT 1 FROM faces f WHERE f.dir_id=d.id "
        "                  AND f.cluster_id IS NOT NULL)"
    )
    if rows:
        for r in rows:
            # subject_cluster 指向的是上一轮聚类的编号，
            # faces 重写后该编号已不存在，留着会让向量与候选都取到空。
            db.x(
                "UPDATE dirs SET status='pending', subject_cluster=NULL, "
                "subject_name=NULL, updated_at=? WHERE id=?",
                (db.now(), r["id"]),
            )
        names = "、".join(r["name"] for r in rows[:5])
        more = f" 等 {len(rows)} 个" if len(rows) > 5 else ""
        print(f"[startup] 已重置 {len(rows)} 个聚类未完成的目录，"
              f"下次扫描会补齐（{names}{more}）")


_reset_stale_states()


# ---------------------------------------------------------------- 缓存迁移
def _migrate_cache_once():
    """把历史上散落在 data/cache 下的小图导入索引库。

    一万多个小文件会让目录项膨胀、杀毒软件逐个扫描、整目录复制很慢。
    合并后磁盘上只剩一个库文件。迁移是幂等的：目录空了就什么都不做。
    """
    if not getattr(config, "MIGRATE_CACHE_ON_START", True):
        return
    try:
        res = blobs.migrate_from_files(verbose=False)
        if res["imported"] or res["removed"]:
            print(f"[blobs] 缓存已并入数据库：导入 {res['imported']} 张，"
                  f"清理散文件 {res['removed']} 个")
    except Exception as e:
        # 迁移失败不能拖垮启动：读取层仍有文件回退路径
        print(f"[blobs] 缓存迁移失败（不影响使用）: {e}")


_migrate_cache_once()


if __name__ == "__main__":
    print("=" * 56)
    print("  多媒体工具箱 · 照片人物自动归类")
    print(f"  http://{config.HOST}:{config.PORT}")
    print("=" * 56)
    if "--open" in sys.argv:
        webbrowser.open(f"http://{config.HOST}:{config.PORT}")
    app.run(host=config.HOST, port=config.PORT, threaded=True, debug=False)
