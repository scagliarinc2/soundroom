import hmac
import io
import mimetypes
import os
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, redirect, render_template, render_template_string, request, send_file, session, url_for
from mutagen import File as MutagenFile
from mutagen import MutagenError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "sql" / "soundroom.sqlite"
SCHEMA_PATH = BASE_DIR / "sql" / "schema.sql"
ALLOWED_EXTENSIONS = {"flac", "m4a", "mp3", "ogg", "wav"}
LICENSE_OPTIONS = {
    "CC0 1.0": "CC0 1.0 - Public domain dedication",
    "CC BY 4.0": "CC BY 4.0 - Attribution; commercial use and adaptations allowed",
    "CC BY-SA 4.0": "CC BY-SA 4.0 - Attribution; adaptations must use the same license",
    "CC BY-NC 4.0": "CC BY-NC 4.0 - Attribution; non-commercial use only",
    "CC BY-NC-SA 4.0": "CC BY-NC-SA 4.0 - Attribution; non-commercial, share alike",
    "CC BY-ND 4.0": "CC BY-ND 4.0 - Attribution; no adaptations",
    "CC BY-NC-ND 4.0": "CC BY-NC-ND 4.0 - Attribution; non-commercial, no adaptations",
}

app = Flask(__name__, template_folder=str(BASE_DIR))
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_ENV") == "production",
    MAX_CONTENT_LENGTH=50 * 1024 * 1024,
)


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def valid_csrf_token():
    expected = session.get("csrf_token", "")
    supplied = request.form.get("csrf_token", "")
    return bool(expected and supplied) and hmac.compare_digest(expected, supplied)


def open_database():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database():
    DATABASE_PATH.parent.mkdir(exist_ok=True)
    with closing(open_database()) as connection:
        connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        connection.commit()


def get_categories():
    with closing(open_database()) as connection:
        return connection.execute(
            'SELECT c."categoryID", c."name", g."name" AS "groupName" '
            'FROM "Category" AS c '
            'JOIN "CategoryGroup" AS g ON g."categoryGroupID" = c."categoryGroupID" '
            'ORDER BY g."name", c."name"'
        ).fetchall()


def format_duration(seconds):
    total_seconds = round(seconds)
    return f"{total_seconds // 60}:{total_seconds % 60:02}"


def format_file_size(size):
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


def get_sounds(search=None, sound_id=None, user_id=None, category_id=None, file_type=None, sort="newest"):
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

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sort_orders = {
        "newest": 's."uploadedAt" DESC, s."soundID" DESC',
        "downloads": 's."downloadCount" DESC, s."uploadedAt" DESC',
        "previews": 's."previewCount" DESC, s."uploadedAt" DESC',
        "longest": 's."duration" DESC, s."uploadedAt" DESC',
    }
    order_by = sort_orders.get(sort, sort_orders["newest"])
    with closing(open_database()) as connection:
        rows = connection.execute(
            'SELECT s."soundID" AS "id", s."userID" AS "ownerID", s."title", '
            'u."username", s."duration", s."fileType", s."fileSize", '
            's."sampleRate", s."bitDepth", s."channels", s."licenseType", '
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
            f'ORDER BY {order_by}',
            parameters,
        ).fetchall()

    return [
        {
            **dict(row),
            "duration": format_duration(row["duration"]),
            "uploaded": row["uploadedAt"][:10],
            "sampleRateKHz": f'{row["sampleRate"] / 1000:g} kHz',
            "fileSizeLabel": format_file_size(row["fileSize"]),
            "audio_url": url_for("sound_file", sound_id=row["id"]),
            "download_url": url_for("download_sound", sound_id=row["id"]),
        }
        for row in rows
    ]


def extract_audio_metadata(file_data):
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


initialize_database()


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token()}


def find_user(identity):
    with closing(open_database()) as connection:
        return connection.execute(
            'SELECT "UserID", "username", "email", "password" FROM "User" '
            'WHERE "username" = ? COLLATE NOCASE OR "email" = ? COLLATE NOCASE',
            (identity, identity),
        ).fetchone()


@app.get("/")
def home():
    return render_template("index.html", sounds=get_sounds())


@app.get("/sounds")
def browse_sounds():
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
    return render_template(
        "sounds.html",
        sounds=get_sounds(
            search=query,
            category_id=category_id,
            file_type=file_type,
            sort=sort,
        ),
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
    query = request.args.get("q", "").strip()
    return redirect(url_for("browse_sounds", q=query))


@app.get("/tags")
def my_tags():
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))

    with closing(open_database()) as connection:
        tags = connection.execute(
            'SELECT t."name", COUNT(DISTINCT s."soundID") AS "soundCount" '
            'FROM "Tag" AS t '
            'JOIN "Sound_Tag" AS st ON st."tagID" = t."tagID" '
            'JOIN "Sound" AS s ON s."soundID" = st."soundID" '
            'WHERE s."userID" = ? '
            'GROUP BY t."tagID", t."name" '
            'ORDER BY t."name" COLLATE NOCASE',
            (user_id,),
        ).fetchall()
    return render_template(
        "my_tags.html",
        tags=tags,
        sounds=get_sounds(user_id=user_id),
        username=session.get("username", ""),
    )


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
                    with closing(open_database()) as connection:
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
    if not session.get("user_id"):
        return redirect(url_for("login"))

    categories = get_categories()
    error = None
    if request.method == "POST":
        if not valid_csrf_token():
            abort(400)

        sound_file = request.files.get("sound_file")
        original_name = secure_filename(sound_file.filename or "") if sound_file else ""
        extension = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else ""
        if not sound_file or not original_name:
            error = "Choose an audio file to upload."
        elif extension not in ALLOWED_EXTENSIONS:
            error = "Use a WAV, MP3, OGG, FLAC, or M4A audio file."
        else:
            file_data = sound_file.read()
            title = request.form.get("title", "").strip() or Path(original_name).stem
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
                if not file_data:
                    raise ValueError("The selected file is empty.")
                if len(title) > 120 or len(description) > 500:
                    raise ValueError("Check the title and description lengths.")
                if license_type not in LICENSE_OPTIONS:
                    raise ValueError("Choose a license for this sound.")
                if len(tags) > 20 or any(len(tag) > 40 for tag in tags):
                    raise ValueError("Use up to 20 tags, each no longer than 40 characters.")

                duration, sample_rate, channels, bit_depth = extract_audio_metadata(file_data)
                with closing(open_database()) as connection:
                    cursor = connection.execute(
                        'INSERT INTO "Sound" '
                        '("userID", "categoryID", "title", "fileType", "fileData", '
                        '"description", "duration", "fileSize", "sampleRate", "bitDepth", '
                        '"channels", "licenseType", "uploadedAt") '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (
                            session["user_id"], category_id, title, extension, file_data,
                            description, duration, len(file_data), sample_rate, bit_depth,
                            channels, license_type,
                            datetime.now(timezone.utc).isoformat(timespec="seconds"),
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
                    connection.commit()
                return redirect(url_for("sound_details", sound_id=sound_id))
            except ValueError as exc:
                error = str(exc)
            except (MutagenError, OSError):
                error = "The selected file could not be read as a supported audio file."
            except sqlite3.IntegrityError:
                error = "Choose a valid category and try again."

    return render_template_string(
        UPLOAD_PAGE,
        error=error,
        categories=categories,
        license_options=LICENSE_OPTIONS,
        username=session.get("username", ""),
        csrf_token=csrf_token(),
    )


@app.get("/sounds/<int:sound_id>")
def sound_details(sound_id):
    sounds = get_sounds(sound_id=sound_id)
    if not sounds:
        abort(404)
    from_my_sounds = request.args.get("from") == "my-sounds"
    return render_template_string(
        SOUND_PAGE,
        sound=sounds[0],
        back_url=url_for("my_tags") if from_my_sounds else url_for("browse_sounds"),
        back_label="My Sounds" if from_my_sounds else "Sounds",
    )


@app.post("/sounds/<int:sound_id>/delete")
def delete_sound(sound_id):
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    if not valid_csrf_token():
        abort(400)

    with closing(open_database()) as connection:
        cursor = connection.execute(
            'DELETE FROM "Sound" WHERE "soundID" = ? AND "userID" = ?',
            (sound_id, user_id),
        )
        if cursor.rowcount:
            connection.execute(
                'DELETE FROM "Tag" WHERE NOT EXISTS ('
                'SELECT 1 FROM "Sound_Tag" WHERE "Sound_Tag"."tagID" = "Tag"."tagID")'
            )
        connection.commit()
    if cursor.rowcount == 0:
        abort(404)
    return redirect(url_for("my_tags"))


@app.get("/files/<int:sound_id>")
def sound_file(sound_id):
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


UPLOAD_PAGE = """
<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload a sound | Soundroom</title><link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
<style>body{font-family:system-ui,sans-serif;color:#171923}.upload-wrap{max-width:680px;margin:6vh auto;padding:24px}.form-control{margin-bottom:16px}.btn-coral{background:#ff4058;color:#fff;border:0}</style></head>
<body><main class="container upload-wrap"><a href="/" class="text-decoration-none">&larr; Soundroom</a><h1 class="h2 mt-4">Share a sound</h1><p class="text-secondary">Upload a recording for the community to discover and download.</p>
{% if error %}<div class="alert alert-danger" role="alert">{{ error }}</div>{% endif %}
<form method="post" enctype="multipart/form-data"><label class="form-label" for="sound_file">Audio file</label><input class="form-control" id="sound_file" name="sound_file" type="file" accept="audio/*" required>
<label class="form-label" for="title">Title</label><input class="form-control" id="title" name="title" maxlength="120" placeholder="A clear, descriptive title" required>
<label class="form-label" for="categoryID">Category</label><select class="form-select form-control" id="categoryID" name="categoryID" required><option value="">Choose a category</option>{% for category in categories %}<option value="{{ category.categoryID }}">{{ category.groupName }} / {{ category.name }}</option>{% endfor %}</select>
<label class="form-label" for="licenseType">License</label><select class="form-select form-control" id="licenseType" name="licenseType" required><option value="">Choose a license</option>{% for value, label in license_options.items() %}<option value="{{ value }}">{{ label }}</option>{% endfor %}</select>
<label class="form-label" for="tags">Tags</label><input class="form-control" id="tags" name="tags" maxlength="500" placeholder="ambient, field recording, rain">
<label class="form-label" for="description">Description</label><textarea class="form-control" id="description" name="description" rows="3" maxlength="500" placeholder="How was this sound made?"></textarea>
<input type="hidden" name="csrf_token" value="{{ csrf_token }}">
<button class="btn btn-coral px-4" type="submit">Upload sound</button></form></main></body></html>
"""


SOUND_PAGE = """
<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ sound.title }} | Soundroom</title><link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
<style>body{color:#171923;background:#fff}.detail-wrap{max-width:920px}.eyebrow{color:#687083;font-size:.82rem;font-weight:700;letter-spacing:.08em;text-transform:uppercase}.sound-player{padding:20px 0;border-top:1px solid #e8e9ed;border-bottom:1px solid #e8e9ed}.waveform{--waveform-color:#56a978;display:block;width:100%;height:82px;margin-bottom:8px}.download-icon-button{display:inline-grid;width:36px;height:36px;padding:0;place-items:center}.download-icon-button svg{width:18px;height:18px}.metadata{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1px;background:#e8e9ed;border:1px solid #e8e9ed}.metadata div{padding:14px;background:#fff}.metadata dt{color:#687083;font-size:.78rem;font-weight:600}.metadata dd{margin:4px 0 0;font-weight:600}.tag-link{display:inline-block;padding:4px 10px;border:1px solid #e3e5e9;border-radius:999px;color:#434b5d;font-size:.86rem}</style></head>
<body><main class="container detail-wrap py-4 py-md-5"><a href="{{ back_url }}" class="text-decoration-none">&larr; {{ back_label }}</a>
<header class="py-4"><p class="eyebrow mb-2">{{ sound.category }} · {{ sound.fileType|upper }}</p><h1 class="display-6 fw-bold">{{ sound.title }}</h1><p class="text-secondary mb-0">Uploaded by {{ sound.username }} on {{ sound.uploaded }}</p></header>
<section class="sound-player" aria-label="Sound player"><canvas class="waveform" data-audio-waveform role="img" aria-label="Waveform for {{ sound.title }}"></canvas><audio class="w-100" controls preload="metadata" src="{{ sound.audio_url }}">Your browser does not support audio playback.</audio></section>
<div class="d-flex flex-wrap gap-2 align-items-center py-3"><a class="btn btn-dark download-icon-button" href="{{ sound.download_url }}" aria-label="Download {{ sound.title }}" title="Download {{ sound.title }}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><path d="m7 10 5 5 5-5"></path><path d="M12 15V3"></path></svg></a><span class="text-secondary small">{{ sound.downloads }} downloads · {{ sound.previews }} previews</span></div>
<section class="py-3"><h2 class="h5">About this sound</h2><p class="mb-0">{{ sound.description or 'No description provided.' }}</p></section>
<section class="py-3"><h2 class="h5">Tags</h2><div class="d-flex flex-wrap gap-2">{% for tag in sound.tags.split(',') %}<a class="tag-link" href="{{ url_for('search_sounds', q=tag.strip()) }}">{{ tag.strip() }}</a>{% endfor %}</div></section>
<section class="py-3"><h2 class="h5">Audio details</h2><dl class="metadata mb-0"><div><dt>Duration</dt><dd>{{ sound.duration }}</dd></div><div><dt>File size</dt><dd>{{ sound.fileSizeLabel }}</dd></div><div><dt>Format</dt><dd>{{ sound.fileType|upper }}</dd></div><div><dt>Sample rate</dt><dd>{{ sound.sampleRateKHz }}</dd></div><div><dt>Bit depth</dt><dd>{{ sound.bitDepth ~ ' bit' if sound.bitDepth else 'Not reported' }}</dd></div><div><dt>Channels</dt><dd>{{ sound.channels }} {{ 'channel' if sound.channels == 1 else 'channels' }}</dd></div><div><dt>Category</dt><dd>{{ sound.category }}</dd></div><div><dt>License</dt><dd>{{ sound.licenseType }}</dd></div></dl></section>
</main><script src="{{ url_for('static', filename='audio-waveform.js') }}" defer></script></body></html>
"""


if __name__ == "__main__":
    app.run(debug=True)