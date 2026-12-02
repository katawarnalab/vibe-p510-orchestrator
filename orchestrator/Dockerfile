FROM boxcutter/meshcmd@sha256:9980fd5f9b80369f33561988a6ba0c18b989fa8708adbb73c7820868d6d85fdc AS meshcmd

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY --from=meshcmd /opt/meshcmd/bin/meshcmd /usr/local/bin/meshcmd

RUN useradd --uid 1000 --create-home orch

WORKDIR /app
COPY orchestrator.py .

USER orch
CMD ["python", "orchestrator.py"]
