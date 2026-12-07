FROM scratch AS certs

FROM golang:1.23-alpine AS build
ARG GOPROXY=https://proxy.golang.org,direct
ENV GOPROXY=$GOPROXY
RUN apk add --no-cache git ca-certificates
COPY --from=certs / /usr/local/share/ca-certificates/
RUN update-ca-certificates
ARG CMD
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/tool ./${CMD}

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/tool /app/tool
USER nonroot:nonroot
ENTRYPOINT ["/app/tool"]
