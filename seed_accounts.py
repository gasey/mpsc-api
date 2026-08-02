"""Seed the owner account + 3 admin/reviewer accounts. Run once."""
import secrets
import string

from db import get_conn
from auth import hash_password


def gen_password(n=14):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


ACCOUNTS = [
    ("user1", "user", "User 1"),
    ("user2", "user", "User 2"),
    ("gasey", "admin", "Owner"),
    ("admin1", "admin", "Reviewer 1"),
    ("admin2", "admin", "Reviewer 2"),
    ("admin3", "admin", "Reviewer 3"),
]


def main():
    conn = get_conn()
    cur = conn.cursor()
    created = []
    for username, role, display_name in ACCOUNTS:
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            print(f"skip {username}: already exists")
            continue
        password = gen_password()
        cur.execute(
            "INSERT INTO users (username, password_hash, role, display_name) VALUES (%s, %s, %s, %s)",
            (username, hash_password(password), role, display_name),
        )
        created.append((username, password, role))
    conn.commit()
    conn.close()

    print("\n=== CREATED ACCOUNTS (save these now, not stored anywhere else) ===")
    for username, password, role in created:
        print(f"  {username:10s}  {password:16s}  role={role}")


if __name__ == "__main__":
    main()
