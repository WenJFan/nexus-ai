#!/usr/bin/env bash
# Regenerate gRPC stubs for Python (ai-engine) and Go (backend-go) from proto/nexus.proto.
# Needs: pip install grpcio-tools==1.76.0; go install protoc-gen-go@v1.36.11 and protoc-gen-go-grpc@v1.5.1
set -euo pipefail
cd "$(dirname "$0")/.."
python -m grpc_tools.protoc -I proto --python_out=ai-engine --grpc_python_out=ai-engine proto/nexus.proto
(cd backend-go && python -m grpc_tools.protoc -I ../proto --go_out=. --go-grpc_out=. ../proto/nexus.proto)
echo "stubs regenerated"
