FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY --chmod=0444 usagelimits/__init__.py \
     usagelimits/__main__.py \
     usagelimits/auth.py \
     usagelimits/codex.py \
     usagelimits/organization.py \
     usagelimits/protocol.py \
     usagelimits/server.py \
     /app/usagelimits/
RUN chmod 0755 /app/usagelimits
USER 10001:10001
EXPOSE 8765
CMD ["python", "-m", "usagelimits"]
