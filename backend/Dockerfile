FROM python:3.14.5-trixie
ENV APP_HOME=/app

WORKDIR ${APP_HOME}

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY ./ .

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser ${APP_HOME}
USER appuser

EXPOSE 8000

ENTRYPOINT ["fastapi", "run", "main.py"]
