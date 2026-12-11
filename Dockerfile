FROM python:3.12-alpine

WORKDIR /app
COPY app.py index.html share.html share_pw.html ./

ENV CLOUDNEST_ROOT=/data/files \
    CLOUDNEST_DB=/data/data.db \
    CLOUDNEST_TRASH=/data/trash

VOLUME ["/data"]
EXPOSE 5212

CMD ["python3", "app.py"]
