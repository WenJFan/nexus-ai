FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    NEXUS_DATA_DIR=/data/cms

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

EXPOSE 50051
# Uses the standard gRPC health service exposed by main.py.
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import grpc,sys; from grpc_health.v1 import health_pb2 as p, health_pb2_grpc as g; \
s=g.HealthStub(grpc.insecure_channel('localhost:50051')); \
sys.exit(0 if s.Check(p.HealthCheckRequest(service=''), timeout=3).status == p.HealthCheckResponse.SERVING else 1)"

CMD ["python", "main.py"]
