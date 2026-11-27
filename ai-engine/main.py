"""Nexus AI engine: gRPC server for the Medicare prior-authorization assistant.

Environment
  NEXUS_GRPC_PORT   default 50051
  NEXUS_WORKERS     gRPC thread pool size, default 8
  NEXUS_DATA_DIR    folder holding coverage.db and chroma/ (default ../data/cms)
  OLLAMA_HOST       default http://127.0.0.1:11434
  OLLAMA_MODEL      default llama3.1
  OLLAMA_TIMEOUT    seconds per LLM call, default 40 (an answer may take two calls)
  REDIS_HOST/PORT   default localhost:6379
"""
from __future__ import annotations

import logging
import os
import signal
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

import nexus_pb2
import nexus_pb2_grpc
from assistant import PriorAuthAssistant
from llm import OllamaLLM
from memory import SessionStore

log = logging.getLogger("nexus.engine")


def to_proto(ans, request_id: str = "") -> nexus_pb2.InferenceResponse:
    return nexus_pb2.InferenceResponse(
        answer=ans.answer,
        context=", ".join(c["doc_id"] for c in ans.citations),
        status=ans.status,
        citations=[nexus_pb2.Citation(**c) for c in ans.citations],
        code_findings=[nexus_pb2.CodeFinding(
            code=f.get("code", ""), program=f["program"], role=f["role"], category=f["category"],
            policy_refs=f.get("policy_refs", ""), requires_prior_auth=bool(f["requires_prior_auth"]),
            applies_in_state=f["applies_in_state"], in_effect=bool(f["in_effect"]), source=f.get("source", ""))
            for f in ans.code_findings],
        route=ans.route, cached=ans.cached, latency_ms=ans.latency_ms, state=ans.state,
        data_as_of=ans.data_as_of, request_id=request_id,
    )


class NexusServicer(nexus_pb2_grpc.InferenceServiceServicer):
    def __init__(self, assistant: PriorAuthAssistant):
        self.assistant = assistant

    def Predict(self, request, context):
        rid = request.request_id or dict(context.invocation_metadata()).get("x-request-id", "")
        ans = self.assistant.ask(request.question, request.session_id or "default",
                                 state=request.state or None, date_of_service=request.date_of_service or None)
        log.info("rid=%s route=%s status=%s cached=%s latency_ms=%s", rid, ans.route, ans.status, ans.cached,
                 ans.latency_ms)
        if ans.status == "invalid":
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, ans.answer)
        if ans.status == "busy":
            context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, ans.answer)
        if ans.status == "error":
            context.abort(grpc.StatusCode.INTERNAL, "engine error")
        return to_proto(ans, rid)


def build_server(assistant: PriorAuthAssistant, port: int, workers: int):
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=workers))
    nexus_pb2_grpc.add_InferenceServiceServicer_to_server(NexusServicer(assistant), server)
    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    status = health_pb2.HealthCheckResponse.SERVING
    if assistant.store is not None and not assistant.store.ping():
        log.warning("Redis is not reachable: sessions and cache will fail")
        status = health_pb2.HealthCheckResponse.NOT_SERVING
    health_servicer.set("", status)
    health_servicer.set("nexus.InferenceService", status)
    bound = server.add_insecure_port(f"[::]:{port}")
    return server, health_servicer, bound


def serve() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    port = int(os.getenv("NEXUS_GRPC_PORT", "50051"))
    workers = int(os.getenv("NEXUS_WORKERS", "8"))
    assistant = PriorAuthAssistant(llm=OllamaLLM(), store=SessionStore())
    server, health_servicer, _ = build_server(assistant, port, workers)
    server.start()
    log.info("Nexus engine on :%d (%d workers), data as of %s, embedder %s", port, workers,
             assistant.data_as_of, assistant.meta.get("embedder"))

    def stop(*_):
        health_servicer.enter_graceful_shutdown()
        server.stop(grace=10)
    signal.signal(signal.SIGTERM, stop)
    server.wait_for_termination()


if __name__ == "__main__":
    serve()
