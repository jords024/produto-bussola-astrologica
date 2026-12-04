"""
Script de migração: Adição de colunas de atividade/suspensão em `users` e revogação em `user_invites`.
Executa DDL idempotente para PostgreSQL e SQLite (também aplicado automaticamente via `ensure_schema` no startup).
"""
import os
import sys
from sqlalchemy import inspect, text

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from database import engine


NEW_COLUMNS = [
    ("users", "last_seen_at", "TIMESTAMP NULL"),
    ("users", "suspended_at", "TIMESTAMP NULL"),
    ("users", "suspension_reason", "TEXT NULL"),
    ("user_invites", "revoked_at", "TIMESTAMP NULL"),
    ("user_invites", "revoked_reason", "TEXT NULL"),
]


def migrate():
    inspector = inspect(engine)
    is_pg = engine.dialect.name == "postgresql"

    with engine.begin() as conn:
        for table_name, col_name, col_def in NEW_COLUMNS:
            existing = {c["name"] for c in inspector.get_columns(table_name)}
            if col_name in existing:
                continue
            if_not_exists = "IF NOT EXISTS " if is_pg else ""
            conn.execute(
                text(f'ALTER TABLE "{table_name}" ADD COLUMN {if_not_exists}"{col_name}" {col_def}')
            )
    print("Migração concluída com sucesso: colunas de atividade, suspensão e revogação verificadas/criadas.")


if __name__ == "__main__":
    migrate()
