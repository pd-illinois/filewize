FROM docker.io/library/python:3.13-slim-bookworm AS package
ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml requirements.lock ./
COPY backend/filewize backend/filewize
COPY agents/pyproject.toml agents/pyproject.toml
COPY agents/filewize_agents agents/filewize_agents
COPY services/taxpayer/requirements.lock services/taxpayer/requirements.lock
COPY services/workflow services/workflow
COPY tools/package-workflow.py tools/package-workflow.py
ARG PIP_INDEX_URL=https://pypi.org/simple/
RUN python -m pip install --no-cache-dir --no-compile --target /dependencies -r services/taxpayer/requirements.lock \
    && python -m pip wheel --no-cache-dir --no-deps --wheel-dir /wheels ./agents \
    && python -m pip install --no-cache-dir --no-compile --no-deps --target /dependencies /wheels/filewize_hosted_agents-*.whl \
    && python tools/package-workflow.py --cloud --agent-wheel /wheels/filewize_hosted_agents-*.whl --prebuilt-dependencies /dependencies

FROM docker.io/library/python:3.13-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/dependencies
WORKDIR /app
COPY --from=package /dependencies /opt/dependencies
COPY --chown=10001:10001 --from=package /src/.local/workflow-cloud-agent-bindings.zip /app/workflow.zip
COPY services/workflow/publish.py /app/publish.py
USER 10001
ENTRYPOINT ["python", "/app/publish.py"]
