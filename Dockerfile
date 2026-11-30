FROM rust:1-bookworm AS build
WORKDIR /src
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/src ./src
RUN cargo build --release --locked && mkdir /data && chown 65532:65532 /data

FROM gcr.io/distroless/cc-debian12:nonroot
COPY --from=build /data /data
COPY --from=build /src/target/release/advent-notice /usr/local/bin/advent-notice
ENV STATE_DIR=/data
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/advent-notice"]
