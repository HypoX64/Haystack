# -*- coding: utf-8 -*-
"""SQLite 持久层。所有索引状态都落库，支持增量扫描与断点续跑。"""
import os
import sqlite3
import threading
import time

import config

_lock = threading.RLock()
_conn = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS dirs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    path          TEXT UNIQUE NOT NULL,   -- 文件夹绝对路径
    name          TEXT NOT NULL,          -- 文件夹名
    rel           TEXT NOT NULL,          -- 相对根目录路径
    status        TEXT NOT NULL DEFAULT 'pending',
                  -- pending 待扫描 / scanning 扫描中 / ready 已产出候选
                  -- confirmed 已确认 / rejected 用户拒绝 / empty 无图片 / error 出错
    image_total   INTEGER DEFAULT 0,      -- 实际图片数
    image_processed INTEGER DEFAULT 0,    -- 已处理图片数
    face_count    INTEGER DEFAULT 0,      -- 检出人脸数
    subject_cluster INTEGER,              -- 该文件夹的人物簇 id
    subject_name  TEXT,                   -- 人物标识名（确认时写入）
    vector_model  TEXT,                   -- 该目录索引所用的向量签名
    updated_at    REAL DEFAULT 0,
    error         TEXT
);

CREATE TABLE IF NOT EXISTS images (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    dir_id        INTEGER NOT NULL,
    path          TEXT UNIQUE NOT NULL,
    size          INTEGER,
    mtime         REAL,
    status        TEXT DEFAULT 'pending',  -- pending / done / noface / error
    face_count    INTEGER DEFAULT 0,
    thumb         TEXT,
    model         TEXT,                   -- 处理这张图时使用的向量签名
    updated_at    REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_images_dir ON images(dir_id);

CREATE TABLE IF NOT EXISTS faces (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    dir_id        INTEGER NOT NULL,
    image_id      INTEGER NOT NULL,
    cluster_id    INTEGER,
    bbox          TEXT,                  -- x1,y1,x2,y2
    det_score     REAL,
    quality       REAL,                  -- 清晰度/尺寸综合质量分
    face_file     TEXT,                  -- 人脸小图文件名
    embed         BLOB,                  -- float32 * 512
    model         TEXT,                  -- 该向量的签名，跨模型绝不可混算
    updated_at    REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_faces_dir ON faces(dir_id);
CREATE INDEX IF NOT EXISTS idx_faces_cluster ON faces(cluster_id);
CREATE INDEX IF NOT EXISTS idx_faces_image ON faces(image_id);

-- 缩略图与人脸小图。
--
-- 为什么不直接放 images.thumb_data / faces.face_data 两列：
-- SQLite 按行存储，若把 BLOB 放主表，任何 SELECT * 都会把几 MB 图片
-- 一起读出（即使只想要 face_file 这个字符串）。独立表把大字段隔离，
-- 主表索引与联表查询完全不受影响。
--
-- 为什么不继续用散文件：
-- 一万多个 5~30KB 的小文件会让目录项膨胀、杀毒软件逐个扫描、
-- 备份与复制变慢。合并进一个库后只有 1 个文件。
CREATE TABLE IF NOT EXISTS blobs (
    key           TEXT PRIMARY KEY,      -- face:<文件名> / thumb:<文件名>
    kind          TEXT NOT NULL,         -- face / thumb
    data          BLOB NOT NULL,
    size          INTEGER DEFAULT 0,
    updated_at    REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_blobs_kind ON blobs(kind);

-- 每个已确认目录的「人物代表向量」。
--
-- 为什么不直接加列到 dirs：
-- dirs 表在多处用 SELECT * 读取（候选列表、详情、统计），
-- 加一个 2048 字节的 BLOB 进去会让这些查询无谓地搬运数据。
-- 独立成表后，只有真正需要向量的地方才碰它。
--
-- mode 记录这条向量是用哪种聚合方式算出来的。
-- 用户切换聚合方式后，读到 mode 与当前配置不一致就重算，
-- 因此不需要额外的"重算全部"操作，也不需要重新推理。
CREATE TABLE IF NOT EXISTS dir_vectors (
    dir_id        INTEGER PRIMARY KEY,   -- 一个目录一条
    cluster_id    INTEGER,               -- 算这条向量时用的簇
    mode          TEXT,                  -- best / mean / weighted
    model         TEXT,                  -- 向量签名，跨模型不可比
    embed         BLOB NOT NULL,         -- float32 * 512，已 L2 归一化
    face_count    INTEGER DEFAULT 0,     -- 参与合成的脸数
    updated_at    REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_dirvec_model ON dir_vectors(model);
"""


def _migrate_columns(conn):
    """为旧库补齐新增列。

    存量向量都是 buffalo_l 的识别模型 w600k_r50 算出来的，
    因此回填为该签名——这是唯一正确的历史归属，不能留空，
    否则这些向量会被当成"未知模型"而无法参与聚类。
    """
    legacy = config.vector_sig("buffalo_l")
    targets = [
        ("faces", "model"),
        ("images", "model"),
        ("dirs", "vector_model"),
    ]
    for table, col in targets:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col in cols:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
        conn.execute(f"UPDATE {table} SET {col}=?", (legacy,))
    # 极少数情况下列已存在但值为空（例如中途升级失败），一并回填
    for table, col in targets:
        conn.execute(f"UPDATE {table} SET {col}=? WHERE {col} IS NULL", (legacy,))


def get_conn():
    global _conn
    with _lock:
        if _conn is None:
            _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, timeout=30)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA synchronous=NORMAL")
            _conn.executescript(SCHEMA)
            _migrate_columns(_conn)
            _conn.commit()
        return _conn


def q(sql, args=()):
    with _lock:
        return get_conn().execute(sql, args).fetchall()


def q1(sql, args=()):
    with _lock:
        return get_conn().execute(sql, args).fetchone()


def x(sql, args=()):
    with _lock:
        c = get_conn()
        cur = c.execute(sql, args)
        c.commit()
        return cur


def xmany(sql, seq):
    if not seq:
        return
    with _lock:
        c = get_conn()
        c.executemany(sql, seq)
        c.commit()


def now():
    return time.time()


def reset():
    """清空所有索引数据（保留表结构）。"""
    with _lock:
        c = get_conn()
        for t in ("faces", "images", "dirs", "blobs", "dir_vectors"):
            c.execute(f"DELETE FROM {t}")
        c.commit()
