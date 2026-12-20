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
USER 10001
ENTRYPOINT ["filewize", "agent-dispatch"]
