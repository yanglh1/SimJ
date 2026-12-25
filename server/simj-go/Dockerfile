FROM golang:1.27.5 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download && go mod verify
COPY *.go schema.sql ./
RUN CGO_ENABLED=0 go test ./... && CGO_ENABLED=0 go build -trimpath -o /simj-go .
RUN mkdir /data && chown 65532:65532 /data

FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /simj-go /simj-go
COPY --from=build --chown=65532:65532 /data /data
USER 65532:65532
ENV SIMJ_BASE=/data SIMJ_HOST=0.0.0.0 TZ=UTC
EXPOSE 8787
ENTRYPOINT ["/simj-go"]
