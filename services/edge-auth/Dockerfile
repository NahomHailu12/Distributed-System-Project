FROM python:3.12.16-slim
WORKDIR /app
COPY libs/platform/pyproject.toml libs/platform/
COPY libs/platform/freight_platform libs/platform/freight_platform/
COPY services/edge-auth/requirements.txt services/edge-auth/
RUN python -m pip install --no-cache-dir -r services/edge-auth/requirements.txt
COPY services/edge-auth/freight_edge freight_edge/
USER 10001:10001
CMD ["python", "-m", "uvicorn", "freight_edge.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30", "--no-access-log"]
