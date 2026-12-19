#!/usr/bin/env python3
"""自动下载并校验轻量级猫狗检测模型（Megvii YOLOX-tiny ONNX, Apache-2.0）。

用法：
  .venv/bin/python scripts/download_model.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path


MODEL_INFO = {
    "name": "YOLOX-tiny (COCO 80 classes)",
    "version": "0.1.1rc0",
    "license": "Apache-2.0",
    "source_repo": "https://github.com/Megvii-BaseDetection/YOLOX",
    "url": "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx",
    "filename": "yolox_tiny.onnx",
    # 首次下载后校验并锁定官方文件 SHA256
    "expected_sha256": "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7",
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_model(dest_dir: Path, force: bool = False) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / MODEL_INFO["filename"]
    meta_path = dest_dir / "model_info.json"

    if target.exists() and not force:
        digest = sha256_file(target)
        if MODEL_INFO["expected_sha256"] and digest != MODEL_INFO["expected_sha256"]:
            print(f"已存在模型文件校验不匹配（{digest}），将重新下载...", file=sys.stderr)
        else:
            print(f"模型已存在且校验通过: {target}")
            print(f"  模型名称 : {MODEL_INFO['name']} ({MODEL_INFO['version']})")
            print(f"  开源协议 : {MODEL_INFO['license']}")
            print(f"  SHA256   : {digest}")
            return target

    tmp_path = target.with_suffix(".onnx.part")
    print(f"正在下载 {MODEL_INFO['name']} ({MODEL_INFO['version']}) -> {target} ...")
    req = urllib.request.Request(MODEL_INFO["url"], headers={"User-Agent": "PetVision/0.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp_path.open("wb") as out:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)

    digest = sha256_file(tmp_path)
    if MODEL_INFO["expected_sha256"] and digest != MODEL_INFO["expected_sha256"]:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"模型 SHA256 校验失败: 期望 {MODEL_INFO['expected_sha256']}，实际 {digest}"
        )

    tmp_path.replace(target)
    size_bytes = target.stat().st_size

    meta = {
        "name": MODEL_INFO["name"],
        "version": MODEL_INFO["version"],
        "license": MODEL_INFO["license"],
        "source_repo": MODEL_INFO["source_repo"],
        "url": MODEL_INFO["url"],
        "filename": MODEL_INFO["filename"],
        "size_bytes": size_bytes,
        "sha256": digest,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print("模型下载并校验完成：")
    print(f"  路径     : {target}")
    print(f"  大小     : {size_bytes / (1024 * 1024):.2f} MiB")
    print(f"  协议     : {MODEL_INFO['license']}")
    print(f"  SHA256   : {digest}")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="下载并校验 PetVision 默认猫狗检测 ONNX 模型")
    parser.add_argument("--models-dir", default="models", help="模型保存目录（默认 models/）")
    parser.add_argument("--force", action="store_true", help="强制重新下载")
    args = parser.parse_args()

    download_model(Path(args.models_dir), force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
