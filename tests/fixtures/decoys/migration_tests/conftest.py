from sqlalchemy import text


def count_rows(conn, table: str) -> int:
    # DECOY: test helper with a trusted, hard-coded table name.
    return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
