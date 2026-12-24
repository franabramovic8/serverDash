FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY server.py /app/server.py
COPY static/ /app/static/
USER 994:982
EXPOSE 8443
ENTRYPOINT ["python3", "/app/server.py"]

