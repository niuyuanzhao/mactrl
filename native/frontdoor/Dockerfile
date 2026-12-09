FROM golang:1.22-bookworm AS build
WORKDIR /src
COPY go.mod *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /frontdoor .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /frontdoor /frontdoor
USER nonroot:nonroot
EXPOSE 9223
ENTRYPOINT ["/frontdoor"]
CMD ["serve"]
