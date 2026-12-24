FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && \
    apt-get install -y \
        ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

RUN pip install \
    --no-cache-dir \
    -r requirements.txt

# YOLOX-tiny (Apache 2.0): detecção de pessoas
ADD --checksum=sha256:427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx \
    /app/models/yolox_tiny.onnx

COPY . .

CMD ["python", "app.py"]