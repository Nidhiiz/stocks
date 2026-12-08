import sys
import os
import argparse

# Add project root to sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.database import SessionLocal, engine, Base
from backend.models import Account, User
from backend.services.auth_service import hash_password, create_account, get_account_by_email
from backend.services.email_service import send_password_reset_email


def list_accounts():
    print("\n--- Registered Accounts and Users ---")
    db = SessionLocal()
    try:
        accounts = db.query(Account).order_by(Account.id).all()
        if not accounts:
            print("No accounts found in current database.")
            scan_other_databases()
            return
        for acc in accounts:
            users = db.query(User).filter(User.account_id == acc.id).all()
            user_list = ", ".join([f"{u.username} ({u.broker})" for u in users]) or "No portfolio users linked"
            role_name = getattr(acc, 'role', 'master')
            print(f"Account ID: {acc.id} | Email: {acc.email} | Display Name: {acc.display_name} | Role: {role_name}")
            print(f"   |-- Portfolio Users: {user_list}")
        print("-----------------------------------\n")
    finally:
        db.close()


def set_password(email: str, new_password: str):
    email_clean = email.strip().lower()
    db = SessionLocal()
    try:
        account = db.query(Account).filter(Account.email == email_clean).first()
        if not account:
            print(f"Error: Account with email '{email_clean}' not found in database.")
            print("Tip: Run 'python server_account_tool.py list' to see all accounts, or 'create-account' to create it.")
            return False
        
        account.password_hash = hash_password(new_password)
        db.commit()
        print(f"SUCCESS: Password for '{account.email}' (ID: {account.id}) has been updated!")
        print("You can now log in at https://stocks.goldilocks-tech.com with your new password.")
        return True
    finally:
        db.close()


def create_new_account(email: str, password: str, display_name: str = ""):
    email_clean = email.strip().lower()
    db = SessionLocal()
    try:
        existing = db.query(Account).filter(Account.email == email_clean).first()
        if existing:
            print(f"Account '{email_clean}' already exists (ID: {existing.id}).")
            print("Use 'set-password' if you want to change its password.")
            return
        
        acc = create_account(email_clean, password, display_name or email_clean.split('@')[0])
        print(f"SUCCESS: Account created with ID: {acc.id}, Email: {acc.email}")
        
        # Check if default portfolio user exists
        default_user = db.query(User).filter(User.account_id == acc.id).first()
        if not default_user:
            new_u = User(username=acc.display_name or "Default", broker="5paisa", account_id=acc.id)
            db.add(new_u)
            db.commit()
            print(f"Created default portfolio user: {new_u.username} for Account ID: {acc.id}")
    finally:
        db.close()


def test_email_sending(to_email: str):
    email_clean = to_email.strip().lower()
    print(f"Attempting to send a test reset email to {email_clean}...")
    test_url = "https://stocks.goldilocks-tech.com/?reset_token=test_token_12345"
    ok = send_password_reset_email(email_clean, test_url)
    if ok:
        print(f"SUCCESS: Test email successfully sent to {email_clean}!")
        print("Check your inbox (and spam folder) for the test reset email.")
    else:
        print(f"FAILED: Could not send test email to {email_clean}.")
        print("Check server outbound firewall rules or verify SMTP credentials in .env.")


def scan_other_databases():
    from backend.database import DB_USER, DB_PASSWORD_ENCODED, DB_HOST, DB_PORT, DB_NAME
    from sqlalchemy import create_engine, text
    db = SessionLocal()
    try:
        current_count = db.query(Account).count()
    except Exception:
        current_count = 0
    finally:
        db.close()

    print(f"\n[DB Scan] Current DB in .env is: `{DB_NAME}` ({current_count} account(s)).")
    print("[DB Scan] Searching for accounts across all MySQL databases on this server...")
    url = f"mysql+pymysql://{DB_USER}:{DB_PASSWORD_ENCODED}@{DB_HOST}:{DB_PORT}"
    try:
        eng = create_engine(url)
        with eng.connect() as conn:
            dbs = [row[0] for row in conn.execute(text("SHOW DATABASES"))]
            found = []
            for d in dbs:
                if d in ('information_schema', 'mysql', 'performance_schema', 'sys'):
                    continue
                try:
                    count = conn.execute(text(f"SELECT count(*) FROM `{d}`.accounts")).scalar()
                    if count and count > 0:
                        accs = conn.execute(text(f"SELECT id, email, display_name FROM `{d}`.accounts")).fetchall()
                        found.append((d, count, accs))
                except Exception:
                    pass

            if found:
                print("\n=======================================================")
                print(">>> ACCOUNTS FOUND IN MYSQL DATABASES:")
                for d, count, accs in found:
                    is_current = " [ACTIVE in .env]" if d == DB_NAME else ""
                    print(f"  * Database `{d}`{is_current}: {count} account(s):")
                    for aid, aemail, aname in accs:
                        print(f"      - ID {aid}: {aemail} (Display: {aname})")
                print("=======================================================\n")
                other_dbs = [d for d, _, _ in found if d != DB_NAME]
                if other_dbs:
                    print("  ==> IF YOUR OLD DATA IS IN ANOTHER DATABASE:")
                    print(f"      1. Open your .env file on the server (nano .env)")
                    print(f"      2. Change: DB_NAME={other_dbs[0]}")
                    print(f"      3. Run 'python server_account_tool.py list' again to verify!\n")
            else:
                print("\n[DB Scan] No accounts found in any database on this MySQL server.")
                print("To create your 2 accounts in `portfolio_v2`, run:")
                print("  python server_account_tool.py create-account <email1> <password> --name \"1st acc\"")
                print("  python server_account_tool.py create-account <email2> <password> --name \"2nd acc\"\n")
    except Exception as e:
        print(f"Could not scan databases: {e}")


def check_db():
    print("Checking database schema and ensuring all tables/columns exist...")
    Base.metadata.create_all(bind=engine)
    print("All SQLAlchemy tables ensured.")
    list_accounts()


def main():
    parser = argparse.ArgumentParser(description="Portfolio Tracker - Server Account and DB Management Tool")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    subparsers.add_parser("list", help="List all registered accounts and portfolio users")
    subparsers.add_parser("check-db", help="Ensure database tables exist and list accounts")
    subparsers.add_parser("scan-dbs", help="Scan all MySQL databases to find existing accounts")

    set_pwd_p = subparsers.add_parser("set-password", help="Reset password for an existing account")
    set_pwd_p.add_argument("email", help="Account email address")
    set_pwd_p.add_argument("new_password", help="New password to set")

    create_p = subparsers.add_parser("create-account", help="Create a new account")
    create_p.add_argument("email", help="Account email address")
    create_p.add_argument("password", help="Password for the new account")
    create_p.add_argument("--name", default="", help="Display name (optional)")

    email_p = subparsers.add_parser("test-email", help="Send a test reset email via SMTP")
    email_p.add_argument("email", help="Destination email address")

    args = parser.parse_args()

    if args.command == "list":
        list_accounts()
    elif args.command == "set-password":
        set_password(args.email, args.new_password)
    elif args.command == "create-account":
        create_new_account(args.email, args.password, args.name)
    elif args.command == "test-email":
        test_email_sending(args.email)
    elif args.command == "check-db":
        check_db()
    elif args.command == "scan-dbs":
        scan_other_databases()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
