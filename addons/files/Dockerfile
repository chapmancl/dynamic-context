# The addon image: the core host image plus the files module. Build with the core image as BASE_IMAGE.
ARG BASE_IMAGE=ghcr.io/chapmancl/dynamic-context:latest

FROM ${BASE_IMAGE} AS addon

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install . \
    && python -m pip check \
    && cd / && rm -rf /build

WORKDIR /app
ENV PYTHONUNBUFFERED=1
ENV FASTMCP_STATELESS_HTTP=1
ENV FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=false

EXPOSE 8000
CMD ["dynamic-mcp", "serve"]

FROM addon AS tests

COPY tests ./tests

CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
