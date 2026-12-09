# MC-OSM-Generator 无头生成容器
# 用法：
#   docker build -t mc-osm-generator .
#   docker run --rm -v "$PWD/output:/data" \
#     -e BBOX="39.90,116.39,39.92,116.42" \
#     -e WORLD_NAME="BeijingCity" -e MAP_SIZE=2048 \
#     mc-osm-generator
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OUTPUT_DIR=/data \
    MAP_SIZE=2048 \
    STREAMING=1 \
    DATAPACK=1 \
    CREATE_FACTORY=1 \
    WORKERS=1

WORKDIR /app
COPY core.py headless_server.py ./
# 只装内核运行所需依赖；不装 GUI / Streamlit / FastAPI，镜像更小
RUN pip install --no-cache-dir \
        Pillow>=10.0.0 \
        requests>=2.31.0 \
        numpy>=1.24.0 \
        rasterio>=1.3.9

VOLUME ["/data"]
ENTRYPOINT ["python", "headless_server.py"]
