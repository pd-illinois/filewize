FROM node:24-bookworm-slim AS ui
WORKDIR /build
COPY package.json package-lock.json ./
COPY apps/portal/package.json apps/portal/package.json
COPY apps/examiner/package.json apps/examiner/package.json
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY apps/examiner apps/examiner
COPY apps/portal/src apps/portal/src
COPY apps/portal/public apps/portal/public
RUN npm run build --workspace apps/examiner

FROM python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml requirements.lock ./
COPY backend/filewize backend/filewize
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps .
COPY services/examiner/app.py ./app.py
COPY --from=ui /build/apps/examiner/dist ./ui
RUN useradd --uid 10001 --create-home appuser
USER 10001
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--log-level", "warning"]
