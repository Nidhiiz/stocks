from py5paisa import FivePaisaClient
import json
import os
import base64
import time
import logging
from datetime import datetime
import pyotp

logger = logging.getLogger(__name__)

# ── Credentials import with clear error if file is missing on server ──────────
try:
    from credentials import CRED, CLIENT_CODE, PIN, TOTP_SECRET
except ImportError as _cred_err:
    logger.error(
        "[auth_manager] CRITICAL: credentials.py not found! "
        "Copy credentials.py to the backend/ folder on the server. Error: %s", _cred_err
    )
    CRED = CLIENT_CODE = PIN = TOTP_SECRET = None

# Use absolute path so uvicorn (which may run from any working dir) always finds the right file.
# token_data.json lives next to this auth_manager.py file, inside the backend/ folder.
TOKEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token_data.json")
ROOT_TOKEN_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "token_data.json")

def _is_token_expired(access_token: str) -> bool:
    """Check if JWT access_token is expired (with 60-second safety margin)."""
    if not access_token:
        return True
    try:
        parts = access_token.split(".")
        if len(parts) >= 2:
            payload_b64 = parts[1]
            payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
            payload_json = base64.b64decode(payload_b64).decode("utf-8")
            payload = json.loads(payload_json)
            exp = payload.get("exp")
            if exp and time.time() > (float(exp) - 60):
                return True
            return False
    except Exception:
        pass
    return False

def save_token(access_token, client_code):
    """Token ko file mein save karo"""
    data = {
        "access_token": access_token,
        "client_code": client_code,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    }
    with open(TOKEN_FILE, 'w') as f:
        json.dump(data, f)
    # Also keep root token_data.json in sync if root dir exists
    try:
        if os.path.exists(os.path.dirname(ROOT_TOKEN_FILE)):
            with open(ROOT_TOKEN_FILE, 'w') as f_root:
                json.dump(data, f_root)
    except Exception:
        pass
    print(f"[OK] Token saved at {data['timestamp']}")

def load_token():
    """Saved token load karo"""
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, 'r') as f:
            data = json.load(f)
        return data.get("access_token"), data.get("client_code")
    return None, None

def login_and_save():
    """TOTP se login karo aur token save karo"""
    if not TOTP_SECRET or not CLIENT_CODE or not PIN or not CRED:
        err = "credentials.py is missing or incomplete on this machine. Copy it to backend/."
        logger.error("[auth_manager] %s", err)
        raise RuntimeError(err)

    client = FivePaisaClient(cred=CRED)

    # TOTP generate karo
    totp = pyotp.TOTP(TOTP_SECRET)
    current_totp = totp.now()
    logger.info("[auth_manager] Generated TOTP (first 2 digits): %s** | UTC epoch: %.0f",
                current_totp[:2], time.time())

    logger.info("[auth_manager] Calling get_totp_session for client_code=%s", CLIENT_CODE)
    try:
        client.get_totp_session(CLIENT_CODE, current_totp, PIN)
    except Exception as e:
        logger.error("[auth_manager] get_totp_session raised exception: %s", e, exc_info=True)
        raise

    # Token fetch karo
    access_token = client.get_access_token()

    if access_token:
        save_token(access_token, CLIENT_CODE)
        logger.info("[auth_manager] Login successful! Token saved.")
        return client
    else:
        logger.error(
            "[auth_manager] Login FAILED — get_access_token() returned None. "
            "Possible causes: (1) TOTP rejected due to server clock skew, "
            "(2) Wrong PIN/CLIENT_CODE, (3) 5paisa API returning empty response."
        )
        return None

def get_client(force_refresh: bool = False):
    """Saved token se client banao ya naya login karo"""
    access_token, client_code = load_token()
    
    if not force_refresh and access_token and client_code and not _is_token_expired(access_token):
        print("Using saved token...")
        client = FivePaisaClient(cred=CRED)
        client.set_access_token(access_token, client_code)
        return client
    else:
        print("Saved token expired or missing. Logging in...")
        return login_and_save()

if __name__ == "__main__":
    
    client = login_and_save()
    if client:
        # Test karo
        req_list = [{"Exch": "N", "ExchType": "C", "ScripData": "RELIANCE_EQ"}]
        print(client.fetch_market_feed_scrip(req_list))
