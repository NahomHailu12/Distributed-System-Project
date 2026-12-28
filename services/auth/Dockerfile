FROM python:3.12.16-slim

WORKDIR /app
COPY --from=platform pyproject.toml libs/platform/
COPY --from=platform freight_platform libs/platform/freight_platform/
COPY requirements.txt services/auth/
RUN pip install --no-cache-dir -r services/auth/requirements.txt
COPY manage.py services/auth/
COPY freight_auth services/auth/freight_auth/
WORKDIR /app/services/auth
CMD ["python", "manage.py", "platform_migrate"]
