# The devcontainer only: Bazel builds the production image (//:image).
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc

# apko.yaml lists the packages; the lock has the exact versions.
COPY .devcontainer/apko.lock.json /tmp/
# hadolint ignore=DL3018,SC2086
RUN packages=$(awk -F'"' -v arch="$(apk --print-arch)" ' \
        $2 == "name" { name = $4 } \
        $2 == "version" { version = $4 } \
        $2 == "architecture" && $4 == arch && name !~ "/" { print name "=" version }' /tmp/apko.lock.json) \
 && echo https://packages.wolfi.dev/os > /etc/apk/repositories \
 && apk add --no-cache $packages \
 && rm /tmp/apko.lock.json \
 && sed -i '/^root:/s#[^:]*$#/bin/bash#' /etc/passwd

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# The renderer loads this font at import. Keep in step with MODULE.bazel.
ADD --chmod=644 --checksum=sha256:22b0065da3c51dd7bfddb006bd2cd805d619954479f034a2df88ef7ce4898d4c \
    https://github.com/stgiga/UnifontEX/releases/download/15.1jan23morePona/UnifontExMono.ttf \
    /usr/share/fonts/truetype/unifontex/unifontex.ttf

# aqua installs uv and bazel, as pinned in aqua.yaml.
ENV AQUA_ROOT_DIR=/opt/aqua \
    AQUA_GLOBAL_CONFIG=/app/aqua.yaml \
    PATH=/app/.venv/bin:/opt/aqua/bin:$PATH
WORKDIR /app
COPY aqua.yaml aqua-checksums.json ./
RUN case "$(uname -m)" in \
      x86_64) arch=amd64 sum=3b0b97bf537eb3d538687b9817af1c58bed8d7ccbf61bf97d5ab62884185aef4 ;; \
      aarch64) arch=arm64 sum=cdc2dafc131a7166d900597116b93be5602a57772e87708fada24dace6682b61 ;; \
    esac \
 && curl -fsSL -o /tmp/aqua.tgz "https://github.com/aquaproj/aqua/releases/download/v2.66.7/aqua_linux_$arch.tar.gz" \
 && echo "$sum  /tmp/aqua.tgz" | sha256sum -c \
 && mkdir -p /usr/local/bin \
 && tar -xzf /tmp/aqua.tgz -C /usr/local/bin aqua \
 && rm /tmp/aqua.tgz \
 && aqua install --all

# Use this venv for the checkout mounted in /workspaces too.
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache

COPY .devcontainer/starship.toml /root/.config/starship.toml
# hadolint ignore=SC2016
RUN printf '%s\n' 'eval "$(starship init bash)"' 'export EDITOR=vim' 'set -o vi' >> /root/.bashrc
