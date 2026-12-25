FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY infra/egress_proxy/proxy.py /app/proxy.py

RUN groupadd --system --gid 10001 egressproxy \
    && useradd --system --uid 10001 --gid 10001 --home-dir /tmp --shell /usr/sbin/nologin egressproxy

USER 10001:10001

EXPOSE 3128

CMD ["python", "/app/proxy.py"]
