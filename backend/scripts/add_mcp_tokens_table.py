"""
Script idempotente de migração para criar a tabela `mcp_tokens`.
Pode ser executado manualmente ou via ensure_schema no startup.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import engine
from models.models import Base
from services.schema_sync import ensure_schema


def run_migration() -> None:
    added = ensure_schema(engine, Base)
    print(f"Sincronização de schema concluída. Alterações aplicadas: {added}")


if __name__ == "__main__":
    run_migration()
