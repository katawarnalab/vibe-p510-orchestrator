# meshcmd comes from the boxcutter image, pinned by digest
FROM boxcutter/meshcmd@sha256:9980fd5f9b80369f33561988a6ba0c18b989fa8708adbb73c7820868d6d85fdc AS meshcmd

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*

# vibe: path taken from the boxcutter image layers; step 1 of the README confirms it on your host
COPY --from=meshcmd /opt/meshcmd/bin/meshcmd /usr/local/bin/meshcmd

RUN pip install --no-cache-dir Flask==3.1.3

WORKDIR /app
COPY app.py .
COPY templates/ ./templates/

EXPOSE 5000
CMD ["python", "app.py"]