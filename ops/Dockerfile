FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /ops
COPY order-quotes/install.sql order-quotes/install.py sku-sort/sort_skus.py ./
# A new named volume inherits this directory mode. Each backup is private (0600).
RUN mkdir /backups && chmod 1777 /backups
USER 10001:10001
CMD ["python", "install.py"]
