FROM docker.io/library/node:25-bookworm-slim AS ui
WORKDIR /build
COPY package.json package-lock.json ./
COPY apps/portal/package.json apps/portal/package.json
COPY apps/examiner/package.json apps/examiner/package.json
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY apps/portal apps/portal
ARG VITE_TENANT_ID
ARG VITE_PORTAL_CLIENT_ID
ARG VITE_API_SCOPE
RUN test -n "$VITE_TENANT_ID" && test -n "$VITE_PORTAL_CLIENT_ID" && test -n "$VITE_API_SCOPE" \
    && VITE_API_URL=/ npm run build --workspace apps/portal

FROM docker.io/library/python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY backend/filewize backend/filewize
COPY agents/pyproject.toml agents/pyproject.toml
COPY agents/filewize_agents agents/filewize_agents
COPY services/taxpayer/requirements.lock ./requirements.lock
ARG PIP_INDEX_URL=https://pypi.org/simple/
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps . ./agents
COPY services/taxpayer/app.py ./app.py
COPY --from=ui /build/apps/portal/dist ./ui
USER 10001
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
