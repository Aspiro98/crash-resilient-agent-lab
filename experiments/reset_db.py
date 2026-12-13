"""Drop everything and re-apply the schema (clean-database reset between experiment runs)."""
import os

from runner.db import connect

SCHEMA = os.path.join(os.path.dirname(__file__), "..", "sql", "001_schema.sql")


def main() -> None:
    conn = connect()
    conn.execute("DROP SCHEMA public CASCADE")
    conn.execute("CREATE SCHEMA public")
    with open(SCHEMA) as f:
        conn.execute(f.read())
    print("database reset")


if __name__ == "__main__":
    main()
