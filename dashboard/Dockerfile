FROM python:3.12-slim
WORKDIR /app
COPY app.py .
ENV PORT=8080 DATA_DIR=/data
RUN mkdir -p /data
EXPOSE 8080
CMD ["python", "app.py"]
