FROM python:3.11-slim

# Imagem mínima do ensaio: só a stdlib e o guard real do produto
# (backend/db_guard.py é copiado pelo harness antes do build).
WORKDIR /app
COPY app.py db_guard.py ./

ENTRYPOINT ["python", "app.py"]
CMD ["count"]
