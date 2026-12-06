FROM python:3.13-alpine

# docker-cli only: the receiver shells out to `docker exec` against the host
# daemon (via the mounted /var/run/docker.sock) to run musegadget.
RUN apk add --no-cache docker-cli

WORKDIR /app
COPY receiver.py .
EXPOSE 8080
CMD ["python3", "receiver.py"]
