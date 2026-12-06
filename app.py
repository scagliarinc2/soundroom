import hmac
import json
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, redirect, render_template, render_template_string, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
SOUND_DATA = BASE_DIR / "sounds.json"
DATABASE_PATH = BASE_DIR / "sql" / "soundroom.sqlite"
ALLOWED_EXTENSIONS = {"flac", "m4a", "mp3", "ogg", "wav"}

app = Flask(__name__, template_folder=str(BASE_DIR))
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_ENV") == "production",
    MAX_CONTENT_LENGTH=50 * 1024 * 1024,
)
UPLOAD_DIR.mkdir(exist_ok=True)


def load_sounds():
    if not SOUND_DATA.exists():
        return []
    try:
        return json.loads(SOUND_DATA.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def save_sounds(sounds):
    SOUND_DATA.write_text(json.dumps(sounds, indent=2), encoding="utf-8")


sounds = load_sounds()


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def valid_csrf_token():
    expected = session.get("csrf_token", "")
    supplied = request.form.get("csrf_token", "")
    return bool(expected and supplied) and hmac.compare_digest(expected, supplied)


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token()}


def find_user(identity):
    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            'SELECT "UserID", "username", "email", "password" FROM "User" '
            'WHERE "username" = ? COLLATE NOCASE OR "email" = ? COLLATE NOCASE',
            (identity, identity),
        ).fetchone()


@app.get("/")
def home():
    if sounds:
        return render_template("index.html", sounds=sounds)
    return render_template("index.html")


@app.get("/sounds")
def browse_sounds():
    return render_template("index.html", sounds=sounds)


@app.get("/search")
def search_sounds():
    query = request.args.get("q", "").strip().casefold()
    matches = [
        sound for sound in sounds
        if query in " ".join((sound["title"], sound["username"], sound["tags"], sound["description"])).casefold()
    ] if query else sounds
    return render_template("index.html", sounds=matches)


@app.route("/register", methods=["GET", "POST"])
def register():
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
                    with closing(sqlite3.connect(DATABASE_PATH)) as connection:
                        cursor = connection.execute(
                            'INSERT INTO "User" ("username", "email", "password", "dateCreated") '
                            'VALUES (?, ?, ?, ?)',
                            (
                                username,
                                email,
                                generate_password_hash(password),
                                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            ),
                        )
                        connection.commit()
                        user_id = cursor.lastrowid
                    session.clear()
                    session["user_id"] = user_id
                    session["username"] = username
                    csrf_token()
                    return redirect(url_for("home"))
                except sqlite3.IntegrityError:
                    error = "That username or email is already registered."

    return render_template("register.html", error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id"):
        return redirect(url_for("home"))

    error = None
    if request.method == "POST":
        identity = request.form.get("identity", "").strip()
        password = request.form.get("password", "")
        if not valid_csrf_token():
            error = "Your form expired. Please try again."
        else:
            user = find_user(identity) if identity and password else None
            if user is None or not check_password_hash(user["password"], password):
                error = "We could not find an account with those credentials."
            else:
                session.clear()
                session["user_id"] = user["UserID"]
                session["username"] = user["username"]
                csrf_token()
                return redirect(url_for("home"))

    return render_template("login.html", error=error)


@app.post("/logout")
def logout():
    if not valid_csrf_token():
        abort(400)
    session.clear()
    return redirect(url_for("home"))


@app.route("/upload", methods=["GET", "POST"])
def upload_sound():
    error = None
    if request.method == "POST":
        sound_file = request.files.get("sound_file")
        original_name = secure_filename(sound_file.filename or "") if sound_file else ""
        extension = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else ""
        if not sound_file or not original_name:
            error = "Choose an audio file to upload."
        elif extension not in ALLOWED_EXTENSIONS:
            error = "Use a WAV, MP3, OGG, FLAC, or M4A audio file."
        else:
            sound_id = uuid.uuid4().hex
            filename = f"{sound_id}_{original_name}"
            sound_file.save(UPLOAD_DIR / filename)
            sound = {
                "id": sound_id,
                "filename": filename,
                "title": request.form.get("title", "").strip() or Path(original_name).stem,
                "username": request.form.get("username", "").strip() or "community member",
                "duration": "--:--",
                "uploaded": "Just now",
                "description": request.form.get("description", "").strip() or "Community sound upload.",
                "tags": request.form.get("tags", "").strip() or "sound sample",
                "audio_url": url_for("sound_file", filename=filename),
                "download_url": url_for("download_sound", sound_id=sound_id),
            }
            sounds.insert(0, sound)
            save_sounds(sounds)
            return redirect(url_for("home"))

    return render_template_string(UPLOAD_PAGE, error=error)


@app.get("/sounds/<sound_id>")
def sound_details(sound_id):
    sound = next((item for item in sounds if item["id"] == sound_id), None)
    if sound is None:
        abort(404)
    return render_template_string(SOUND_PAGE, sound=sound)


@app.get("/files/<filename>")
def sound_file(filename):
    if not any(sound["filename"] == filename for sound in sounds):
        abort(404)
    return send_from_directory(UPLOAD_DIR, filename)


@app.get("/download/<sound_id>")
def download_sound(sound_id):
    sound = next((item for item in sounds if item["id"] == sound_id), None)
    if sound is None:
        abort(404)
    return send_from_directory(UPLOAD_DIR, sound["filename"], as_attachment=True)


UPLOAD_PAGE = """
<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload a sound | Soundroom</title><link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
<style>body{font-family:system-ui,sans-serif;color:#171923}.upload-wrap{max-width:680px;margin:6vh auto;padding:24px}.form-control{margin-bottom:16px}.btn-coral{background:#ff4058;color:#fff;border:0}</style></head>
<body><main class="container upload-wrap"><a href="/" class="text-decoration-none">&larr; Soundroom</a><h1 class="h2 mt-4">Share a sound</h1><p class="text-secondary">Upload a recording for the community to discover and download.</p>
{% if error %}<div class="alert alert-danger" role="alert">{{ error }}</div>{% endif %}
<form method="post" enctype="multipart/form-data"><label class="form-label" for="sound_file">Audio file</label><input class="form-control" id="sound_file" name="sound_file" type="file" accept="audio/*" required>
<label class="form-label" for="title">Title</label><input class="form-control" id="title" name="title" maxlength="120" placeholder="A clear, descriptive title">
<label class="form-label" for="username">Your name</label><input class="form-control" id="username" name="username" maxlength="60" placeholder="Community member">
<label class="form-label" for="tags">Tags</label><input class="form-control" id="tags" name="tags" maxlength="200" placeholder="ambient, field recording, rain">
<label class="form-label" for="description">Description</label><textarea class="form-control" id="description" name="description" rows="3" maxlength="500" placeholder="How was this sound made?"></textarea>
<button class="btn btn-coral px-4" type="submit">Upload sound</button></form></main></body></html>
"""


SOUND_PAGE = """
<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ sound.title }} | Soundroom</title><link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet"></head>
<body class="bg-light"><main class="container py-5" style="max-width:760px"><a href="/" class="text-decoration-none">&larr; Soundroom</a>
<article class="bg-white border rounded p-4 mt-4"><p class="text-secondary mb-2">{{ sound.tags }}</p><h1 class="h2">{{ sound.title }}</h1><p class="text-secondary">Shared by {{ sound.username }}</p>
<audio class="w-100 my-3" controls src="{{ sound.audio_url }}"></audio><p>{{ sound.description }}</p><a class="btn btn-dark" href="{{ sound.download_url }}">Download sound</a></article></main></body></html>
"""


if __name__ == "__main__":
    app.run(debug=True)