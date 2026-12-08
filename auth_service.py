import os
import bcrypt
import secrets
from datetime import datetime, timedelta, timezone
from jose import jwt
from backend.database import SessionLocal
from backend.models import Account, PasswordReset

SECRET_KEY = os.getenv("SECRET_KEY", "your-secret-key-change-me")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7   # 7 days
RESET_TOKEN_EXPIRE_MINUTES = int(os.getenv("RESET_TOKEN_EXPIRE_MINUTES", "60"))  # default 60 mins (1 hour)

# ── Password hashing ────────────────────────────────────────────
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))

# ── Token handling ──────────────────────────────────────────────
def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    expire = now_utc + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    if "sub" in to_encode:
        to_encode["sub"] = str(to_encode["sub"])
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

# ── Account management ──────────────────────────────────────────
def get_account_by_email(email: str):
    db = SessionLocal()
    try:
        clean_email = (email or "").strip().lower()
        return db.query(Account).filter(Account.email == clean_email).first()
    finally:
        db.close()

def create_account(email: str, password: str, display_name: str = "") -> Account:
    db = SessionLocal()
    try:
        clean_email = (email or "").strip().lower()
        account = Account(
            email=clean_email,
            password_hash=hash_password(password),
            display_name=(display_name or "").strip() or clean_email.split('@')[0]
        )
        db.add(account)
        db.commit()
        db.refresh(account)
        return account
    finally:
        db.close()

def verify_account(email: str, password: str):
    clean_email = (email or "").strip().lower()
    account = get_account_by_email(clean_email)
    if not account:
        return None
    if not verify_password(password, account.password_hash):
        return None
    return account

def change_password(account_id: int, old_password: str, new_password: str) -> bool:
    db = SessionLocal()
    try:
        account = db.query(Account).filter(Account.id == account_id).first()
        if not account:
            return False
        if not verify_password(old_password, account.password_hash):
            return False
        account.password_hash = hash_password(new_password)
        db.commit()
        return True
    finally:
        db.close()

def update_display_name(account_id: int, new_name: str):
    db = SessionLocal()
    try:
        account = db.query(Account).filter(Account.id == account_id).first()
        if account:
            account.display_name = new_name
            db.commit()
    finally:
        db.close()

# ── Password reset tokens ───────────────────────────────────────
def create_password_reset_token(account_id: int, expire_minutes: int = RESET_TOKEN_EXPIRE_MINUTES) -> str:
    """Creates a new password reset token with specified expiry (default 60 minutes)."""
    db = SessionLocal()
    try:
        token = secrets.token_urlsafe(32)
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        expires = now_utc + timedelta(minutes=max(10, expire_minutes))
        reset = PasswordReset(account_id=account_id, token=token, expires_at=expires, used=False)
        db.add(reset)
        db.commit()
        return token
    finally:
        db.close()

def check_reset_token(token: str) -> tuple[bool, str]:
    """Check if token is valid without consuming it."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return False, "No reset token provided."
    db = SessionLocal()
    try:
        reset = db.query(PasswordReset).filter(PasswordReset.token == clean_tok).first()
        if not reset:
            return False, "This reset link was not found. If you recently reset the database or switched servers, please request a new link."
        if reset.used:
            return False, "This reset link has already been used. Please request a new password reset."
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        if reset.expires_at <= now_utc:
            return False, f"This reset link has expired (links are valid for {RESET_TOKEN_EXPIRE_MINUTES} minutes). Please request a new one."
        return True, "Valid"
    finally:
        db.close()

def verify_reset_token(token: str) -> tuple[int | None, str]:
    """Verify and consume the token if valid."""
    clean_tok = (token or "").strip()
    if not clean_tok:
        return None, "No reset token provided."
    db = SessionLocal()
    try:
        reset = db.query(PasswordReset).filter(PasswordReset.token == clean_tok).first()
        if not reset:
            return None, "This reset link was not found. If you recently reset the database or switched servers, please request a new link."
        if reset.used:
            return None, "This reset link has already been used. Please request a new password reset."
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        if reset.expires_at <= now_utc:
            return None, f"This reset link has expired (links are valid for {RESET_TOKEN_EXPIRE_MINUTES} minutes). Please request a new one."
        reset.used = True
        db.commit()
        return reset.account_id, "Success"
    finally:
        db.close()