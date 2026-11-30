FROM postgres:16-bookworm@sha256:5264710be20f409750ac6dc4e5706dcef929c87e241605463f0f9aefa932a8d9 AS verified-gosu
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates gnupg wget \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) digest=b1892636c281590f34bc63c1118f058cd9de66c4ea463772e3909672d8b302ac ;; \
      arm64) digest=c216cb762520edb5ab0acb21cb9bc4bcc5f1544d365e8952a21514f04ea233ee ;; \
      armel) digest=ca4f323a39e07fdd8acc3c2328aff0d7443926e29f0c9e8c377e98a1aae5f6a0 ;; \
      armhf) digest=02f58cb01be8cbd981d4850c59ee3249b1039af3b2d43c44e950f90bf18ae0ac ;; \
      i386) digest=b56e93908909dcf237007fa4fd8897f2e5234e37105a4de978919261d1078d64 ;; \
      loong64) digest=dbc6b7961d7324667147890a80525deac09d7ddf98b136c7709d89e4a414aff4 ;; \
      mips64el) digest=acd9c5580ddadf74359c9d02065648f05dc93b12a4f7b6e117aad86c320d9b4e ;; \
      ppc64el) digest=3f6eb5dc781486e68d2c0e9cad69fa3439960490b6952829fac9a407b0b46043 ;; \
      riscv64) digest=3deb272b39c36ecfb27d3e374a97fa881f905a6b8f0569fa73f2794bad652998 ;; \
      s390x) digest=5a86697a2322a04d20e1e5cad5e785b43286e65bb5d74611be38acbc65bad8f4 ;; \
      *) printf 'Unsupported gosu architecture\n' >&2; exit 1 ;; \
    esac; \
    wget -q -O /tmp/gosu "https://github.com/tianon/gosu/releases/download/1.20/gosu-$arch"; \
    wget -q -O /tmp/gosu.asc "https://github.com/tianon/gosu/releases/download/1.20/gosu-$arch.asc"; \
    printf '%s  /tmp/gosu\n' "$digest" | sha256sum -c -; \
    export GNUPGHOME=/tmp/gosu-keyring; \
    mkdir -m 0700 "$GNUPGHOME"; \
    wget -q -O /tmp/gosu.key https://keys.openpgp.org/vks/v1/by-fingerprint/B42F6819007F00F88E364FD4036A9C25BF357DD4; \
    gpg --batch --import /tmp/gosu.key >/dev/null 2>&1; \
    status="$(gpg --batch --status-fd 1 --verify /tmp/gosu.asc /tmp/gosu 2>/dev/null)"; \
    printf '%s\n' "$status" | awk -v expected=B42F6819007F00F88E364FD4036A9C25BF357DD4 '$2 == "VALIDSIG" && ($3 == expected || $NF == expected) { valid=1 } END { exit !valid }'; \
    install -m 0755 /tmp/gosu /usr/local/bin/gosu; \
    gosu --version; \
    gosu nobody true

FROM postgres:16-bookworm@sha256:5264710be20f409750ac6dc4e5706dcef929c87e241605463f0f9aefa932a8d9
RUN apt-get update \
    && apt-get install -y --only-upgrade --no-install-recommends \
        libpam-modules libpam-modules-bin libpam-runtime libpam0g zlib1g \
    && rm -rf /var/lib/apt/lists/*
COPY --from=verified-gosu /usr/local/bin/gosu /usr/local/bin/gosu
