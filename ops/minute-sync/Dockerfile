FROM golang:1.26-alpine AS build
WORKDIR /src
ARG GOPROXY=https://proxy.golang.org,direct
COPY go.mod go.sum ./
RUN go mod download
COPY main.go ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /minute-sync .

FROM scratch
COPY --from=build /minute-sync /minute-sync
USER 10001:10001
ENTRYPOINT ["/minute-sync"]
CMD ["-watch"]
