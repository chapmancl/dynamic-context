FROM python:3.12-slim AS deps

# Comma-separated extras from pyproject.toml, for example aws, azure or aws,azure.
ARG CLOUD_EXTRA=aws
# Dependencies only, from pyproject.toml, so a code change does not reinstall them.
COPY pyproject.toml /tmp/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import os, tomllib; p = tomllib.load(open('/tmp/pyproject.toml', 'rb'))['project']; extras = [e.strip() for e in os.environ['CLOUD_EXTRA'].split(',') if e.strip()]; print('\n'.join(p['dependencies'] + [d for e in extras for d in p['optional-dependencies'][e]]))" > /tmp/requirements.txt \
    && python -m pip install -r /tmp/requirements.txt \
    && rm /tmp/pyproject.toml /tmp/requirements.txt

FROM python:3.12-slim AS wheel

WORKDIR /build
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install build "setuptools>=69" wheel
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m build --wheel --no-isolation --outdir /wheelhouse

FROM python:3.12-slim AS addon-wheels

# Comma-separated addon directory names under addons/, for example swarm or swarm,files.
# Each is its own package with its own pyproject.toml; only the listed ones are built.
ARG ADDONS=""
WORKDIR /build
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install build "setuptools>=69" wheel
COPY addons ./addons
RUN mkdir -p /addon-wheelhouse \
    && for name in $(echo "$ADDONS" | tr ',' ' '); do \
         name=$(echo "$name" | xargs); \
         [ -z "$name" ] && continue; \
         echo "Building addon: $name"; \
         python -m build --wheel --no-isolation --outdir /addon-wheelhouse "addons/$name"; \
       done

FROM deps AS package-tests

WORKDIR /app
RUN --mount=type=bind,from=wheel,source=/wheelhouse,target=/wheelhouse \
    python -m pip install --no-cache-dir --no-deps /wheelhouse/dynamic_mcp-*.whl \
    && python -m pip check
COPY tests ./tests
COPY Dockerfile docker-compose.yml ./

CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]

FROM deps AS mcp-host

# Same list as the addon-wheels build arg, so the installed wheels match what was built.
ARG ADDONS=""
WORKDIR /app
RUN --mount=type=bind,from=wheel,source=/wheelhouse,target=/wheelhouse \
    python -m pip install --no-cache-dir --no-deps /wheelhouse/dynamic_mcp-*.whl \
    && python -m pip check
RUN --mount=type=bind,from=addon-wheels,source=/addon-wheelhouse,target=/addon-wheelhouse \
    if [ -n "$ADDONS" ]; then \
      python -m pip install --no-cache-dir --no-deps /addon-wheelhouse/*.whl; \
    fi

ENV PYTHONUNBUFFERED=1
ENV FASTMCP_STATELESS_HTTP=1
ENV FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=false

EXPOSE 8000
CMD ["dynamic-mcp", "serve"]

FROM mcp-host AS setup

ENTRYPOINT ["dynamic-mcp", "setup"]