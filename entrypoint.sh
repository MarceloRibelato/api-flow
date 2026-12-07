#!/bin/bash
set -e

echo "[$(date -Iseconds)] Entrypoint start (RUN_MIGRATIONS=${RUN_MIGRATIONS:-false}): $*"

if [ "$RUN_MIGRATIONS" = "true" ]; then
    echo "Executando migrações do banco de dados (Alembic)..."
    export PYTHONPATH=/app
    if ! alembic -c alembic.ini upgrade head; then
        echo "ERRO CRÍTICO: alembic upgrade head falhou. Abortando inicialização para evitar corrupção silenciosa do schema." >&2
        exit 1
    fi
    echo "Migrações do Alembic concluídas com sucesso!"
fi

exec "$@"
