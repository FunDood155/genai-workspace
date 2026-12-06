"""Provision the dedicated login after applying the migrations to an isolated DB."""
import getpass
import sys

import psycopg
from psycopg import sql

if len(sys.argv) != 2 or sys.argv[1] != "--local":
    raise SystemExit("Usage: python scripts/provision_backend.py --local")

password = getpass.getpass("New workspace_backend password (URL-safe, 24+ characters): ")
if len(password) < 24 or not password.isascii() or not all(c.isalnum() or c in "_-" for c in password):
    raise SystemExit("Use at least 24 URL-safe characters.")
with psycopg.connect("postgresql://postgres:postgres@127.0.0.1:55422/postgres") as conn:
    conn.execute(sql.SQL("alter role workspace_backend login password {}").format(sql.Literal(password)))
print("Backend login enabled for the local database.")
