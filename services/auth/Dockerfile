FROM python:3.12.16-slim

WORKDIR /app
COPY libs/platform/pyproject.toml libs/platform/
COPY libs/platform/freight_platform libs/platform/freight_platform/
COPY services/auth/requirements.txt services/auth/
RUN pip install --no-cache-dir -r services/auth/requirements.txt
COPY services/auth/manage.py services/auth/
COPY services/auth/freight_auth services/auth/freight_auth/
WORKDIR /app/services/auth
CMD ["python", "manage.py", "platform_migrate"]
