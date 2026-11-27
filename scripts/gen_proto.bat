@echo off
REM Regenerate gRPC stubs from proto\nexus.proto. Run from the Nexus-AI folder with the venv active.
REM Needs: pip install grpcio-tools==1.76.0
REM        go install google.golang.org/protobuf/cmd/protoc-gen-go@v1.36.11
REM        go install google.golang.org/grpc/cmd/protoc-gen-go-grpc@v1.5.1   (both on PATH via %%USERPROFILE%%\go\bin)
python -m grpc_tools.protoc -I proto --python_out=ai-engine --grpc_python_out=ai-engine proto\nexus.proto || exit /b 1
pushd backend-go
python -m grpc_tools.protoc -I ..\proto --go_out=. --go-grpc_out=. ..\proto\nexus.proto || (popd & exit /b 1)
popd
echo stubs regenerated
