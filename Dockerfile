FROM grafana/k6:latest AS k6

FROM python:3.13-slim
COPY --from=k6 /usr/bin/k6 /usr/local/bin/k6
COPY . /src
RUN apt-get update && apt-get install -y --no-install-recommends procps && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir /src && rm -rf /src
WORKDIR /work
EXPOSE 7600
# For cloud, Docker or Kubernetes targets, extend this image with the matching CLI.
ENTRYPOINT ["faultpilot"]
CMD ["ui", "--host", "0.0.0.0", "--no-browser"]
