import os
import logging
from email.message import EmailMessage
from email.utils import formataddr
from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from time import time
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from authlib.integrations.base_client.errors import OAuthError
try:
    from dotenv import load_dotenv
    env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    load_dotenv(env_path, override=True)
except Exception:
    pass

# Allow HTTP for local OAuth development
os.environ["AUTHLIB_INSECURE_TRANSPORT"] = "true"

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr
from authlib.integrations.httpx_client import AsyncOAuth2Client

from database import GmailSession, SessionLocal, get_db
from jose import jwe
from jose.exceptions import JWEError
from models import User
from mail_delivery import send_smtp, smtp_enabled
from security import hash_password, verify_password, create_access_token, get_current_user, get_session_claims

router = APIRouter()
logger = logging.getLogger(__name__)

def get_oauth_config():
    client_id     = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    redirect_uri  = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/auth/google/callback").strip()
    production_host = os.getenv("VERCEL_PROJECT_PRODUCTION_URL")
    if production_host and (not redirect_uri or urlsplit(redirect_uri).hostname in {"localhost", "127.0.0.1"}):
        redirect_uri = f"https://{production_host}/auth/google/callback"
    return client_id, client_secret, redirect_uri

class RegisterIn(BaseModel):
    name: str
    email: EmailStr
    password: str

class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    name: str
    email: str


async def send_welcome_email(email: str, name: str, sign_in_method: str):
    if email == "evaluator@credang.com" or not smtp_enabled():
        return

    _, _, redirect_uri = get_oauth_config()
    app_url = urljoin(redirect_uri, "/")
    message = EmailMessage()
    message["Subject"] = "Welcome to Credang Mail"
    message["From"] = formataddr(("Credang Mail", os.environ["SMTP_USER"]))
    message["To"] = email
    message.set_content(
        f"Hi {name or 'there'},\n\n"
        f"Your Credang Mail account is ready. Open {app_url} and {sign_in_method}.\n\n"
        "1. Upload your contacts as an Excel or CSV file.\n"
        "2. Add your campaign context and generate personalized emails.\n"
        "3. Review your messages, send them, and download the delivery report.\n\n"
        "The Credang Mail team\n"
    )
    try:
        await send_smtp(message)
    except Exception as error:
        logger.warning("Welcome email delivery failed (%s)", type(error).__name__)


@router.post("/register", response_model=TokenOut, status_code=201)
def register(data: RegisterIn, bg: BackgroundTasks, db: Session = Depends(get_db)):
    existing = db.query(User).filter(User.email == data.email).first()
    if existing:
        raise HTTPException(400, "Email already registered")
    user = User(email=data.email, name=data.name, hashed_password=hash_password(data.password))
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token({"sub": user.email})
    bg.add_task(send_welcome_email, user.email, user.name, "sign in with your registered email and password")
    return TokenOut(access_token=token, name=user.name or "", email=user.email)

@router.post("/login", response_model=TokenOut)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == form.username).first()
    if not user or not user.hashed_password or not verify_password(form.password, user.hashed_password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
    token = create_access_token({"sub": user.email})
    return TokenOut(access_token=token, name=user.name or "", email=user.email)

GOOGLE_STATE_COOKIE = "google_oauth_state"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
def get_gmail_token(session_id: str) -> str | None:
    _, secret, _ = get_oauth_config()
    with SessionLocal() as db:
        session = db.get(GmailSession, session_id)
        if not secret or not session or session.expires_at <= time():
            return None
        try:
            return jwe.decrypt(session.encrypted_token, sha256(secret.encode()).digest()).decode()
        except JWEError:
            return None


def google_result(redirect_uri, **params):
    app_url = urljoin(redirect_uri, "/")
    response = RedirectResponse(f"{app_url}#{urlencode(params)}", status_code=303)
    response.delete_cookie(GOOGLE_STATE_COOKIE, path="/auth/google/callback")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/google")
async def google_login(request: Request):
    client_id, client_secret, redirect_uri = get_oauth_config()
    callback_host = urlsplit(redirect_uri).hostname
    if callback_host and request.url.hostname != callback_host:
        return RedirectResponse(urljoin(redirect_uri, "/auth/google"))
    if not client_id or not client_secret:
        return google_result(redirect_uri, google_error="Google sign-in is not configured.")

    async with AsyncOAuth2Client(client_id=client_id, redirect_uri=redirect_uri) as client:
        uri, state = client.create_authorization_url(
            "https://accounts.google.com/o/oauth2/v2/auth",
            scope=f"openid email profile {GMAIL_SEND_SCOPE}",
            prompt="select_account consent",
        )

    response = RedirectResponse(uri)
    response.set_cookie(
        GOOGLE_STATE_COOKIE,
        state,
        max_age=600,
        httponly=True,
        secure=redirect_uri.startswith("https://"),
        samesite="lax",
        path="/auth/google/callback",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/google/callback")
async def google_callback(request: Request, bg: BackgroundTasks, db: Session = Depends(get_db)):
    client_id, client_secret, redirect_uri = get_oauth_config()
    expected_state = request.cookies.get(GOOGLE_STATE_COOKIE)
    state = request.query_params.get("state", "")
    if not expected_state or not compare_digest(state.encode(), expected_state.encode()):
        return google_result(redirect_uri, google_error="Google sign-in expired. Please try again.")

    if request.query_params.get("error") == "access_denied":
        return google_result(redirect_uri, google_error="Google sign-in was cancelled.")
    code = request.query_params.get("code")
    if not code or not client_id or not client_secret:
        return google_result(redirect_uri, google_error="Google sign-in could not be completed. Please try again.")

    try:
        async with AsyncOAuth2Client(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            token_endpoint_auth_method="client_secret_post",
            timeout=10,
        ) as client:
            google_token = await client.fetch_token("https://oauth2.googleapis.com/token", code=code)
            userinfo = await client.get("https://openidconnect.googleapis.com/v1/userinfo")
            userinfo.raise_for_status()
            info = userinfo.json()
    except (OAuthError, httpx.HTTPError, ValueError):
        return google_result(redirect_uri, google_error="Could not complete sign-in with Google. Please try again.")

    if not info.get("sub") or not info.get("email") or info.get("email_verified") is not True:
        return google_result(redirect_uri, google_error="Use a Google account with a verified email address.")
    if GMAIL_SEND_SCOPE not in google_token.get("scope", "").split():
        return google_result(redirect_uri, google_error="Allow Gmail sending when signing in with Google.")

    new_account = False
    user = db.query(User).filter(User.google_id == info["sub"]).first()
    if not user:
        user = db.query(User).filter(User.email == info["email"]).first()
        if user and (
            user.google_id
            or not (info["email"].lower().endswith("@gmail.com") or info.get("hd"))
        ):
            return google_result(redirect_uri, google_error="Sign in with your existing account credentials.")
        if user:
            user.google_id = info["sub"]
        else:
            user = User(email=info["email"], name=info.get("name", ""), google_id=info["sub"])
            db.add(user)
            new_account = True
        db.flush()

    claims = {"sub": user.email, "google_session": token_urlsafe(32)}
    db.query(GmailSession).filter(GmailSession.expires_at <= int(time())).delete()
    db.add(GmailSession(
        id=claims["google_session"],
        encrypted_token=jwe.encrypt(
            google_token["access_token"], sha256(client_secret.encode()).digest(),
            algorithm="dir", encryption="A256GCM",
        ).decode(),
        expires_at=int(time()) + int(google_token.get("expires_in", 3600)),
    ))
    db.commit()
    if new_account:
        bg.add_task(send_welcome_email, user.email, user.name, "choose Sign in with Google")
    return google_result(redirect_uri, token=create_access_token(claims))


@router.get("/me")
async def me(user: User = Depends(get_current_user), claims: dict = Depends(get_session_claims)):
    google_session = claims.get("google_session")
    return {
        "email": user.email,
        "name": user.name,
        "gmail_connected": bool(google_session and get_gmail_token(google_session)),
    }
