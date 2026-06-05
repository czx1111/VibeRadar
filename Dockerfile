# Vibe-HotSpot 搜索网站 —— 容器化部署
# 构建:  docker build -t vibe-hotspot .
# 运行:  docker run -d --name vibe-hotspot -p 8000:8000 --env-file .env vibe-hotspot
FROM python:3.11-slim

WORKDIR /app

# 先装依赖(利用层缓存)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再拷源码
COPY . .

EXPOSE 8000

# 启动网站(uvicorn)。后台推送 main.py 如需运行, 另起一个容器:
#   docker run -d --env-file .env vibe-hotspot python main.py
CMD ["uvicorn", "webapp:app", "--host", "0.0.0.0", "--port", "8000"]
