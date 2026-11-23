FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 WORKBENCH_DATA_DIR=/data
WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY ["workbench_server.py", "facebook_search.py", "海外获客试点原型.html", "./"]
USER 10001:10001
EXPOSE 8765
CMD ["python", "workbench_server.py"]
