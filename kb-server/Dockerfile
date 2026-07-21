FROM python:3.11-slim

WORKDIR /app

# 系统依赖：build-essential 给编译扩展（lxml/PyMuPDF 等），libffi 给 cffi；保持镜像精简。
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libffi-dev libxml2-dev libxslt1-dev libgl1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY src /app/src
COPY conf /app/conf

ENV PYTHONPATH=/app/src \
    FLASK_ENV=dev \
    LOG_NAME=kb-server \
    TZ=Asia/Shanghai

EXPOSE 10090

CMD ["gunicorn", "-w", "5", "-k", "gevent", "--timeout", "1810", "-b", "0.0.0.0:10090", "src.wsgi:application"]