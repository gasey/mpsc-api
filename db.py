import os
import psycopg2
import psycopg2.extras

DB_DSN = os.environ.get(
    "MPSC_DB_DSN",
    "host=localhost dbname=mpsc_study user=mpsc_user password={}".format(
        os.environ.get("MPSC_DB_PASSWORD", "")
    ),
)


def get_conn():
    return psycopg2.connect(DB_DSN)


def dict_cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
