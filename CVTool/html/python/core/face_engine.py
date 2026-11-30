# -*- coding: utf-8 -*-
"""人脸检测与特征提取（insightface + onnxruntime）。

模型首次使用会自动下载到 config.MODEL_DIR。
"""
import os
import threading
import warnings

import cv2
import numpy as np

import config

warnings.filterwarnings("ignore")

_app = None
_lock = threading.Lock()
_active_provider = "unknown"
_dll_registered = False


def _register_cuda_dlls():
    """把 pip 安装的 nvidia-*-cu12 库目录加入 DLL 搜索路径。

    Windows 下 pip 装的 cuDNN 会把子库（如 cudnn_engines_tensor_ir64_9.dll）
    放在 nvidia/cudnn/bin 下，onnxruntime 默认找不到，导致 CUDNN_FE 初始化失败
    并回退 CPU。这里显式注册这些目录。
    """
    global _dll_registered
    if _dll_registered or os.name != "nt":
        return
    _dll_registered = True

    try:
        import sysconfig
        site = sysconfig.get_paths().get("purelib") or ""
    except Exception:
        return
    if not site:
        return

    nvidia_root = os.path.join(site, "nvidia")
    if not os.path.isdir(nvidia_root):
        return

    # DLL 搜索路径：目录必须真实存在
    candidates = []
    for pkg in ("cudnn", "cublas", "cuda_runtime", "cufft", "cuda_nvrtc"):
        for sub in ("bin", "lib", "lib/x64"):
            p = os.path.join(nvidia_root, pkg, sub)
            if os.path.isdir(p):
                candidates.append(p)
                try:
                    os.add_dll_directory(p)
                except Exception:
                    pass

    # 同时补进 PATH，兼容老旧加载方式
    if candidates:
        os.environ["PATH"] = os.pathsep.join(candidates) + os.pathsep + os.environ.get("PATH", "")


def _pick_providers():
    """按 GPU 优先级挑选执行提供者，GPU 不可用时回退 CPU。

    可通过环境变量 CVTOOL_DEVICE=cpu 强制使用 CPU。
    """
    force = os.environ.get("CVTOOL_DEVICE", "").lower()
    if force == "cpu":
        return ["CPUExecutionProvider"]

    try:
        import onnxruntime as ort
        avail = ort.get_available_providers()
    except Exception:
        return ["CPUExecutionProvider"]

    # 优先 CUDA：buffalo_l 的检测/识别模型在 CUDA 上最稳定
    # TensorRT 首次编译耗时长且对动态 shape 敏感，默认不启用
    if "CUDAExecutionProvider" in avail:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def _get_app():
    """懒加载 FaceAnalysis，进程内单例，线程安全。"""
    global _app, _active_provider
    if _app is not None:
        return _app
    with _lock:
        if _app is not None:
            return _app
        from insightface.app import FaceAnalysis

        # 把模型缓存重定向到项目 data/models，避免污染用户主目录
        os.environ.setdefault("INSIGHTFACE_HOME", config.MODEL_DIR)

        # 关键：注册 pip 安装的 CUDA/cuDNN 库目录，否则 GPU 会静默回退
        _register_cuda_dlls()

        providers = _pick_providers()
        model_name = config.MODEL_NAME
        app = FaceAnalysis(
            name=model_name,
            allowed_modules=["detection", "recognition"],
            providers=providers,
        )
        # ctx_id: 0=GPU0, -1=CPU
        ctx_id = 0 if providers[0] != "CPUExecutionProvider" else -1
        try:
            app.prepare(ctx_id=ctx_id, det_size=config.DET_SIZE, det_thresh=config.DET_THRESH)
        except Exception as e:
            # GPU 初始化失败时回退 CPU，保证功能可用
            print(f"[face_engine] GPU 初始化失败({e})，回退 CPU")
            app = FaceAnalysis(
                name=model_name,
                allowed_modules=["detection", "recognition"],
                providers=["CPUExecutionProvider"],
            )
            app.prepare(ctx_id=-1, det_size=config.DET_SIZE, det_thresh=config.DET_THRESH)
            ctx_id = -1

        _app = app
        _active_provider = "CUDA" if ctx_id == 0 else "CPU"
        print(f"[face_engine] 模型: {model_name} "
              f"(向量签名 {config.vector_sig(model_name)}) "
              f"设备: {_active_provider}  providers={providers}")
        return _app


def reset_model():
    """丢弃已加载的模型实例，下次调用按当前配置重建。

    切换模型后必须调用。不重建的话 _app 仍指向旧模型，
    新配置看起来"生效了"但推理还在用旧网络，向量会静默错配。
    """
    global _app, _active_provider
    with _lock:
        was_loaded = _app is not None
        _app = None
        _active_provider = "unknown"
    return was_loaded


def current_model():
    """当前配置的模型名与向量签名，供上层校验。"""
    return {"model": config.MODEL_NAME, "vector_sig": config.vector_sig()}


def loaded_signature():
    """已加载实例实际使用的签名。未加载时返回 None。

    用于发现"配置改了但没重建"的不一致状态。
    """
    if _app is None:
        return None
    try:
        rec = _app.models.get("recognition")
        if rec is None:
            return None
        # insightface 的 model_file 形如 w600k_r50.onnx
        return os.path.splitext(os.path.basename(rec.model_file))[0]
    except Exception:
        return None


def device_info():
    """返回当前推理设备信息，供前端展示。"""
    try:
        import onnxruntime as ort
        avail = ort.get_available_providers()
    except Exception:
        avail = []
    info = {
        "device": _active_provider,
        "loaded": _app is not None,
        "available_providers": avail,
        "cuda_available": "CUDAExecutionProvider" in avail,
    }
    if info["cuda_available"]:
        try:
            import subprocess
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=4,
            )
            if out.returncode == 0 and out.stdout.strip():
                info["gpu"] = out.stdout.strip().splitlines()[0]
        except Exception:
            pass
    return info


def warmup():
    """预热模型，返回是否可用。"""
    try:
        _get_app()
        return True
    except Exception:
        return False


def is_ready():
    return _app is not None


def _read_image(path):
    """读取图片，兼容中文路径与非 ASCII 文件名。"""
    try:
        data = np.fromfile(path, dtype=np.uint8)
        if data.size == 0:
            return None
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
        return img
    except Exception:
        return None


def load_image(path):
    return _read_image(path)


def _laplacian_score(gray):
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def quality_score(det_score, w, h, blur):
    """综合质量分：检测置信度 * 尺寸因子 * 清晰度因子，用于挑选代表脸。"""
    size_f = min(1.0, (min(w, h) / 200.0))
    blur_f = min(1.0, blur / 120.0)
    return float(det_score * (0.5 + 0.3 * size_f + 0.2 * blur_f))


def detect_and_embed(img):
    """对一张 BGR 图做人脸检测 + 特征提取。

    返回 list[dict]: {bbox, det_score, quality, embed(float32[512]), face_img}
    """
    if img is None:
        return []
    app = _get_app()
    # 大图先缩放，兼顾速度与召回
    h, w = img.shape[:2]
    scale = 1.0
    long_side = max(h, w)
    if long_side > 1600:
        scale = 1600.0 / long_side
        img_small = cv2.resize(img, (int(w * scale), int(h * scale)),
                               interpolation=cv2.INTER_AREA)
    else:
        img_small = img

    faces = app.get(img_small)
    if not faces:
        return []

    gray = cv2.cvtColor(img_small, cv2.COLOR_BGR2GRAY)

    out = []
    # 按检测分排序，只保留最可信的若干个
    faces.sort(key=lambda f: float(f.det_score), reverse=True)
    for f in faces[: config.MAX_FACES_PER_IMAGE]:
        x1, y1, x2, y2 = [float(v) for v in f.bbox]
        fw, fh = x2 - x1, y2 - y1
        if min(fw, fh) < config.MIN_FACE_PX * scale:
            continue
        # 人脸小图（带少量边距）
        ex = int(fw * 0.18)
        ey = int(fh * 0.18)
        cx1 = max(0, int(x1) - ex)
        cy1 = max(0, int(y1) - ey)
        cx2 = min(img_small.shape[1], int(x2) + ex)
        cy2 = min(img_small.shape[0], int(y2) + ey)
        crop = img_small[cy1:cy2, cx1:cx2]
        if crop.size == 0:
            continue

        cgray = gray[max(0, int(y1)):max(0, int(y2)), max(0, int(x1)):max(0, int(x2))]
        blur = _laplacian_score(cgray) if cgray.size else 0.0

        embed = np.asarray(f.embedding, dtype=np.float32)
        norm = np.linalg.norm(embed)
        if norm > 0:
            embed = embed / norm

        out.append({
            "bbox": (int(x1 / scale), int(y1 / scale),
                     int(x2 / scale), int(y2 / scale)),
            "det_score": float(f.det_score),
            "quality": quality_score(float(f.det_score), fw, fh, blur),
            "embed": embed,
            "face_img": crop,
        })
    return out


def encode_face_image(crop, size=None):
    """把人脸小图编码成 JPEG bytes（正方形，等比缩放 + 居中裁切）。

    与 save_face_image 的区别：不落盘，直接返回字节，交给 blobs 表存。
    上万张小文件散在磁盘上会拖慢备份与杀毒扫描，合并进库更省事。
    """
    if size is None:
        size = config.FACE_SAVE_PX
    try:
        h, w = crop.shape[:2]
        side = min(h, w)
        if side <= 0:
            return None
        y0 = (h - side) // 2
        x0 = (w - side) // 2
        sq = crop[y0:y0 + side, x0:x0 + side]
        sq = cv2.resize(sq, (size, size), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", sq, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if ok:
            return buf.tobytes()
    except Exception:
        pass
    return None


def encode_thumb(img, side=None):
    """把照片缩略图编码成 JPEG bytes。不落盘。"""
    if side is None:
        side = config.THUMB_PX
    try:
        h, w = img.shape[:2]
        scale = side / max(h, w)
        if scale < 1.0:
            img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))),
                             interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if ok:
            return buf.tobytes()
    except Exception:
        pass
    return None


def save_face_image(crop, out_path, size=config.FACE_SAVE_PX):
    """保存人脸小图（正方形，等比缩放 + 居中裁切）。"""
    try:
        h, w = crop.shape[:2]
        side = min(h, w)
        y0 = (h - side) // 2
        x0 = (w - side) // 2
        sq = crop[y0:y0 + side, x0:x0 + side]
        sq = cv2.resize(sq, (size, size), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", sq, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if ok:
            buf.tofile(out_path)
            return True
    except Exception:
        pass
    return False


def save_thumb(img, out_path, side=config.THUMB_PX):
    """保存照片缩略图。支持 webp 写入，失败回退 jpg。"""
    try:
        h, w = img.shape[:2]
        scale = side / max(h, w)
        if scale < 1.0:
            img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))),
                             interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if ok:
            buf.tofile(out_path)
            return True
    except Exception:
        pass
    return False


def cosine(a, b):
    return float(np.dot(a, b))
