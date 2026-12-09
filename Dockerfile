# The hosted dashboard: the simulator, the API and the built dashboard in one image (docs/hosting.md).
#   docker build -t biohive .
#   docker run -p 8000:8000 -e BIOHIVE_TOKEN=... biohive        # put HTTPS in front (deploy/hosting/)

FROM node:24-slim AS dashboard
WORKDIR /app/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-server.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt
COPY . .
COPY --from=dashboard /app/dashboard/dist dashboard/dist
RUN useradd --system --uid 10001 biohive
USER biohive
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"]
# One process only: the simulation lives in it, so more workers would mean separate floors.
CMD ["uvicorn", "biohive_api.server:app", "--host", "0.0.0.0", "--port", "8000"]
