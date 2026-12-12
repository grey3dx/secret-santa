FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PROXY_DB=/data/proxy.sqlite3
WORKDIR /app
COPY email_proxy.py /app/email_proxy.py
COPY generator.py /app/generator.py
COPY mailtemplate.html /app/mailtemplate.html
COPY proxy_templates /app/proxy_templates
RUN groupadd --gid 10001 relay && useradd --uid 10001 --gid relay --home-dir /app --no-create-home relay \
    && mkdir /data && chown relay:relay /data
USER relay
CMD ["python", "email_proxy.py", "serve"]
