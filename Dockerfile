FROM rust:1-bookworm AS build
WORKDIR /src
COPY rust/Cargo.toml rust/Cargo.lock ./
COPY rust/src ./src
RUN cargo build --release --locked && mkdir /data && touch /data/.keep

FROM gcr.io/distroless/cc-debian12:nonroot
# Set ownership in the final image so Docker initializes the volume for the runtime UID.
COPY --from=build --chown=65532:65532 /data /data
COPY --from=build /src/target/release/advent-notice /usr/local/bin/advent-notice
ENV STATE_DIR=/data
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/advent-notice"]
