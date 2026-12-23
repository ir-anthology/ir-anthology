FROM adfreiburg/qlever:commit-6c5861a652
ENV APP_HOME=/app
ENV DATA_PATH=${APP_HOME}/data

WORKDIR ${APP_HOME}

# The base image has no pip and runs as the non-root user "qlever", so the Python
# packages go into a virtual environment (python3-venv comes with the image's pipx).
COPY requirements.txt .
RUN python3 -m venv .venv && .venv/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH=${APP_HOME}/.venv/bin:${PATH}

RUN mkdir -p ${DATA_PATH}

COPY --chown=qlever:qlever ./ .

# 7016: SPARQL (QLever). 7017: manager API, for the backend only — don't expose publicly.
EXPOSE 7016 7017

COPY --chmod=777 run_qlever.sh .

ENTRYPOINT ["./run_qlever.sh"]
