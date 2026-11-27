FROM golang:1.25-alpine AS builder
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/nexus-gateway .

FROM alpine:3.20
RUN adduser -D -H gateway
COPY --from=builder /out/nexus-gateway /usr/local/bin/nexus-gateway
USER gateway
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=3 CMD wget -qO- http://localhost:8080/healthz >/dev/null || exit 1
CMD ["nexus-gateway"]
