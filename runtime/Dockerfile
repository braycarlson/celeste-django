FROM celeste-base AS root
ARG SOURCE_DATE_EPOCH=1767225600
RUN apt-get update \
    && SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH}" apt-get install -y --no-install-recommends \
        postgresql-common \
    && sed -i "s/^#* *create_main_cluster *=.*/create_main_cluster = false/" \
        /etc/postgresql-common/createcluster.conf \
    && SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH}" apt-get install -y --no-install-recommends \
        postgresql \
        rabbitmq-server \
        redis-server \
    && rm -rf /var/lib/apt/lists/* \
    && celeste-normalize

FROM celeste-ext4 AS ext4
ARG RUNTIME_EPOCH=1767225600
ARG RUNTIME_UUID=0d3b9e8a-6c41-4f7e-9a2d-5b8c1e7f3a60
ARG RUNTIME_HASH_SEED=7e2a4c91-3b5d-4f68-8c0e-1d9f6a2b4c73
COPY --from=root / /rootfs/
RUN celeste-ext4 /rootfs /runtime.ext4 2G "${RUNTIME_UUID}" "${RUNTIME_HASH_SEED}" "${RUNTIME_EPOCH}"

FROM scratch
COPY --from=ext4 /runtime.ext4 /runtime.ext4
