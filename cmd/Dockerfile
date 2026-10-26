FROM golang:1.23-alpine AS build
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
