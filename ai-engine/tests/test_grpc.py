"""gRPC contract test: real server and client in-process, scripted LLM."""
from __future__ import annotations

import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc

import nexus_pb2
import nexus_pb2_grpc
from assistant import PriorAuthAssistant
from llm import ScriptedLLM
from main import build_server


@pytest.fixture()
def stub(kb):
    llm = ScriptedLLM(["Document pain relief after each block [1]."] * 5)
    assistant = PriorAuthAssistant(llm, store=None, db_path=kb["db"], chroma_dir=kb["chroma"])
    server, _, port = build_server(assistant, 0, 4)
    server.start()
    channel = grpc.insecure_channel(f"localhost:{port}")
    yield nexus_pb2_grpc.InferenceServiceStub(channel), health_pb2_grpc.HealthStub(channel)
    channel.close()
    server.stop(None)


def test_predict_code_lookup(stub):
    s, _ = stub
    r = s.Predict(nexus_pb2.InferenceRequest(question="Does 64493 need prior auth?", session_id="t",
                                             request_id="req-1"))
    assert r.status == "success" and r.route == "code_lookup" and r.request_id == "req-1"
    assert r.code_findings[0].program == "OPD" and r.code_findings[0].requires_prior_auth


def test_predict_policy_with_citations(stub):
    s, _ = stub
    r = s.Predict(nexus_pb2.InferenceRequest(question="medial branch block documentation", state="OH"))
    assert r.status == "success" and r.citations and r.citations[0].index == 1
    assert r.citations[0].url.startswith("https://www.cms.gov/") and r.context == r.citations[0].doc_id


def test_empty_question_is_invalid_argument(stub):
    s, _ = stub
    with pytest.raises(grpc.RpcError) as e:
        s.Predict(nexus_pb2.InferenceRequest(question=" "))
    assert e.value.code() == grpc.StatusCode.INVALID_ARGUMENT


def test_health(stub):
    _, h = stub
    assert h.Check(health_pb2.HealthCheckRequest(service="")).status == health_pb2.HealthCheckResponse.SERVING


def test_engine_error_maps_to_internal(kb):
    from assistant import Answer
    assistant = PriorAuthAssistant(ScriptedLLM(), store=None, db_path=kb["db"], chroma_dir=kb["chroma"])
    assistant.ask = lambda *a, **k: Answer("Internal error: boom", "error")
    server, _, port = build_server(assistant, 0, 2)
    server.start()
    try:
        s = nexus_pb2_grpc.InferenceServiceStub(grpc.insecure_channel(f"localhost:{port}"))
        with pytest.raises(grpc.RpcError) as e:
            s.Predict(nexus_pb2.InferenceRequest(question="q"))
        assert e.value.code() == grpc.StatusCode.INTERNAL and "boom" not in e.value.details()
    finally:
        server.stop(None)
