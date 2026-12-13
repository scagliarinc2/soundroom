import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import time
import smtplib
from queue import Empty, Queue
from threading import Event, Lock, Thread
from contextlib import closing
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, flash, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from mutagen import File as MutagenFile
from mutagen import MutagenError
import requests
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DATABASE_PATH = BASE_DIR / "sql" / "soundroom.sqlite"
ADMIN_USERS_PATH = BASE_DIR / "admin_users.json"
SECRET_KEY_PATH = BASE_DIR / ".flask_secret_key"
ALLOWED_EXTENSIONS = {"flac", "m4a", "mp3", "ogg", "wav"}
HOME_SOUNDS_LIMIT = 6
SOUND_PAGE_SIZE = 24
MAX_UPLOAD_FILES = 10
MAX_UPLOAD_BATCH_BYTES = 48 * 1024 * 1024
COPYRIGHT_STATUS_LABELS = {
    0: "Unchecked",
    1: "Check passed",
    2: "Checking",
    3: "Potential match",
    4: "Check failed",
}
COPYRIGHT_CHECK_QUEUE = Queue()
COPYRIGHT_CHECK_STOP = Event()
COPYRIGHT_CHECK_START_LOCK = Lock()
COPYRIGHT_CHECK_THREAD = None

LICENSE_OPTIONS = {
    "CC0 1.0": "CC0 1.0 - Public domain dedication",
    "CC BY 4.0": "CC BY 4.0 - Attribution; commercial use and adaptations allowed",
    "CC BY-SA 4.0": "CC BY-SA 4.0 - Attribution; adaptations must use the same license",
    "CC BY-NC 4.0": "CC BY-NC 4.0 - Attribution; non-commercial use only",
    "CC BY-NC-SA 4.0": "CC BY-NC-SA 4.0 - Attribution; non-commercial, share alike",
    "CC BY-ND 4.0": "CC BY-ND 4.0 - Attribution; no adaptations",
    "CC BY-NC-ND 4.0": "CC BY-NC-ND 4.0 - Attribution; non-commercial, no adaptations",
}

# Cookie security configuration
def get_secret_key():
    """Return a stable Flask secret key from the environment or local key file."""
    configured_key = os.environ.get("SECRET_KEY", "").strip()
    if configured_key:
        return configured_key
    try:
        if SECRET_KEY_PATH.exists():
            stored_key = SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
            if stored_key:
                return stored_key
        stored_key = secrets.token_hex(32)
        SECRET_KEY_PATH.write_text(stored_key, encoding="utf-8")
        try:
            os.chmod(SECRET_KEY_PATH, 0o600)
        except OSError:
            pass
        return stored_key
    except OSError:
        return secrets.token_hex(32)


app = Flask(__name__, template_folder=str(BASE_DIR))
app.config.update(
    SECRET_KEY=get_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "").lower() in {"1", "true", "yes"},
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24,
    MAX_CONTENT_LENGTH=50 * 1024 * 1024,
)


# Cross Site Request Forgery protection
def csrf_token():
    """Create and return the current session's CSRF token."""
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def valid_csrf_token():
    """Verify that a submitted CSRF token matches the session token."""
    expected = str(session.get("csrf_token", ""))
    supplied = str(request.form.get("csrf_token", ""))
    return bool(expected and supplied) and hmac.compare_digest(expected, supplied)


def load_admin_usernames():
    """Load and normalize administrator usernames from the JSON config."""
    try:
        config = json.loads(ADMIN_USERS_PATH.read_text(encoding="utf-8"))
        usernames = config.get("adminUsers", [])
        if not isinstance(usernames, list):
            return set()
        return {
            str(username).strip().casefold()
            for username in usernames
            if isinstance(username, str) and username.strip()
        }
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set()


def is_administrator():
    """Return whether the logged-in database user is an administrator."""
    user_id = session.get("user_id")
    if not user_id:
        return False
    with closing(open_database()) as connection:
        user = connection.execute(
            'SELECT "username" FROM "User" WHERE "UserID" = ?',
            (user_id,),
        ).fetchone()
    if user is None:
        return False
    username = str(user["username"]).strip().casefold()
    return bool(username and username in load_admin_usernames())


# Login attempt tracking and rate limiting
LOGIN_ATTEMPTS = {}
LOGIN_ATTEMPTS_LOCK = Lock()
LOGIN_ATTEMPT_LIMIT = 10
LOGIN_ATTEMPT_WINDOW_SECONDS = 5 * 60

def login_attempt_key():
    """Get the client address used to track login attempts."""
    return str(request.remote_addr or "unknown")


def login_is_locked():
    """Check whether a client has exceeded the login attempt limit."""
    key = login_attempt_key()
    now = time.monotonic()
    with LOGIN_ATTEMPTS_LOCK:
        attempts = [timestamp for timestamp in LOGIN_ATTEMPTS.get(key, []) if now - timestamp < LOGIN_ATTEMPT_WINDOW_SECONDS]
        LOGIN_ATTEMPTS[key] = attempts
        return len(attempts) >= LOGIN_ATTEMPT_LIMIT


def record_login_failure():
    """Record a failed login attempt for the current client."""
    key = login_attempt_key()
    now = time.monotonic()
    with LOGIN_ATTEMPTS_LOCK:
        attempts = [timestamp for timestamp in LOGIN_ATTEMPTS.get(key, []) if now - timestamp < LOGIN_ATTEMPT_WINDOW_SECONDS]
        attempts.append(now)
        LOGIN_ATTEMPTS[key] = attempts


def clear_login_failures():
    """Clear failed login attempts after a successful login."""
    with LOGIN_ATTEMPTS_LOCK:
        LOGIN_ATTEMPTS.pop(login_attempt_key(), None)


def verification_serializer():
    """Create the signed serializer used for email verification links."""
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="email-verification")


def create_verification_token(user_id):
    """Create a timed, signed token for one user's email address."""
    return verification_serializer().dumps({"user_id": int(user_id)})


def send_verification_email(email, token):
    """Send an email verification link through the configured SMTP server."""
    mail_server = os.environ.get("MAIL_SERVER", "smtp.resend.com").strip()
    mail_from = os.environ.get("MAIL_FROM", "").strip()
    if not mail_from or not os.environ.get("MAIL_PASSWORD", "").strip():
        return False, "Set MAIL_FROM and MAIL_PASSWORD to enable email delivery."

    verification_url = url_for("verify_email", token=token, _external=True)
    message = EmailMessage()
    message["Subject"] = "Verify your ourFrequency email address"
    message["From"] = mail_from
    message["To"] = email
    message.set_content(
        "Welcome to ourFrequency.\n\n"
        "Verify your email address by opening this link:\n"
        f"{verification_url}\n\n"
        "This link expires in 24 hours."
    )
    message.add_alternative(
        "<p>Welcome to ourFrequency.</p>"
        "<p><a href=\"" + verification_url + "\">Verify my email address</a></p>"
        "<p>This link expires in 24 hours.</p>",
        subtype="html",
    )

    port = int(os.environ.get("MAIL_PORT", "587"))
    username = os.environ.get("MAIL_USERNAME", "resend")
    password = os.environ.get("MAIL_PASSWORD", "")
    use_ssl = os.environ.get("MAIL_USE_SSL", "").lower() in {"1", "true", "yes"}
    use_tls = os.environ.get("MAIL_USE_TLS", "true").lower() in {"1", "true", "yes"}

    try:
        if use_ssl:
            smtp = smtplib.SMTP_SSL(mail_server, port, timeout=15)
        else:
            smtp = smtplib.SMTP(mail_server, port, timeout=15)
        with smtp:
            if use_tls and not use_ssl:
                smtp.starttls()
            if username:
                smtp.login(username, password)
            smtp.send_message(message)
        return True, None
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        app.logger.error("Could not send verification email: %s", exc)
        return False, "The verification email could not be sent."


def can_manage_copyright():
    """Return whether the current session may manage copyright checks."""
    return is_administrator()


@app.after_request
def add_security_headers(response):
    """Add browser security headers to every HTTP response."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


def open_database():
    """Open a SQLite connection configured with foreign keys and row names."""
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def validate_database():
    """Verify the existing SQLite file without creating or migrating anything."""
    if not DATABASE_PATH.is_file():
        raise FileNotFoundError(f"Required SQLite database was not found: {DATABASE_PATH}")

    database_uri = DATABASE_PATH.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True)) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        required_tables = {"User", "Category", "CategoryGroup", "Sound", "Tag", "Sound_Tag"}
        missing_tables = required_tables - tables
        if missing_tables:
            raise RuntimeError(
                "The SQLite database is missing required tables: "
                + ", ".join(sorted(missing_tables))
            )

        required_columns = {
            "User": {"verifiedEmail"},
            "Sound": {"copyrightStatus", "copyrightDetails", "copyrightCheckedAt"},
        }
        for table_name, required in required_columns.items():
            columns = {
                row[1]
                for row in connection.execute(f'PRAGMA table_info("{table_name}")')
            }
            missing_columns = required - columns
            if missing_columns:
                raise RuntimeError(
                    f'The SQLite table "{table_name}" is missing required columns: '
                    + ", ".join(sorted(missing_columns))
                )


def get_quick_tags(limit=5):
    """Get a random set of tags associated with uploaded sounds."""
    with closing(open_database()) as connection:
        rows = connection.execute(
            'SELECT DISTINCT t."name" '
            'FROM "Tag" AS t '
            'JOIN "Sound_Tag" AS st ON st."tagID" = t."tagID" '
            'ORDER BY RANDOM() '
            'LIMIT ?',
            (limit,),
        ).fetchall()
    return [row["name"] for row in rows]


def requested_page():
    """Return a positive page number from the current request."""
    try:
        return max(1, int(request.args.get("page", "1")))
    except ValueError:
        return 1


def total_pages_for(total_sounds):
    """Return at least one page for a paginated sound listing."""
    return max(1, (total_sounds + SOUND_PAGE_SIZE - 1) // SOUND_PAGE_SIZE)


def category_exists(category_id):
    """Return whether a category ID exists in the database."""
    with closing(open_database()) as connection:
        category = connection.execute(
            'SELECT 1 FROM "Category" WHERE "categoryID" = ?',
            (category_id,),
        ).fetchone()
    return category is not None


def get_categories():
    """Retrieve category groups and categories for forms and filters."""
    with closing(open_database()) as connection:
        return connection.execute(
            'SELECT c."categoryID", c."name", g."name" AS "groupName" '
            'FROM "Category" AS c '
            'JOIN "CategoryGroup" AS g ON g."categoryGroupID" = c."categoryGroupID" '
            'ORDER BY g."name", c."name"'
        ).fetchall()


def format_duration(seconds):
    """Format a duration in seconds as minutes and seconds."""
    total_seconds = round(seconds)
    return f"{total_seconds // 60}:{total_seconds % 60:02}"


def set_copyright_status(sound_id, status, details=""):
    """Update a sound's copyright status, details, and check time."""
    with closing(open_database()) as connection:
        connection.execute(
            'UPDATE "Sound" SET "copyrightStatus" = ?, "copyrightDetails" = ?, '
            '"copyrightCheckedAt" = ? WHERE "soundID" = ?',
            (
                status,
                details,
                datetime.now(timezone.utc).isoformat(timespec="seconds") if status != 2 else None,
                sound_id,
            ),
        )
        connection.commit()


def check_sound_copyright(sound_id):
    """Fetch a sound and run and persist its ACRCloud copyright check."""
    with closing(open_database()) as connection:
        sound = connection.execute(
            'SELECT "title", "fileType", "fileData" FROM "Sound" WHERE "soundID" = ?',
            (sound_id,),
        ).fetchone()

    if sound is None:
        return None

    set_copyright_status(sound_id, 2, "Copyright check in progress.")
    status, details = check_acrcloud(sound["fileData"], sound["fileType"])
    set_copyright_status(sound_id, status, details)
    return {"sound_id": sound_id, "status": status, "details": details}


def enqueue_pending_copyright_checks():
    """Restore interrupted checks from existing sound status fields."""
    with closing(open_database()) as connection:
        sounds = connection.execute(
            'SELECT "soundID" FROM "Sound" WHERE "copyrightStatus" = 2 '
            'ORDER BY "soundID"'
        ).fetchall()
    for sound in sounds:
        COPYRIGHT_CHECK_QUEUE.put(sound["soundID"])


def process_copyright_check_queue():
    """Run queued copyright checks without blocking upload requests."""
    while not COPYRIGHT_CHECK_STOP.is_set():
        try:
            sound_id = COPYRIGHT_CHECK_QUEUE.get(timeout=1)
        except Empty:
            continue

        try:
            check_sound_copyright(sound_id)
        except (
            sqlite3.Error,
            OSError,
            subprocess.SubprocessError,
            requests.RequestException,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ):
            app.logger.exception(
                "Copyright check processing failed for sound %s", sound_id
            )
            try:
                set_copyright_status(
                    sound_id,
                    4,
                    "The copyright check could not be completed.",
                )
            except sqlite3.Error:
                app.logger.exception(
                    "Could not update copyright status for sound %s", sound_id
                )
        finally:
            COPYRIGHT_CHECK_QUEUE.task_done()


def start_copyright_check_worker():
    """Start the worker and resume checks using the existing SQLite fields."""
    global COPYRIGHT_CHECK_THREAD
    with COPYRIGHT_CHECK_START_LOCK:
        if COPYRIGHT_CHECK_THREAD and COPYRIGHT_CHECK_THREAD.is_alive():
            return
        COPYRIGHT_CHECK_STOP.clear()
        if COPYRIGHT_CHECK_QUEUE.empty():
            try:
                enqueue_pending_copyright_checks()
            except sqlite3.Error:
                app.logger.exception("Could not restore pending copyright checks")
                return
        COPYRIGHT_CHECK_THREAD = Thread(
            target=process_copyright_check_queue,
            name="copyright-check-worker",
            daemon=True,
        )
        COPYRIGHT_CHECK_THREAD.start()


@app.before_request
def ensure_copyright_check_worker():
    """Start the queue worker for imported Flask/WSGI deployments."""
    if not app.config.get("TESTING", False):
        start_copyright_check_worker()


def check_acrcloud(file_data, file_type):
    """Normalize audio when possible and identify it through ACRCloud."""
    access_key = os.environ.get("ACRCLOUD_ACCESS_KEY", "").strip()
    access_secret = os.environ.get("ACRCLOUD_ACCESS_SECRET", "").strip()
    host = os.environ.get("ACRCLOUD_HOST", "").strip().rstrip("/")
    if not access_key or not access_secret:
        return 4, "ACRCloud credentials are not configured."
    if not host:
        return 4, "ACRCloud host is not configured."

    timestamp = str(int(datetime.now(timezone.utc).timestamp()))
    data_type = "audio"
    signature_version = "1"
    http_method = "POST"
    http_uri = "/v1/identify"
    string_to_sign = "\n".join(
        (http_method, http_uri, access_key, data_type, signature_version, timestamp)
    )
    signature = base64.b64encode(
        hmac.new(
            access_secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
    ).decode("ascii")

    sample_data = file_data
    sample_name = f"sound.{file_type}"
    with tempfile.TemporaryDirectory() as temp_directory:
        input_path = os.path.join(temp_directory, sample_name)
        output_path = os.path.join(temp_directory, "acrcloud-sample.wav")
        try:
            with open(input_path, "wb") as input_file:
                input_file.write(file_data)
            conversion = subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-i", input_path,
                    "-vn", "-af",
                    "silenceremove=start_periods=1:start_duration=0.1:start_threshold=-60dB",
                    "-t", "12", "-ac", "1", "-ar", "16000",
                    "-acodec", "pcm_s16le", "-y", output_path,
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if conversion.returncode == 0 and os.path.getsize(output_path) > 44:
                with open(output_path, "rb") as output_file:
                    sample_data = output_file.read()
                sample_name = "acrcloud-sample.wav"
            else:
                conversion_error = conversion.stderr.decode("utf-8", errors="replace").strip()
                app.logger.warning(
                    "Could not normalize audio for ACRCloud (ffmpeg exit %s): %s",
                    conversion.returncode,
                    conversion_error or "empty audio output",
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            app.logger.warning("Could not normalize audio for ACRCloud: %s", exc)

    try:
        response = requests.post(
            f"https://{host}/v1/identify",
            data={
                "access_key": access_key,
                "data_type": data_type,
                "signature_version": signature_version,
                "signature": signature,
                "timestamp": timestamp,
                "sample_bytes": str(len(sample_data)),
            },
            files={"sample": (sample_name, sample_data, "audio/wav" if sample_name.endswith(".wav") else mimetypes.guess_type(f"sound.{file_type}")[0] or "application/octet-stream")},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        return 4, f"ACRCloud request failed: {exc}"
    except json.JSONDecodeError:
        return 4, "ACRCloud returned an invalid response."

    status_code = payload.get("status", {}).get("code")
    if status_code == 1001:
        return 1, "No identifying copyright match found."
    if status_code == 2004:
        return (
            1,
            "No copyright match detected. ACRCloud couldn't generate a fingerprint; "
            "this can happen when a clip is too short, mostly silent, or lacks "
            "recognizable audio, so this result is not definitive copyright clearance.",
        )
    if status_code != 0:
        status_message = payload.get("status", {}).get("msg", "Unknown ACRCloud error")
        return 4, f"ACRCloud error {status_code}: {status_message}"

    matches = payload.get("metadata", {}).get("music", [])
    if not matches:
        return 1, "No identifying match found."

    match = matches[0]
    match_title = match.get("title", "Unknown title")
    artists = ", ".join(artist.get("name", "") for artist in match.get("artists", []) if artist.get("name"))
    label = match.get("label", "")
    parts = [match_title]
    if artists:
        parts.append(f"by {artists}")
    if label:
        parts.append(f"label: {label}")
    acrid = match.get("acrid")
    if acrid:
        parts.append(f"ACRID: {acrid}")
    return 3, "Potential match - " + "; ".join(parts)


def format_file_size(size):
    """Format a byte count using a human-readable storage unit."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


def build_sound_filters(search=None, sound_id=None, user_id=None, category_id=None, file_type=None):
    """Build the shared WHERE conditions for sound listing and count queries."""
    conditions = []
    parameters = []
    if sound_id is not None:
        conditions.append('s."soundID" = ?')
        parameters.append(sound_id)
    if user_id is not None:
        conditions.append('s."userID" = ?')
        parameters.append(user_id)
    if category_id is not None:
        conditions.append('s."categoryID" = ?')
        parameters.append(category_id)
    if file_type:
        conditions.append('s."fileType" = ?')
        parameters.append(file_type)
    if search:
        like_query = f"%{search}%"
        conditions.append(
            '(s."title" LIKE ? OR u."username" LIKE ? OR s."description" LIKE ? OR c."name" LIKE ? '
            'OR EXISTS (SELECT 1 FROM "Sound_Tag" AS st '
            'JOIN "Tag" AS t ON t."tagID" = st."tagID" '
            'WHERE st."soundID" = s."soundID" AND t."name" LIKE ?))'
        )
        parameters.extend([like_query] * 5)

    return conditions, parameters


def count_sounds(search=None, user_id=None, category_id=None, file_type=None):
    """Count matching sounds without loading their records."""
    conditions, parameters = build_sound_filters(
        search=search,
        user_id=user_id,
        category_id=category_id,
        file_type=file_type,
    )
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with closing(open_database()) as connection:
        return connection.execute(
            'SELECT COUNT(*) '
            'FROM "Sound" AS s '
            'JOIN "User" AS u ON u."UserID" = s."userID" '
            'JOIN "Category" AS c ON c."categoryID" = s."categoryID" '
            f'{where_clause}',
            parameters,
        ).fetchone()[0]


def get_sounds(
    search=None,
    sound_id=None,
    user_id=None,
    category_id=None,
    file_type=None,
    sort="newest",
    limit=None,
    offset=0,
):
    """Query and format sounds using optional filters, sort, and pagination."""
    conditions, parameters = build_sound_filters(
        search=search,
        sound_id=sound_id,
        user_id=user_id,
        category_id=category_id,
        file_type=file_type,
    )
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sort_orders = {
        "newest": 's."uploadedAt" DESC, s."soundID" DESC',
        "downloads": 's."downloadCount" DESC, s."uploadedAt" DESC, s."soundID" DESC',
        "previews": 's."previewCount" DESC, s."uploadedAt" DESC, s."soundID" DESC',
        "longest": 's."duration" DESC, s."uploadedAt" DESC, s."soundID" DESC',
        "random": "RANDOM()",
    }
    order_by = sort_orders.get(sort, sort_orders["newest"])
    pagination_clause = ""
    if limit is not None:
        pagination_clause = "LIMIT ? OFFSET ?"
        parameters.extend((limit, max(0, offset)))
    with closing(open_database()) as connection:
        rows = connection.execute(
            'SELECT s."soundID" AS "id", s."userID" AS "ownerID", s."title", '
            'u."username", s."duration", s."fileType", s."fileSize", '
            's."categoryID", s."sampleRate", s."bitDepth", s."channels", s."licenseType", '
            's."copyrightStatus", s."copyrightDetails", s."copyrightCheckedAt", '
            's."uploadedAt", s."description", s."downloadCount" AS "downloads", '
            's."previewCount" AS "previews", s."votes", c."name" AS "category", '
            'COALESCE(GROUP_CONCAT(DISTINCT t."name"), \'sound sample\') AS "tags" '
            'FROM "Sound" AS s '
            'JOIN "User" AS u ON u."UserID" = s."userID" '
            'JOIN "Category" AS c ON c."categoryID" = s."categoryID" '
            'LEFT JOIN "Sound_Tag" AS st ON st."soundID" = s."soundID" '
            'LEFT JOIN "Tag" AS t ON t."tagID" = st."tagID" '
            f'{where_clause} '
            'GROUP BY s."soundID" '
            f'ORDER BY {order_by} '
            f'{pagination_clause}',
            parameters,
        ).fetchall()

    return [
        {
            **dict(row),
            "duration": format_duration(row["duration"]),
            "uploaded": row["uploadedAt"][:10],
            "sampleRateKHz": f'{row["sampleRate"] / 1000:g} kHz',
            "fileSizeLabel": format_file_size(row["fileSize"]),
            "copyrightStatusLabel": COPYRIGHT_STATUS_LABELS.get(row["copyrightStatus"], "Unchecked"),
            "audio_url": url_for("sound_file", sound_id=row["id"]),
            "download_url": url_for("download_sound", sound_id=row["id"]),
        }
        for row in rows
    ]


def extract_audio_metadata(file_data):
    """Read supported audio metadata and required playback properties."""
    audio = MutagenFile(io.BytesIO(file_data))
    info = getattr(audio, "info", None)
    if info is None:
        raise ValueError("The selected file is not a supported audio file.")

    duration = float(getattr(info, "length", 0) or 0)
    sample_rate = int(getattr(info, "sample_rate", 0) or 0)
    channels = int(getattr(info, "channels", 0) or 0)
    bit_depth = getattr(info, "bits_per_sample", None)
    if bit_depth is None:
        bit_depth = getattr(info, "bitdepth", None)
    bit_depth = int(bit_depth) if bit_depth else None
    if duration <= 0 or sample_rate <= 0 or channels <= 0:
        raise ValueError("The audio file is missing required audio metadata.")
    return duration, sample_rate, channels, bit_depth


validate_database()


@app.context_processor
def inject_csrf_token():
    """Expose the session CSRF token to Jinja templates."""
    return {"csrf_token": csrf_token()}


def find_user(identity):
    """Find a user by case-insensitive username or email address."""
    with closing(open_database()) as connection:
        return connection.execute(
            'SELECT "UserID", "username", "email", "password", "verifiedEmail" FROM "User" '
            'WHERE "username" = ? COLLATE NOCASE OR "email" = ? COLLATE NOCASE',
            (identity, identity),
        ).fetchone()


@app.get("/")
def home():
    """Render the home page with latest sounds and quick tags."""
    random_sounds = get_sounds(sort="random", limit=1)
    return render_template(
        "index.html",
        sounds=get_sounds(limit=HOME_SOUNDS_LIMIT),
        random_sound=random_sounds[0] if random_sounds else None,
        quick_tags=get_quick_tags(5),
    )


@app.get("/sounds")
def browse_sounds():
    """Render the filtered and sorted community sound browse page."""
    query = request.args.get("q", "").strip()
    category_value = request.args.get("category", "").strip()
    file_type = request.args.get("format", "").strip().lower()
    sort = request.args.get("sort", "newest")
    category_id = int(category_value) if category_value.isdigit() else None
    if file_type not in ALLOWED_EXTENSIONS:
        file_type = ""
    sort_options = {
        "newest": "Newest first",
        "downloads": "Most downloaded",
        "previews": "Most previewed",
        "longest": "Longest duration",
    }
    if sort not in sort_options:
        sort = "newest"
    total_sounds = count_sounds(
        search=query,
        category_id=category_id,
        file_type=file_type,
    )
    total_pages = total_pages_for(total_sounds)
    page = min(requested_page(), total_pages)
    return render_template(
        "sounds.html",
        sounds=get_sounds(
            search=query,
            category_id=category_id,
            file_type=file_type,
            sort=sort,
            limit=SOUND_PAGE_SIZE,
            offset=(page - 1) * SOUND_PAGE_SIZE,
        ),
        total_sounds=total_sounds,
        page=page,
        total_pages=total_pages,
        categories=get_categories(),
        file_types=sorted(ALLOWED_EXTENSIONS),
        sort_options=sort_options,
        selected_category=category_value,
        selected_format=file_type,
        selected_sort=sort,
        query=query,
    )


@app.get("/search")
def search_sounds():
    """Redirect a search query to the main browse route."""
    query = request.args.get("q", "").strip()
    return redirect(url_for("browse_sounds", q=query))


@app.get("/uploads")
def my_uploads():
    """Render the logged-in user's uploaded sounds page."""
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))

    total_sounds = count_sounds(user_id=user_id)
    total_pages = total_pages_for(total_sounds)
    page = min(requested_page(), total_pages)
    return render_template(
        "my_uploads.html",
        sounds=get_sounds(
            user_id=user_id,
            limit=SOUND_PAGE_SIZE,
            offset=(page - 1) * SOUND_PAGE_SIZE,
        ),
        total_sounds=total_sounds,
        page=page,
        total_pages=total_pages,
        username=session.get("username", ""),
    )


@app.route("/register", methods=["GET", "POST"])
def register():
    """Register a new user and send an email verification link."""
    if session.get("user_id"):
        return redirect(url_for("home"))

    error = None
    if request.method == "POST":
        if not valid_csrf_token():
            error = "Your form expired. Please try again."
        else:
            username = request.form.get("username", "").strip().casefold()
            email = request.form.get("email", "").strip().casefold()
            password = request.form.get("password", "")
            password_confirmation = request.form.get("password_confirmation", "")

            if not re.fullmatch(r"[a-z0-9_]{3,30}", username):
                error = "Choose a username with 3 to 30 letters, numbers, or underscores."
            elif len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                error = "Enter a valid email address."
            elif len(password) < 8 or len(password) > 128:
                error = "Your password must be between 8 and 128 characters."
            elif password != password_confirmation:
                error = "The passwords do not match."
            else:
                try:
                    with closing(open_database()) as connection:
                        cursor = connection.execute(
                            'INSERT INTO "User" ("username", "email", "password", "dateCreated", "verifiedEmail") '
                            'VALUES (?, ?, ?, ?, 0)',
                            (
                                username,
                                email,
                                generate_password_hash(password),
                                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            ),
                        )
                        connection.commit()
                        user_id = cursor.lastrowid
                    token = create_verification_token(user_id)
                    email_sent, email_error = send_verification_email(email, token)
                    return render_template(
                        "email_pending.html",
                        email=email,
                        email_sent=email_sent,
                        email_error=email_error,
                    )
                except sqlite3.IntegrityError:
                    error = "That username or email is already registered."

    return render_template("register.html", error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    """Authenticate a username or email and password."""
    if session.get("user_id"):
        return redirect(url_for("home"))

    error = None
    if request.method == "POST":
        identity = request.form.get("identity", "").strip()
        password = request.form.get("password", "")
        if not valid_csrf_token():
            error = "Your form expired. Please try again."
        elif login_is_locked():
            error = "Too many login attempts. Try again later."
        else:
            user = find_user(identity) if identity and password else None
            if user is None or not check_password_hash(user["password"], password):
                record_login_failure()
                error = "We could not find an account with those credentials."
            elif not bool(user["verifiedEmail"]):
                record_login_failure()
                error = "Verify your email address before logging in."
            else:
                clear_login_failures()
                session.clear()
                session["user_id"] = user["UserID"]
                session["username"] = user["username"]
                csrf_token()
                return redirect(url_for("home"))

    return render_template("login.html", error=error)


@app.get("/verify-email/<token>")
def verify_email(token):
    """Verify an account email using a signed, timed verification token."""
    try:
        data = verification_serializer().loads(token, max_age=60 * 60 * 24)
        user_id = int(data["user_id"])
    except (BadSignature, SignatureExpired, KeyError, TypeError, ValueError):
        abort(400)

    with closing(open_database()) as connection:
        cursor = connection.execute(
            'UPDATE "User" SET "verifiedEmail" = 1 WHERE "UserID" = ?',
            (user_id,),
        )
        connection.commit()
    if cursor.rowcount == 0:
        abort(404)
    return render_template("email_verified.html")


@app.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    """Resend verification email for an unverified username or email."""
    error = None
    email_sent = None
    identity = ""
    if request.method == "POST":
        identity = request.form.get("identity", "").strip()
        if not valid_csrf_token():
            error = "Your form expired. Please try again."
        elif not identity:
            error = "Enter your username or email."
        else:
            user = find_user(identity)
            if user is None:
                error = "We could not find an account with that username or email."
            elif bool(user["verifiedEmail"]):
                error = "This account is already verified."
            else:
                token = create_verification_token(user["UserID"])
                email_sent, error = send_verification_email(user["email"], token)
    return render_template(
        "resend_verification.html",
        identity=identity,
        error=error,
        email_sent=email_sent,
    )


@app.post("/logout")
def logout():
    """Clear the current authenticated session."""
    if not valid_csrf_token():
        abort(400)
    session.clear()
    return redirect(url_for("home"))


@app.route("/upload", methods=["GET", "POST"])
def upload_sound():
    """Validate and insert a sound upload batch for the logged-in user."""
    if not session.get("user_id"):
        return redirect(url_for("login"))

    if request.method == "GET":
        return render_upload_form()
    if not valid_csrf_token():
        abort(400)

    files = request.files.getlist("sound_files")
    title_inputs = request.form.getlist("file_titles")
    if not files:
        legacy_files = request.files.getlist("sound_file")
        if legacy_files:
            files = legacy_files
            title_inputs = [request.form.get("title", "")]

    errors = []
    if not files or not any(sound_file.filename for sound_file in files):
        errors.append("Choose at least one audio file.")
    if len(files) > MAX_UPLOAD_FILES:
        file_label = "file" if MAX_UPLOAD_FILES == 1 else "files"
        errors.append(f"Choose no more than {MAX_UPLOAD_FILES} {file_label} per batch.")

    try:
        category_id = int(request.form.get("categoryID", ""))
    except (TypeError, ValueError):
        category_id = None
    if category_id is None or not category_exists(category_id):
        errors.append("Choose a valid category.")

    license_type = request.form.get("licenseType", "").strip()
    if license_type not in LICENSE_OPTIONS:
        errors.append("Choose a valid license.")

    description = request.form.get("description", "").strip()
    if len(description) > 500:
        errors.append("Keep the shared description to 500 characters or fewer.")

    raw_tags = request.form.get("tags", "")
    if len(raw_tags) > 500:
        errors.append("Keep the shared tags field to 500 characters or fewer.")
    tags = []
    seen_tags = set()
    for tag in raw_tags.split(","):
        tag = tag.strip()
        normalized_tag = tag.casefold()
        if tag and normalized_tag not in seen_tags:
            tags.append(tag)
            seen_tags.add(normalized_tag)
    if len(tags) > 20 or any(len(tag) > 40 for tag in tags):
        errors.append("Use up to 20 tags, each no longer than 40 characters.")

    prepared_sounds = []
    total_bytes = 0
    if len(files) <= MAX_UPLOAD_FILES:
        for index, sound_file in enumerate(files):
            original_name = secure_filename(sound_file.filename or "")
            if not original_name:
                errors.append(f"File {index + 1}: choose a file with a valid name.")
                continue
            extension = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else ""
            if extension not in ALLOWED_EXTENSIONS:
                errors.append(
                    f"{original_name}: use a WAV, MP3, OGG, FLAC, or M4A audio file."
                )
                continue

            remaining_bytes = MAX_UPLOAD_BATCH_BYTES - total_bytes
            file_data = sound_file.stream.read(remaining_bytes + 1)
            if len(file_data) > remaining_bytes:
                errors.append(
                    f"The selected files exceed the {MAX_UPLOAD_BATCH_BYTES // (1024 * 1024)} MiB combined limit."
                )
                break
            total_bytes += len(file_data)
            if not file_data:
                errors.append(f"{original_name}: the selected file is empty.")
                continue

            title = (
                title_inputs[index].strip()
                if index < len(title_inputs)
                else ""
            ) or Path(original_name).stem
            if not title or len(title) > 120:
                errors.append(
                    f"{original_name}: enter a title between 1 and 120 characters."
                )
                continue
            try:
                duration, sample_rate, channels, bit_depth = extract_audio_metadata(file_data)
            except (MutagenError, OSError, ValueError):
                errors.append(
                    f"{original_name}: the file could not be read as supported audio."
                )
                continue
            prepared_sounds.append(
                {
                    "title": title,
                    "extension": extension,
                    "file_data": file_data,
                    "duration": duration,
                    "sample_rate": sample_rate,
                    "channels": channels,
                    "bit_depth": bit_depth,
                }
            )

    if errors or len(prepared_sounds) != len(files):
        if not errors:
            errors.append("One or more files could not be validated.")
        return render_upload_form(errors=errors, form_values=request.form)

    uploaded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    uploaded_sound_ids = []
    try:
        with closing(open_database()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            for sound in prepared_sounds:
                cursor = connection.execute(
                    'INSERT INTO "Sound" '
                    '("userID", "categoryID", "title", "fileType", "fileData", '
                    '"description", "duration", "fileSize", "sampleRate", "bitDepth", '
                    '"channels", "licenseType", "uploadedAt", "copyrightStatus", '
                    '"copyrightDetails") '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, ?)',
                    (
                        session["user_id"],
                        category_id,
                        sound["title"],
                        sound["extension"],
                        sound["file_data"],
                        description,
                        sound["duration"],
                        len(sound["file_data"]),
                        sound["sample_rate"],
                        sound["bit_depth"],
                        sound["channels"],
                        license_type,
                        uploaded_at,
                        "Copyright check queued.",
                    ),
                )
                sound_id = cursor.lastrowid
                for tag in tags:
                    connection.execute(
                        'INSERT OR IGNORE INTO "Tag" ("name") VALUES (?)', (tag,)
                    )
                    tag_id = connection.execute(
                        'SELECT "tagID" FROM "Tag" WHERE "name" = ? COLLATE NOCASE',
                        (tag,),
                    ).fetchone()["tagID"]
                    connection.execute(
                        'INSERT INTO "Sound_Tag" ("soundID", "tagID") VALUES (?, ?)',
                        (sound_id, tag_id),
                    )
                uploaded_sound_ids.append(sound_id)
            connection.commit()
    except sqlite3.Error:
        app.logger.exception("Could not save uploaded sound batch")
        return render_upload_form(
            errors=["The upload could not be saved. Please try again."],
            form_values=request.form,
            status=500,
        )

    for sound_id in uploaded_sound_ids:
        COPYRIGHT_CHECK_QUEUE.put(sound_id)

    count = len(uploaded_sound_ids)
    flash(
        f"{count} sound{'s' if count != 1 else ''} uploaded successfully. "
        "Copyright checks are running in the background.",
        "success",
    )
    return redirect(url_for("my_uploads"))


def render_upload_form(errors=None, form_values=None, status=200):
    """Render the upload form with shared data and batch constraints."""
    return (
        render_template(
            "upload.html",
            errors=errors or [],
            categories=get_categories(),
            license_options=LICENSE_OPTIONS,
            username=session.get("username", ""),
            csrf_token=csrf_token(),
            max_upload_files=MAX_UPLOAD_FILES,
            max_upload_bytes=MAX_UPLOAD_BATCH_BYTES,
            max_upload_mib=MAX_UPLOAD_BATCH_BYTES // (1024 * 1024),
            form_values=form_values or {},
        ),
        status,
    )


@app.errorhandler(RequestEntityTooLarge)
def handle_request_too_large(error):
    """Show an actionable message for upload requests over Flask's hard cap."""
    if request.path == url_for("upload_sound"):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return render_upload_form(
            errors=[
                "The request exceeds the 50 MiB upload limit. Reduce the batch size and try again."
            ],
            status=413,
        )
    return error


@app.get("/sounds/<int:sound_id>")
def sound_details(sound_id):
    """Render details and playback information for one sound."""
    sounds = get_sounds(sound_id=sound_id)
    if not sounds:
        abort(404)
    from_my_sounds = request.args.get("from") == "my-sounds"
    is_owner = bool(session.get("user_id") == sounds[0]["ownerID"])
    is_admin = can_manage_copyright()
    return render_template(
        "sound_detail.html",
        sound=sounds[0],
        back_url=url_for("my_uploads") if from_my_sounds else url_for("browse_sounds"),
        back_label="My Sounds" if from_my_sounds else "Sounds",
        is_owner=is_owner,
        can_delete_sound=is_admin,
        categories=get_categories(),
        license_options=LICENSE_OPTIONS,
        can_manage_copyright=is_admin,
        csrf_token=csrf_token(),
    )


@app.post("/sounds/<int:sound_id>/edit")
def edit_sound(sound_id):
    """Update editable metadata and tags for a sound owned by the user."""
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    if not valid_csrf_token():
        abort(400)

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    license_type = request.form.get("licenseType", "").strip()
    raw_tags = request.form.get("tags", "")

    tags = []
    seen_tags = set()
    for tag in raw_tags.split(","):
        tag = tag.strip()
        normalized_tag = tag.casefold()
        if tag and normalized_tag not in seen_tags:
            tags.append(tag)
            seen_tags.add(normalized_tag)

    try:
        category_id = int(request.form.get("categoryID", ""))
        if not title:
            raise ValueError("The title is required.")
        if not category_exists(category_id):
            raise ValueError("Choose a valid category.")
        if len(title) > 120 or len(description) > 500:
            raise ValueError("Check the title and description lengths.")
        if license_type not in LICENSE_OPTIONS:
            raise ValueError("Choose a valid license.")
        if len(tags) > 20 or any(len(tag) > 40 for tag in tags):
            raise ValueError("Use up to 20 tags, each no longer than 40 characters.")

        with closing(open_database()) as connection:
            sound = connection.execute(
                'SELECT "userID" FROM "Sound" WHERE "soundID" = ?',
                (sound_id,),
            ).fetchone()
            if sound is None:
                abort(404)
            if sound["userID"] != user_id:
                abort(403)

            connection.execute(
                'UPDATE "Sound" SET "title" = ?, "categoryID" = ?, '
                '"description" = ?, "licenseType" = ? WHERE "soundID" = ?',
                (title, category_id, description, license_type, sound_id),
            )

            connection.execute(
                'DELETE FROM "Sound_Tag" WHERE "soundID" = ?',
                (sound_id,),
            )
            for tag in tags:
                connection.execute(
                    'INSERT OR IGNORE INTO "Tag" ("name") VALUES (?)',
                    (tag,),
                )
                tag_id = connection.execute(
                    'SELECT "tagID" FROM "Tag" WHERE "name" = ? COLLATE NOCASE',
                    (tag,),
                ).fetchone()["tagID"]
                connection.execute(
                    'INSERT INTO "Sound_Tag" ("soundID", "tagID") VALUES (?, ?)',
                    (sound_id, tag_id),
                )

            connection.execute(
                'DELETE FROM "Tag" WHERE NOT EXISTS ('
                'SELECT 1 FROM "Sound_Tag" WHERE "Sound_Tag"."tagID" = "Tag"."tagID")'
            )
            connection.commit()
    except ValueError as exc:
        sounds = get_sounds(sound_id=sound_id)
        if not sounds:
            abort(404)
        from_my_sounds = request.args.get("from") == "my-sounds"
        return render_template(
            "sound_detail.html",
            sound=sounds[0],
            back_url=url_for("my_uploads") if from_my_sounds else url_for("browse_sounds"),
            back_label="My Sounds" if from_my_sounds else "Sounds",
            is_owner=True,
            can_delete_sound=can_manage_copyright(),
            categories=get_categories(),
            license_options=LICENSE_OPTIONS,
            can_manage_copyright=can_manage_copyright(),
            csrf_token=csrf_token(),
            edit_error=str(exc),
        ), 400
    except sqlite3.IntegrityError:
        abort(400)

    return redirect(url_for("sound_details", sound_id=sound_id, **{"from": "my-sounds"}))


@app.post("/sounds/<int:sound_id>/copyright-check")
def recheck_sound_copyright(sound_id):
    """Run a new administrator-authorized copyright check for a sound."""
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    if not valid_csrf_token():
        abort(400)
    if not can_manage_copyright():
        abort(403)

    with closing(open_database()) as connection:
        sound = connection.execute(
            'SELECT 1 FROM "Sound" WHERE "soundID" = ?',
            (sound_id,),
        ).fetchone()
    if sound is None:
        abort(404)

    check_sound_copyright(sound_id)
    return redirect(url_for("sound_details", sound_id=sound_id, **{"from": "my-sounds"}))


@app.post("/sounds/<int:sound_id>/delete")
def delete_sound(sound_id):
    """Delete an owned sound or any sound when requested by an administrator."""
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    if not valid_csrf_token():
        abort(400)

    with closing(open_database()) as connection:
        sound = connection.execute(
            'SELECT "userID" FROM "Sound" WHERE "soundID" = ?',
            (sound_id,),
        ).fetchone()
        if sound is None:
            abort(404)

        is_owner = sound["userID"] == user_id
        is_admin = not is_owner and is_administrator()
        if not is_owner and not is_admin:
            abort(404)

        cursor = connection.execute(
            'DELETE FROM "Sound" WHERE "soundID" = ? '
            'AND ("userID" = ? OR ? = 1)',
            (sound_id, user_id, int(is_admin)),
        )
        if cursor.rowcount:
            connection.execute(
                'DELETE FROM "Tag" WHERE NOT EXISTS ('
                'SELECT 1 FROM "Sound_Tag" WHERE "Sound_Tag"."tagID" = "Tag"."tagID")'
            )
        connection.commit()
    if cursor.rowcount == 0:
        abort(404)
    return redirect(url_for("my_uploads" if is_owner else "browse_sounds"))


@app.get("/files/<int:sound_id>")
def sound_file(sound_id):
    """Serve stored audio bytes for playback or waveform decoding."""
    with closing(open_database()) as connection:
        sound = connection.execute(
            'SELECT "title", "fileType", "fileData" FROM "Sound" WHERE "soundID" = ?',
            (sound_id,),
        ).fetchone()
        if sound is None:
            abort(404)
        if request.args.get("waveform") != "1":
            connection.execute(
                'UPDATE "Sound" SET "previewCount" = "previewCount" + 1 WHERE "soundID" = ?',
                (sound_id,),
            )
            connection.commit()
    filename = f'{secure_filename(sound["title"]) or "sound"}.{sound["fileType"]}'
    mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return send_file(
        io.BytesIO(sound["fileData"]),
        mimetype=mimetype,
        download_name=filename,
        conditional=True,
    )


@app.get("/download/<sound_id>")
def download_sound(sound_id):
    """Serve a sound as an attachment and increment its download count."""
    with closing(open_database()) as connection:
        sound = connection.execute(
            'SELECT "title", "fileType", "fileData" FROM "Sound" WHERE "soundID" = ?',
            (sound_id,),
        ).fetchone()
        if sound is None:
            abort(404)
        connection.execute(
            'UPDATE "Sound" SET "downloadCount" = "downloadCount" + 1 WHERE "soundID" = ?',
            (sound_id,),
        )
        connection.commit()
    filename = f'{secure_filename(sound["title"]) or "sound"}.{sound["fileType"]}'
    mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return send_file(
        io.BytesIO(sound["fileData"]),
        mimetype=mimetype,
        as_attachment=True,
        download_name=filename,
        conditional=True,
    )



if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"}
    should_run_worker = not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    if should_run_worker:
        start_copyright_check_worker()
    try:
        app.run(debug=debug)
    finally:
        if should_run_worker:
            COPYRIGHT_CHECK_STOP.set()
            if COPYRIGHT_CHECK_THREAD:
                COPYRIGHT_CHECK_THREAD.join(timeout=5)