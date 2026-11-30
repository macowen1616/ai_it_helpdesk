from multiprocessing.dummy import connection
import os
import time
import secrets
import hashlib
import httpx
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from httpx import request
from email_validator import validate_email, EmailNotValidError

load_dotenv()
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel, EmailStr
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError

from .semantic_search import semantic_search
from .response_generator import generate_response
from .language_handler import translate_query_to_english
from .database import get_connection, initialize_database

app = FastAPI()


def send_password_reset_email(to_email: str, reset_url: str):
    api_key = os.getenv("RESEND_API_KEY")
    from_email = os.getenv("RESEND_FROM_EMAIL")

    if not api_key or not from_email:
        raise RuntimeError("Email service is not configured.")

    response = httpx.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        },
        json={
            "from": from_email,
            "to": [to_email],
            "subject": "Reset your Northstar Helpdesk password",
            "html": f"""
                <h2>Password Reset Request</h2>
                <p>We received a request to reset your Northstar Helpdesk password.</p>
                <p>Click the link below to create a new password:</p>
                <p>
                    <a href="{reset_url}">Reset My Password</a>
                </p>
                <p>This link expires in 30 minutes.</p>
                <p>If you did not request this, you can ignore this email.</p>
            """
        },
        timeout=15.0
    )

    response.raise_for_status()
    return response.json()


from pathlib import Path

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


@app.get("/")
def home():
    return FileResponse(FRONTEND_DIR / "login.html")


@app.get("/login.html")
def login_page():
    return FileResponse(FRONTEND_DIR / "login.html")

@app.get("/forgot-password.html")
def forgot_password_page():
    return FileResponse(FRONTEND_DIR / "forgot-password.html")

@app.get("/reset-password.html")
def reset_password_page():
    return FileResponse(FRONTEND_DIR / "reset-password.html")

@app.get("/register.html")
def register_page():
    return FileResponse(FRONTEND_DIR / "register.html")

@app.get("/index.html")
def dashboard_page():
    return FileResponse(FRONTEND_DIR / "index.html")

@app.on_event("startup")
def startup_event():
    initialize_database()

password_hasher = PasswordHasher()

def require_login(request: Request):
    if "user_id" not in request.session:
        raise HTTPException(
            status_code=401,
            detail="Please log in to access this resource."
        )

    user_id = request.session["user_id"]

    with get_connection() as connection:
        user = connection.execute(
            "SELECT is_active FROM users WHERE id = ?",
            (user_id,)
        ).fetchone()

    if user is None or not user["is_active"]:
        request.session.clear()
        raise HTTPException(
            status_code=403,
            detail="Your account is inactive. Contact an administrator."
        )

    return user_id

def require_admin(request: Request):
    user_id = require_login(request)

    with get_connection() as connection:
        user = connection.execute(
            "SELECT role FROM users WHERE id = ?",
            (user_id,)
        ).fetchone()

    if user is None or user["role"] != "admin":
        raise HTTPException(
            status_code=403,
            detail="Administrator access required."
        )

    return user_id

class LoginRequest(BaseModel):
    username: str
    password: str

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

class RegisterRequest(BaseModel):
    username: str
    email: EmailStr
    password: str

class TicketRequest(BaseModel):
    subject: str
    description: str
    category: str = "General"
    priority: str = "Normal"

class TicketStatusRequest(BaseModel):
    status: str

@app.post("/login")
def login(credentials: LoginRequest, request: Request):
    with get_connection() as connection:
        user = connection.execute(
            "SELECT * FROM users WHERE username = ?",
            (credentials.username.strip(),)
        ).fetchone()

    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Incorrect username or password."
        )
    if not user["is_active"]:
        raise HTTPException(
            status_code=403,
            detail="This account has been deactivated. Contact an administrator."
    )

    try:
        password_hasher.verify(
            user["password_hash"],
            credentials.password
        )
    except (VerifyMismatchError, VerificationError):
        raise HTTPException(
            status_code=401,
            detail="Incorrect username or password."
        )

    request.session.clear()
    request.session["user_id"] = user["id"]
    request.session["username"] = user["username"]
    request.session["role"] = user["role"]

    return {
        "message": "Login successful.",
        "username": user["username"],
       "role": user["role"]
    }   

@app.post("/register")
def register(account: RegisterRequest):
    username = account.username.strip()
    email = account.email.strip().lower()
    disposable_domains = {
        "mailinator.com",
        "tempmail.com",
        "guerrillamail.com",
        "10minutemail.com",
        "yopmail.com",
        "getnada.com"
    }

    email_domain = email.split("@")[-1]
    

    if email_domain in disposable_domains:
        raise HTTPException(
            status_code=400,
            detail="Disposable email addresses are not allowed."
        )

    if len(username) < 3:
        raise HTTPException(status_code=400, detail="Username must be at least 3 characters.")

    if len(account.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")

    with get_connection() as connection:
        existing_user = connection.execute(
            "SELECT id FROM users WHERE username = ? OR email = ?",
            (username, email)
        ).fetchone()

        if existing_user:
            raise HTTPException(
                status_code=400,
                detail="Username or email is already registered."
            )

        password_hash = password_hasher.hash(account.password)

        connection.execute(
            """
            INSERT INTO users (username, email, password_hash, role)
            VALUES (?, ?, ?, 'employee')
            """,
            (username, email, password_hash)
        )

    return {"message": "Account created successfully."}

@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return {"message": "Logged out successfully."}

@app.get("/me")
def get_current_user(request: Request):
    user_id = require_login(request)

    with get_connection() as connection:
        user = connection.execute(
            "SELECT username, role FROM users WHERE id = ?",
            (user_id,)
        ).fetchone()

    if user is None:
        raise HTTPException(
            status_code=401,
            detail="User account not found."
        )

    return {
        "username": user["username"],
        "role": user["role"]
    }

app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ["SESSION_SECRET"],
    max_age=1800,
    same_site="lax",
    https_only=False,
)

@app.get("/ask")
def ask(query: str, request: Request, language: str = "en"):
    total_start = time.perf_counter()
    require_login(request)

    if language not in ("en", "es", "zh-TW"):
        raise HTTPException(
            status_code=400,
            detail="Unsupported language. Choose 'en', 'es', or 'zh-TW'."
        )

    # Measure translation time.
    translation_start = time.perf_counter()
    search_query = translate_query_to_english(query, language)
    translation_time = time.perf_counter() - translation_start

    # Measure semantic search time.
    search_start = time.perf_counter()
    results = semantic_search(search_query, top_k=1)
    search_time = time.perf_counter() - search_start

    # Measure AI response generation time.
    generation_start = time.perf_counter()
    response = generate_response(query, results, language)
    generation_time = time.perf_counter() - generation_start

    total_time = time.perf_counter() - total_start

    return {
        "query": query,
        "language": language,
        "response": response,
        "source": results[0]["document"] if results else None,
        "score": results[0]["score"] if results else None,
        "performance": {
            "translation_ms": round(translation_time * 1000, 2),
            "semantic_search_ms": round(search_time * 1000, 2),
            "response_generation_ms": round(generation_time * 1000, 2),
            "total_ms": round(total_time * 1000, 2),
        },
    }

@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.get("/search")
def search(query: str, request: Request):
    require_login(request)
    results = semantic_search(query, top_k=1)

    return {
        "query": query,
        "results": results
    }

@app.post("/tickets")
def create_ticket(ticket: TicketRequest, request: Request):
    require_login(request)

    allowed_priorities = ["Low", "Normal", "High", "Urgent"]
    allowed_categories = [
        "Network",
        "Hardware",
        "Software",
        "Account",
        "General"
    ]

    if ticket.priority not in allowed_priorities:
        raise HTTPException(
            status_code=400,
            detail="Invalid priority."
        )

    if ticket.category not in allowed_categories:
        raise HTTPException(
            status_code=400,
            detail="Invalid category."
        )

    with get_connection() as connection:
        cursor = connection.execute(
            """
            INSERT INTO tickets (
                user_id,
                subject,
                description,
                category,
                priority
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                request.session["user_id"],
                ticket.subject,
                ticket.description,
                ticket.category,
                ticket.priority
            )
        )

        ticket_id = cursor.lastrowid

    return {
        "message": "Ticket submitted successfully.",
        "ticket_id": ticket_id
    }

@app.get("/tickets")
def get_tickets(request: Request):
    require_login(request)

    with get_connection() as connection:
        tickets = connection.execute(
            """
            SELECT
                id,
                subject,
                description,
                category,
                priority,
                status,
                created_at,
                updated_at
            FROM tickets
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (request.session["user_id"],)
        ).fetchall()

    return {
        "tickets": [dict(ticket) for ticket in tickets]
    }


@app.get("/admin/users")
def get_admin_users(request: Request):
    require_admin(request)

    with get_connection() as connection:
        users = connection.execute("""
            SELECT
                id,
                username,
                email,
                role,
                is_active,
                created_at
            FROM users
            WHERE is_deleted = 0
            ORDER BY created_at DESC
        """).fetchall()

    return {
        "users": [dict(user) for user in users]
    }


@app.patch("/admin/users/{user_id}/status")
def update_user_status(user_id: int, request: Request):
    admin_id = require_admin(request)

    if user_id == admin_id:
        raise HTTPException(
            status_code=400,
            detail="You cannot deactivate your own account."
        )

    with get_connection() as connection:
        user = connection.execute(
            """
            SELECT id, is_active, role, is_deleted
            FROM users
            WHERE id = ?
            """,
            (user_id,)
        ).fetchone()

        if user is None or user["is_deleted"]:
            raise HTTPException(
                status_code=404,
                detail="User not found."
            )

        new_status = 0 if user["is_active"] else 1

        # Prevent deactivating the last active administrator.
        if new_status == 0 and user["role"] == "admin":
            active_admins = connection.execute(
                """
                SELECT COUNT(*) AS total
                FROM users
                WHERE role = 'admin'
                AND is_active = 1
                AND is_deleted = 0
                """
            ).fetchone()["total"]

            if active_admins <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="You cannot deactivate the last active administrator."
                )

        connection.execute(
            "UPDATE users SET is_active = ? WHERE id = ?",
            (new_status, user_id)
        )

    return {
        "message": "User account status updated.",
        "is_active": new_status
    }


@app.get("/admin/tickets")
def get_all_tickets(request: Request):
    require_admin(request)

    with get_connection() as connection:
        tickets = connection.execute("""
            SELECT
                tickets.id,
                tickets.subject,
                tickets.description,
                tickets.category,
                tickets.priority,
                tickets.status,
                tickets.created_at,
                tickets.updated_at,
                users.username
            FROM tickets
            JOIN users ON tickets.user_id = users.id
            ORDER BY tickets.created_at DESC
        """).fetchall()

    return {
        "tickets": [dict(ticket) for ticket in tickets]
    }


@app.patch("/admin/tickets/{ticket_id}/status")
def update_ticket_status(
    ticket_id: int,
    ticket_data: TicketStatusRequest,
    request: Request
):
    require_admin(request)

    allowed_statuses = [
        "Open",
        "In Progress",
        "Waiting on Employee",
        "Resolved",
        "Closed"
    ]

    if ticket_data.status not in allowed_statuses:
        raise HTTPException(
            status_code=400,
            detail="Invalid ticket status."
        )

    with get_connection() as connection:
        cursor = connection.execute(
            """
            UPDATE tickets
            SET status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (ticket_data.status, ticket_id)
        )

        if cursor.rowcount == 0:
            raise HTTPException(
                status_code=404,
                detail="Ticket not found."
            )

    return {
        "message": "Ticket status updated successfully.",
        "ticket_id": ticket_id,
        "status": ticket_data.status
    }


@app.delete("/admin/users/{user_id}")
def delete_user(user_id: int, request: Request):
    admin_id = require_admin(request)

    if user_id == admin_id:
        raise HTTPException(
            status_code=400,
            detail="You cannot delete your own account."
        )

    with get_connection() as connection:
        user = connection.execute(
            """
            SELECT id, role, is_deleted
            FROM users
            WHERE id = ?
            """,
            (user_id,)
        ).fetchone()

        if user is None or user["is_deleted"]:
            raise HTTPException(
                status_code=404,
                detail="User not found."
            )

        # Prevent deletion of the last active administrator.
        if user["role"] == "admin":
            active_admins = connection.execute("""
                SELECT COUNT(*) AS total
                FROM users
                WHERE role = 'admin'
                AND is_active = 1
                AND is_deleted = 0
            """).fetchone()["total"]

            if active_admins <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="You cannot delete the last active administrator."
                )

        # Anonymize the account while preserving ticket history.
        deleted_username = f"Deleted User #{user_id}"
        random_password = password_hasher.hash(os.urandom(32).hex())

        connection.execute("""
            UPDATE users
            SET username = ?,
                email = NULL,
                password_hash = ?,
                is_active = 0,
                is_deleted = 1
            WHERE id = ?
        """, (deleted_username, random_password, user_id))

    return {
        "message": "User account deleted successfully.",
        "user_id": user_id
    }


@app.post("/forgot-password")
def forgot_password(account: ForgotPasswordRequest):
    email = str(account.email).strip().lower()

    # Always return the same response to prevent account enumeration.
    generic_response = {
        "message": "If an active account exists with that email, a password reset link will be sent."
    }

    with get_connection() as connection:
        user = connection.execute(
            """
            SELECT id, email
            FROM users
            WHERE lower(email) = ?
            AND is_active = 1
            AND is_deleted = 0
            """,
            (email,)
        ).fetchone()

        if user is None:
            return generic_response

        # Generate a secure random token.
        token = secrets.token_urlsafe(32)

        # Store only the SHA-256 hash of the token.
        token_hash = hashlib.sha256(token.encode()).hexdigest()

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(minutes=30)

        # Invalidate any previous unused reset links.
        connection.execute(
            """
            UPDATE password_resets
            SET used_at = ?
            WHERE user_id = ?
            AND used_at IS NULL
            """,
            (now.isoformat(), user["id"])
        )

        connection.execute(
            """
            INSERT INTO password_resets (
                user_id,
                token_hash,
                expires_at
            )
            VALUES (?, ?, ?)
            """,
            (
                user["id"],
                token_hash,
                expires_at.isoformat()
            )
        )

    # Build the password-reset link.
    base_url = os.getenv("APP_BASE_URL", "http://127.0.0.1:8000")
    reset_url = f"{base_url}/reset-password.html?token={token}"

    try:
        send_password_reset_email(email, reset_url)

    except Exception as error:
        print("Password reset email could not be sent:", error)

        # Invalidate the token if email delivery fails.
        with get_connection() as connection:
            connection.execute(
                """
                UPDATE password_resets
                SET used_at = ?
                WHERE token_hash = ?
                """,
                (datetime.now(timezone.utc).isoformat(), token_hash)
            )

    return generic_response


@app.post("/reset-password")
def reset_password(account: ResetPasswordRequest):

    # Require a password of at least 8 characters.
    if len(account.new_password) < 8:
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters long."
        )

    # Hash the token to look it up in the database.
    token_hash = hashlib.sha256(
        account.token.encode()
    ).hexdigest()

    now = datetime.now(timezone.utc)

    with get_connection() as connection:
        reset = connection.execute(
            """
            SELECT
                password_resets.id,
                password_resets.user_id,
                password_resets.expires_at,
                users.is_active,
                users.is_deleted
            FROM password_resets
            JOIN users ON password_resets.user_id = users.id
            WHERE password_resets.token_hash = ?
            AND password_resets.used_at IS NULL
            """,
            (token_hash,)
        ).fetchone()

        if reset is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired password reset link."
            )

        # Check expiration.
        expires_at = datetime.fromisoformat(reset["expires_at"])

        if now >= expires_at:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired password reset link."
            )

        # Make sure the account is still active.
        if not reset["is_active"] or reset["is_deleted"]:
            raise HTTPException(
                status_code=400,
                detail="This account cannot reset its password."
            )

        # Mark the token as used. This prevents reuse.
        cursor = connection.execute(
            """
            UPDATE password_resets
            SET used_at = ?
            WHERE id = ?
            AND used_at IS NULL
            """,
            (now.isoformat(), reset["id"])
        )

        if cursor.rowcount == 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid or expired password reset link."
            )

        # Hash and save the new password.
        new_password_hash = password_hasher.hash(
            account.new_password
        )

        connection.execute(
            """
            UPDATE users
            SET password_hash = ?
            WHERE id = ?
            """,
            (new_password_hash, reset["user_id"])
        )

        # Invalidate any other unused reset links.
        connection.execute(
            """
            UPDATE password_resets
            SET used_at = ?
            WHERE user_id = ?
            AND used_at IS NULL
            """,
            (now.isoformat(), reset["user_id"])
        )

    return {
        "message": "Your password has been reset successfully. Please log in with your new password."
    }
