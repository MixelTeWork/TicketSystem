FROM node:24-bookworm-slim AS frontend
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
COPY backend/resources/fonts/PTSans-Regular.ttf /backend/resources/fonts/PTSans-Regular.ttf
ARG BUILD_COMMIT
RUN BUILD_COMMIT="$BUILD_COMMIT" npm run build -- --base /

FROM python:3.10-slim
WORKDIR /app
COPY --from=frontend /frontend/build ./build
COPY backend/requirements.txt ./
RUN python -m pip install --no-cache-dir --upgrade pip==26.3 && \
    python -m pip install --no-cache-dir -r requirements.txt gunicorn
COPY backend/ ./
COPY scripts/vm/manual_app.py ./
CMD ["sh", "-c", "python main.py --setup && python manual_app.py && exec gunicorn --bind 0.0.0.0:5001 --workers 1 --threads 4 --timeout 120 --access-logfile - manual_app:app"]
