# -*- coding: utf-8 -*-
"""全局配置。所有路径均基于本文件所在目录，保证可移植。

存储按"能否重建"分三层，职责互不混淆：

  data/store/   权威数据。索引库、确认结果、512 维人脸向量。
                不可自动清理——删掉就无法重建，只能重跑全部推理。

  data/cache/   可重建的中间产物。缩略图、人脸小图。
                可安全删除；重新扫描会按需重建。

  data/models/  人脸模型。可删除，下次启动自动重新下载。
                注：insightface 2.1 把下载根目录硬编码为 ~/.insightface，
                环境变量 INSIGHTFACE_HOME 不生效，故真实位置见 MODEL_REAL_DIR。
"""
import os
import shutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

# ---------- 权威数据 ----------
STORE_DIR = os.path.join(DATA_DIR, "store")
DB_PATH = os.path.join(STORE_DIR, "cvtool.db")

# ---------- 可重建缓存 ----------
CACHE_DIR = os.path.join(DATA_DIR, "cache")
FACE_DIR = os.path.join(CACHE_DIR, "faces")        # 裁出的人脸小图
THUMB_DIR = os.path.join(CACHE_DIR, "thumbs")      # 照片缩略图

# ---------- 模型 ----------
MODEL_DIR = os.path.join(DATA_DIR, "models")
# insightface 实际使用的模型根目录（用户主目录，硬编码行为）
INSIGHTFACE_HOME = os.path.join(os.path.expanduser("~"), ".insightface")
MODEL_REAL_DIR = os.path.join(INSIGHTFACE_HOME, "models")


def _migrate_legacy():
    """把旧版散落在 data/ 根下的文件迁到分层目录，保证存量索引不丢。

    只在"源存在且目标不存在"时移动，绝不覆盖已有文件。
    """
    plan = [
        ("cvtool.db", DB_PATH),
        ("cvtool.db-wal", DB_PATH + "-wal"),
        ("cvtool.db-shm", DB_PATH + "-shm"),
        ("faces", FACE_DIR),
        ("thumbs", THUMB_DIR),
    ]
    moved = []
    for name, dst in plan:
        src = os.path.join(DATA_DIR, name)
        if not os.path.exists(src) or os.path.exists(dst):
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            moved.append(name)
        except OSError as e:
            print(f"[config] 迁移 {src} -> {dst} 失败: {e}")
    if moved:
        print(f"[config] 已迁移旧数据到分层目录: {', '.join(moved)}")


# 先建父目录，再迁移（此时叶子目录尚未创建，exists 判断才准确），
# 迁移完成后再补齐叶子目录。
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(STORE_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)

_migrate_legacy()

for _d in (FACE_DIR, THUMB_DIR, MODEL_DIR):
    os.makedirs(_d, exist_ok=True)


# ---------- 支持的媒体类型 ----------
IMAGE_EXTS = {
    ".jpg", ".jpeg", ".jfif", ".png", ".webp", ".bmp",
    ".gif", ".tif", ".tiff", ".heic", ".heif",
}

# ---------- 人脸模型 ----------
MODEL_NAME = "buffalo_l"   # [可调] 当前使用的模型包，由设置页切换

# 可选模型包。
#
# 关键概念：决定 512 维向量空间的是「识别模型」(rec)，不是包名。
# 两个包只要用同一个识别模型，算出的向量就可以直接比较。
# 本项目把向量归属记在 faces.model 里，存的是识别模型名（即 vec_sig），
# 而不是包名——这样 buffalo_l 与 buffalo_m 之间切换无需重扫。
#
# buffalo_l / buffalo_m 都用 w600k_r50，向量互通；
# buffalo_s 用 w600k_mbf、antelopev2 用 glintr100，向量与前者互不可比。
# 一旦切到不兼容模型，旧向量必须全部作废重算，否则余弦相似度毫无意义。
AVAILABLE_MODELS = {
    "buffalo_l": {
        "label": "Buffalo-L",
        "rec": "w600k_r50",
        "det": "det_10g",
        "size_mb": 326,
        "quality": 91.25,
        "asian": 74.96,
        "desc": "精度最高，默认选择。检测器 10GF，识别 ResNet50@WebFace600K",
        "recommend": True,
    },
    "buffalo_m": {
        "label": "Buffalo-M",
        "rec": "w600k_r50",
        "det": "det_2.5g",
        "size_mb": 313,
        "quality": 91.25,
        "asian": 74.96,
        "desc": "识别模型与 L 完全相同，检测器降到 2.5GF，速度更快且可直接复用已有向量",
        "recommend": False,
    },
    "buffalo_s": {
        "label": "Buffalo-S",
        "rec": "w600k_mbf",
        "det": "det_500m",
        "size_mb": 159,
        "quality": 71.87,
        "asian": 51.03,
        "desc": "轻量快速，但精度明显下降，亚洲人脸表现最弱，已有向量需全部重算",
        "recommend": False,
    },
    "antelopev2": {
        "label": "AntelopeV2",
        "rec": "glintr100",
        "det": "scrfd_10g",
        "size_mb": 407,
        "quality": 90.66,
        "asian": 72.53,
        "desc": "R100 识别模型，训练集不同，向量与 buffalo 系列完全不可比",
        "recommend": False,
    },
}


def vector_sig(model_name=None):
    """返回模型对应的向量签名（识别模型名）。

    这是判断两组向量能否放在一起比较的唯一依据。
    """
    name = model_name or MODEL_NAME
    item = AVAILABLE_MODELS.get(name)
    if not item:
        return "w600k_r50"
    return item["rec"]


# ---------- 人脸检测与裁图 ----------
DET_SIZE = (640, 640)
DET_THRESH = 0.5          # 检测置信度阈值
MIN_FACE_PX = 40          # 人脸短边小于该值丢弃
FACE_SAVE_PX = 160        # 人脸小图存盘尺寸
THUMB_PX = 320            # 缩略图长边

# ---------- 聚类参数 ----------
# 标注 [可调] 的项开放到设置页，由 core/settings.py 在启动时覆盖。
# 注意：这些值可被运行时修改，因此任何函数都不能把它们写进默认参数
# （def f(x=config.XXX) 会在定义时固化，导致界面修改不生效）。
#
# w600k_r50 余弦相似度实测：同人 0.5~0.85，不同人 < 0.3
# 实测 p95≈0.51，0.35~0.45 效果接近；取 0.40 平衡召回与错并
CLUSTER_SIM = 0.40        # [可调] 聚类连通阈值
MIN_CLUSTER_SIZE = 2      # [可调] 小于该规模的人脸簇视为噪声（不参与主角判定）
MAX_CANDIDATES = 8        # [可调] 最多展示几个候选（含噪声簇，避免刷屏）

# ---------- 采样与性能 ----------
MAX_IMAGES_PER_DIR = 120  # [可调] 每个目录最多处理多少张图（控制首次扫描耗时）
MAX_FACES_PER_IMAGE = 8   # 单图最多取的人脸数
WORKERS = 4               # 图片预处理线程数
DIR_WORKERS = 4           # [可调] 单目录内图片并发数，设置页可改
DIR_PARALLEL = 2          # 同时处理的目录数（流水线并行）
CANDIDATE_TOP_N = 6       # 待确认时最多给出几个候选人物
CANDIDATE_SAMPLES = 9     # 每个候选最多返回几张样张（前端悬停时展开显示）

# ---------- 人物代表向量 ----------
# 一个目录确认后，用簇内哪些脸合成为"这个人物"的代表向量。
#   best     取质量最高的一张（最保守，无平均误差，但对姿态敏感）
#   mean     簇内全部向量等权平均（抗姿态噪声，但会被侧脸/模糊脸拉偏）
#   weighted 按 quality 加权平均（兼顾两者，推荐用于跨目录检索）
# 注意：这只影响落库/导出的代表向量，不影响聚类本身，
# 因此切换后无需重新推理，重算向量即可。
SUBJECT_VECTOR_MODE = "best"

# ---------- 缓存存储 ----------
# True 时启动会把 data/cache 下遗留的散文件导入索引库并删除。
# 幂等：目录为空时几乎无开销，可长期保持开启。
MIGRATE_CACHE_ON_START = True

# ---------- 服务 ----------
HOST = "127.0.0.1"
PORT = 47866
