# Build context is the repository root so the console assets travel with the
# control plane image.
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DEFAULT_TIMEOUT=60

WORKDIR /app

COPY control-plane/pyproject.toml ./
COPY control-plane/app ./app
COPY console ./console

# A regional mirror first, the default index as a fallback: the mirror is
# markedly faster from some networks and the fallback keeps the build
# portable.
RUN pip install --no-cache-dir \
        -i https://pypi.tuna.tsinghua.edu.cn/simple \
        --trusted-host pypi.tuna.tsinghua.edu.cn . \
    || pip install --no-cache-dir .

ENV PLATFORM_CONSOLE_DIR=/app/console

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
