# -*- coding: utf-8 -*-
"""可调参数与模型的持久化、运行时应用。

为什么需要这一层：
config.py 的常量在模块加载时确定，改了必须重启。这里把用户可调的内容
存成 JSON，启动时覆盖到 config 模块的属性上，于是所有 `config.XXX` 的
运行时读取都会看到新值。

一个关键约束：
覆盖只对"运行时读取"有效。如果某个函数把配置写进了默认参数，
例如 def f(x=config.Y)，那个值在函数定义时就已经固定，覆盖无效。
所以本项目的可调参数一律用 None 作默认值，在函数体内现取。

模型选择比数值参数复杂一层：换识别模型会让已有向量作废。
因此这里同时维护「上次扫描用的模型」，界面据此区分两种提示：
  改了数值参数  -> needs_rescan，重扫即可，向量仍有效
  换了识别模型  -> needs_reindex，旧向量不可比，必须全量重算
"""
import json
import os
import threading

import config

SETTINGS_PATH = os.path.join(config.STORE_DIR, "settings.json")

MODEL_KEY = "MODEL_NAME"

# 开放到界面的数值参数。只收那些能按预期生效的：
# 检测阈值 DET_THRESH 要在模型 prepare 时传入，改了必须重建模型实例，
# 放在界面上会让用户以为改了却毫无变化，故不开放。
TUNABLE = ("CLUSTER_SIM", "MIN_CLUSTER_SIZE", "MAX_IMAGES_PER_DIR",
           "MAX_CANDIDATES", "DIR_WORKERS", "SUBJECT_VECTOR_MODE")

META = {
    "CLUSTER_SIM": {
        "type": "float",
        "min": 0.20, "max": 0.60, "step": 0.01,
        "label": "聚类相似度阈值",
        "desc": "判断两张脸是否同一个人的余弦相似度门槛。"
                "调高更严格，避免把不同的人合并；调低更宽松，避免同一个人的侧脸被拆成两簇。",
        "hint": "同人实测 0.5~0.85，不同人 < 0.3，推荐 0.35~0.45",
        "affects_index": True,
    },
    "MIN_CLUSTER_SIZE": {
        "type": "int",
        "min": 1, "max": 10, "step": 1,
        "label": "有效人物最少照片数",
        "desc": "一个簇至少出现在这么多张不同照片里，才算有效的主角候选，"
                "低于此值视为噪声。",
        "hint": "设为 1 会让零星路人进入候选列表，推荐 2~3",
        "affects_index": True,
    },
    "MAX_IMAGES_PER_DIR": {
        "type": "int",
        "min": 10, "max": 2000, "step": 10,
        "label": "每目录最多处理照片数",
        "desc": "单个文件夹最多抽多少张照片做推理，超出部分按拍摄时间取最新一批。",
        "hint": "调大更准但更慢，实测约 23 张/秒（GPU）",
        "affects_index": True,
    },
    "MAX_CANDIDATES": {
        "type": "int",
        "min": 1, "max": 20, "step": 1,
        "label": "候选人物展示上限",
        "desc": "每个目录最多列出几个候选人物供选择。",
        "hint": "合影多的目录建议调大，否则正确人物可能被截断",
        "affects_index": False,
    },
    "DIR_WORKERS": {
        "type": "int",
        "min": 1, "max": 16, "step": 1,
        "label": "扫描并发数",
        "desc": "同时做推理的图片数。GPU 推理时会释放 GIL，多线程能明显提高吞吐；"
                "但超过 GPU 的并行能力后，线程切换与显存竞争反而让速度回落。",
        "hint": "实测 6 最优，8 起回落、12 明显变慢；改动只影响速度，不改识别结果，下次扫描生效",
        "affects_index": False,
    },
    "SUBJECT_VECTOR_MODE": {
        "type": "enum",
        "options": [
            {
                "value": "best",
                "label": "最高质量的脸",
                "desc": "只取簇内质量分最高的那一张脸的向量。没有平均误差，"
                        "但对那一张的姿态与光线特别敏感。实测它与簇整体方向平均只差 0.82，"
                        "90% 的目录低于 0.90。",
            },
            {
                "value": "mean",
                "label": "全部平均",
                "desc": "把簇内所有人脸向量等权平均后归一化。能抵消姿态与光线的随机波动，"
                        "是角度最稳的一种；代价是模糊侧脸与正面清晰脸权重相同。",
            },
            {
                "value": "weighted",
                "label": "质量加权平均",
                "desc": "按质量分加权平均后归一化，清晰正面的脸权重更大。"
                        "实测与等权平均相似度 0.9996，几乎一致——因为质量分范围只有约 2.5 倍，"
                        "加权效果有限，但它不会比等权差，推荐作为默认。",
            },
        ],
        "label": "人物代表向量",
        "desc": "一个目录确认后，用簇内哪些脸合成「这个人物」的代表向量。"
                "影响落库与导出到 .cvtool/ 的向量，不影响聚类结果与候选排序。",
        "hint": "切换后无需重新扫描，代表向量会自动重算。做跨目录找人建议选平均类方式"
                "（单脸向量受姿态影响明显）；只在目录内排序则三者差别不大",
        "affects_index": False,
    },
}

# import 时立刻捕获 config 的原始值作为出厂默认。
# 此刻 config 尚未被本模块覆盖，取到的就是源码里的值。
DEFAULTS = {k: getattr(config, k) for k in TUNABLE}
DEFAULT_MODEL = config.MODEL_NAME

_lock = threading.RLock()
_state = {
    "values": dict(DEFAULTS),
    "applied": {},
    "model": DEFAULT_MODEL,
    "applied_model": None,   # 上次扫描实际使用的模型
    "roots": [],             # 用户配置的照片根目录列表，可多个
}

# settings.json 里是否存在 applied_model 键。
# 用来区分两种情况：旧版本文件（键缺失，需按历史推断）与
# 用户主动清空过索引（键存在且为 None，表示"当前没有任何索引"）。
_applied_key_present = False

# 同理：roots 键缺失说明是升级前的旧配置，可从既有索引推断一次根目录。
_roots_key_present = False


def _coerce(key, value):
    """校验并转换单个参数，非法值直接拒绝。

    数值型检查范围，枚举型检查是否在候选列表内。
    两种都拒绝而不是静默纠正，避免用户以为设置生效了其实没生效。
    """
    m = META[key]
    if m["type"] == "enum":
        v = str(value)
        allowed = [o["value"] for o in m["options"]]
        if v not in allowed:
            raise ValueError(f"{m['label']} 只能是 {'/'.join(allowed)}，当前 {v}")
        return v
    try:
        v = int(value) if m["type"] == "int" else float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{m['label']} 需要是{'整数' if m['type']=='int' else '小数'}")
    if not (m["min"] <= v <= m["max"]):
        raise ValueError(f"{m['label']} 需在 {m['min']}~{m['max']} 之间，当前 {v}")
    return v


def _differs(a, b):
    """判断两个参数值是否不同。字符串直接比，数值允许浮点误差。"""
    if isinstance(a, str) or isinstance(b, str):
        return str(a) != str(b)
    try:
        return abs(float(a) - float(b)) > 1e-9
    except (TypeError, ValueError):
        return a != b


def _coerce_model(value):
    """校验模型名，只接受清单内的包。"""
    if value in config.AVAILABLE_MODELS:
        return value
    raise ValueError(f"未知模型: {value}")


def _norm_root(p):
    """规范化单个根目录路径。只做字符串层面的整理，不校验存在性——
    盘符可能暂时离线，设置不该因此丢失。"""
    p = str(p or "").strip().strip('"').strip()
    if not p:
        return ""
    return os.path.normpath(p)


def _coerce_roots(items):
    """校验并去重根目录列表。Windows 下按大小写不敏感去重。"""
    if isinstance(items, str):
        items = [items]
    out = []
    seen = set()
    for it in items or []:
        p = _norm_root(it)
        if not p:
            continue
        key = p.lower() if os.name == "nt" else p
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def roots():
    """当前配置的根目录列表。"""
    with _lock:
        return list(_state["roots"])


def needs_root_migration():
    """是否是升级前的老配置（settings.json 里还没有 roots 键）。

    只在这种情况才允许从既有索引推断根目录。
    用户后来主动清空根目录列表时该键已存在，重启不会被自动填回来。
    """
    return not _roots_key_present


def set_roots(items):
    """替换根目录列表并落盘，返回规范化后的结果。"""
    with _lock:
        _state["roots"] = _coerce_roots(items)
        _save()
        return list(_state["roots"])


def clear_applied():
    """清空"上次扫描实际使用的参数/模型"。

    清除全部索引数据后调用：此时库里没有任何向量，
    继续保留 applied 会让界面错误地提示"参数改了需重扫"，
    或声称存在某模型建立的索引。
    """
    global _applied_key_present
    with _lock:
        _state["applied"] = {}
        _state["applied_model"] = None
        _applied_key_present = True   # 写盘后该键存在，重启不再按历史推断
        _save()


def _apply(values, model=None):
    """把参数与模型覆盖到 config 模块，供运行时读取。"""
    for k, v in values.items():
        setattr(config, k, v)
    if model:
        setattr(config, MODEL_KEY, model)


def _save():
    """落盘。写失败不影响内存中的设置，仅下一次启动会丢。"""
    payload = {
        "values": _state["values"],
        "applied": _state["applied"],
        "model": _state["model"],
        "applied_model": _state["applied_model"],
        "roots": _state["roots"],
    }
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_PATH)
    except OSError as e:
        print(f"[settings] 保存失败: {e}")


def _load():
    """读取已保存的设置。文件缺失或单项损坏时回退默认，不阻塞启动。"""
    global _applied_key_present, _roots_key_present
    if not os.path.isfile(SETTINGS_PATH):
        return
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[settings] 读取失败，使用默认值: {e}")
        return
    if not isinstance(data, dict):
        return

    _applied_key_present = "applied_model" in data
    _roots_key_present = "roots" in data

    raw = data.get("values") or {}
    for k in TUNABLE:
        if k not in raw:
            continue
        try:
            _state["values"][k] = _coerce(k, raw[k])
        except ValueError as e:
            print(f"[settings] 忽略非法值 {k}: {e}")

    applied = data.get("applied") or {}
    for k in TUNABLE:
        if k not in applied:
            continue
        try:
            _state["applied"][k] = _coerce(k, applied[k])
        except ValueError:
            pass

    # 模型：配置值损坏时回退默认，不让脏数据卡死启动
    try:
        m = data.get("model")
        if m:
            _state["model"] = _coerce_model(m)
    except ValueError as e:
        print(f"[settings] 忽略非法模型设置: {e}")

    try:
        am = data.get("applied_model")
        if am:
            _state["applied_model"] = _coerce_model(am)
    except ValueError:
        pass

    try:
        _state["roots"] = _coerce_roots(data.get("roots") or [])
    except Exception as e:
        print(f"[settings] 忽略非法根目录设置: {e}")


def _model_options():
    """构造模型选项，标注与"当前已建索引"的向量兼容性。"""
    applied_model = _state["applied_model"]
    applied_sig = config.vector_sig(applied_model) if applied_model else None
    out = []
    for name, item in config.AVAILABLE_MODELS.items():
        sig = item["rec"]
        out.append({
            "name": name,
            "label": item["label"],
            "desc": item["desc"],
            "size_mb": item["size_mb"],
            "quality": item["quality"],
            "asian": item["asian"],
            "recommend": item["recommend"],
            "vector_sig": sig,
            # 与已有向量的兼容性：识别模型相同才可复用
            "compatible": (applied_sig is None) or (sig == applied_sig),
        })
    return out


def snapshot():
    """返回给界面的完整状态。"""
    with _lock:
        vals = _state["values"]
        applied = _state["applied"]
        items = []
        for k in TUNABLE:
            m = META[k]
            cur = vals.get(k, DEFAULTS[k])
            # applied 为空说明索引是早期版本或默认参数建的，按默认值算基线
            base = applied.get(k, DEFAULTS[k])
            item = {
                "key": k,
                "label": m["label"],
                "type": m["type"],
                "desc": m["desc"],
                "hint": m["hint"],
                "value": cur,
                "default": DEFAULTS[k],
                "applied": base,
                "changed": _differs(cur, base),
                # 只影响速度/展示的参数不该触发"请重新扫描"，
                # 否则用户调完并发数会被无谓地要求重扫全库。
                "affects_index": m.get("affects_index", True),
            }
            if m["type"] == "enum":
                item["options"] = m["options"]
            else:
                item["min"] = m["min"]
                item["max"] = m["max"]
                item["step"] = m["step"]
            items.append(item)

        cur_model = _state["model"]
        applied_model = _state["applied_model"]
        cur_sig = config.vector_sig(cur_model)
        applied_sig = config.vector_sig(applied_model) if applied_model else None

        # 向量失效的判定只看识别模型签名，不看包名：
        # buffalo_l <-> buffalo_m 共用 w600k_r50，可安全复用已有向量。
        vectors_stale = bool(applied_sig) and (cur_sig != applied_sig)

        return {
            "items": items,
            "models": _model_options(),
            "roots": list(_state["roots"]),
            "current_model": cur_model,
            "current_sig": cur_sig,
            "applied_model": applied_model,
            "applied_sig": applied_sig,
            # 从未扫描过（applied_model 为空）时不算"切换过模型"，
            # 否则清空数据后界面会一直提示模型已变。
            "model_changed": bool(applied_model) and cur_model != applied_model,
            "vectors_stale": vectors_stale,
            "needs_rescan": any(
                i["changed"] and i["affects_index"] for i in items
            ),
            "needs_reindex": vectors_stale,
        }


def update(values=None, model=None):
    """更新参数与模型。任一非法值都会整体拒绝，避免只存了一半。"""
    with _lock:
        new = dict(_state["values"])
        for k, v in (values or {}).items():
            if k not in META:
                continue
            new[k] = _coerce(k, v)

        new_model = _state["model"]
        if model:
            new_model = _coerce_model(model)

        _state["values"] = new
        _state["model"] = new_model
        _apply(new, new_model)
        _save()
        return snapshot()


def reset():
    """恢复出厂默认（参数与模型一并重置）。"""
    with _lock:
        _state["values"] = dict(DEFAULTS)
        _state["model"] = DEFAULT_MODEL
        _apply(_state["values"], _state["model"])
        _save()
        return snapshot()


def mark_applied():
    """扫描开始时调用，记录这批索引实际使用的参数与模型。

    界面据此判断"参数改了但还没重扫"，以及"模型换了导致向量失效"。
    """
    with _lock:
        _state["applied"] = dict(_state["values"])
        _state["applied_model"] = _state["model"]
        _save()


def current():
    """取当前生效值，供聚类等模块在函数体内读取。"""
    with _lock:
        return dict(_state["values"])


def current_model():
    """当前配置的模型名。"""
    with _lock:
        return _state["model"]


_load()

# 旧版本 settings.json 里没有 applied_model 字段，但本项目在引入模型切换之前
# 只用过默认模型，存量向量必然属于它（db 迁移也按同一假设回填 w600k_r50）。
# 不回填的话 applied_sig 为空，界面会把所有模型都标成"兼容"，
# 用户切到 buffalo_s 时看不到应有的"向量不兼容"警告。
#
# 注意仅在"键缺失"时回填。若是用户主动清空过索引（键存在且为 None），
# 说明库里没有任何向量，此时必须保持 None，不能假装有 buffalo_l 的索引。
if _state["applied_model"] is None and not _applied_key_present:
    _state["applied_model"] = DEFAULT_MODEL

_apply(_state["values"], _state["model"])
