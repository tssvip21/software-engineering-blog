FROM caddy:2-alpine@sha256:78bd35025c7ba85961dd149ae670315129954e77abe2383ac47c89106b35ade9
RUN apk upgrade --no-cache libcrypto3 libssl3 zlib
