#!/usr/bin/env bash
# Render build: install deps and fetch the int8-quantized CLIP ViT-B/32 vision encoder (~89 MB, MIT license, Xenova export of openai/clip-vit-base-patch32).
set -euo pipefail
pip install -r requirements.txt
mkdir -p models
if [ ! -s models/vision_model_quantized.onnx ]; then
  curl -fsSL -o models/vision_model_quantized.onnx \
    https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model_quantized.onnx
fi
ls -la models
