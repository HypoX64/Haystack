# -*- coding: utf-8 -*-
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from core import face_engine

if __name__ == "__main__":
    print("模型缓存目录:", config.MODEL_DIR)
    ok = face_engine.warmup()
    print("模型预热:", "成功" if ok else "失败")
