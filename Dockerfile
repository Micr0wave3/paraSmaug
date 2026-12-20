FROM python:3.12-slim
# openssl creates the local https certificates on first start
RUN apt-get update && apt-get install -y --no-install-recommends openssl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY server.py ./
COPY static ./static
ENV PARTS_DATA=/data PARTS_PORT=8000 PARTS_HTTPS_PORT=8443 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000 8443
CMD ["python", "server.py"]
