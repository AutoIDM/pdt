FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim@sha256:c6596cb2d83b5631eadfed47fc0e764ff04410627982464a773739d93a8a23a6
RUN pip uninstall -y --root-user-action=ignore pip
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --user-group --create-home pdt \
    && mkdir -p /workspace/APP_NAME && chown -R pdt:pdt /workspace
USER pdt
COPY --chown=pdt:pdt .pdt-lifecycle /opt/pdt-lifecycle
RUN uv sync --script /opt/pdt-lifecycle/pdt/lifecycle.py
WORKDIR /workspace/APP_NAME
ENV PDT_PROJECT=/workspace NO_COLOR=1 DBT_USE_COLORS=false PYTHONUNBUFFERED=1
COPY --chown=pdt:pdt APP_NAME/run.py .
RUN uv sync --script run.py && rm -rf "$(uv python dir)"/*/lib/python*/site-packages/pip*
COPY --chown=pdt:pdt . /workspace
RUN uv run --script run.py --install-only
ENTRYPOINT ["sh", "-c", "stop() { kill -s $1 $pid; wait $pid; finish $?; }; finish() { echo \"pdt: exit $1\"; exit $1; }; trap \"stop TERM\" TERM; trap \"stop INT\" INT; uv run --script /opt/pdt-lifecycle/pdt/lifecycle.py -- uv run --script run.py & pid=$!; wait $pid; finish $?"]
