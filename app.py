import colorsys
import json
import os
import re
import ssl
import uuid
from contextlib import closing, contextmanager
from urllib.parse import unquote, urlparse

import pg8000.dbapi
import requests
from colorthief import ColorThief
from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from PIL import Image, UnidentifiedImageError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "development-only-change-me")
app.config.update(UPLOAD_FOLDER="static/uploads", MAX_CONTENT_LENGTH=10 * 1024 * 1024)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
HF_API_URL = "https://api-inference.huggingface.co/models/briaai/RMBG-1.4"
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,40}$")
CATEGORIES = {"Top", "Bottom", "Dress", "Outerwear", "Shoes / accessory"}


def get_db_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("The database is not configured yet. Add DATABASE_URL in Render.")
    parsed = urlparse(database_url)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.username or not parsed.path:
        raise RuntimeError("DATABASE_URL is not a valid PostgreSQL connection URL.")
    # Aiven's Service URI uses sslmode=require. Encrypt traffic without trying
    # to validate its provider-specific CA through the host's certificate store.
    ssl_context = ssl.create_default_context()
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    return pg8000.dbapi.connect(
        user=unquote(parsed.username), password=unquote(parsed.password or ""),
        host=parsed.hostname, port=parsed.port or 5432,
        database=parsed.path.lstrip("/"), ssl_context=ssl_context, timeout=8,
    )


@contextmanager
def db_cursor(connection):
    """pg8000 cursors need explicit closing; keep every database route safe."""
    cursor = connection.cursor()
    try:
        yield cursor
    finally:
        cursor.close()


def database_error_message(error):
    """Give the owner an actionable message without exposing database details."""
    message = str(error).lower()
    if "password authentication failed" in message:
        return "Database login was rejected. Replace DATABASE_URL with Aiven's current PostgreSQL connection URL."
    if "could not translate host name" in message or "connection refused" in message:
        return "The app cannot reach the database. Check the DATABASE_URL copied from Aiven."
    return "The database is unavailable. Check the Render logs for the database error, then try again."


def ensure_style_tables(connection):
    """Create the small PostgreSQL schema used by the dashboard."""
    with db_cursor(connection) as cursor:
        cursor.execute(
            """CREATE TABLE IF NOT EXISTS users (
                username VARCHAR(100) PRIMARY KEY,
                password_hash TEXT NOT NULL,
                skin_tone VARCHAR(20) NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)"""
        )
        cursor.execute(
            """CREATE TABLE IF NOT EXISTS style_reports (
                id BIGSERIAL PRIMARY KEY, username VARCHAR(100) NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                category VARCHAR(40) NOT NULL, colors_json JSONB NOT NULL,
                recommendation TEXT NOT NULL, is_favorite BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)"""
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_style_reports_user_created ON style_reports (username, created_at DESC)")
    connection.commit()


def allowed_file(filename):
    return bool(filename and "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS)


def remove_file(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def save_valid_image(upload, prefix):
    if not upload or not allowed_file(upload.filename):
        raise ValueError("Please choose a JPG, PNG, or WebP image.")
    filename = f"{prefix}_{uuid.uuid4().hex}_{secure_filename(upload.filename)}"
    path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    upload.save(path)
    try:
        with Image.open(path) as image:
            image.verify()
        # Resizing once keeps the AI request fast and costs no extra server memory.
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail((1600, 1600))
            image.save(path, "JPEG", quality=88, optimize=True)
    except (UnidentifiedImageError, OSError, ValueError) as error:
        remove_file(path)
        raise ValueError("That file is not a valid image.") from error
    return path


def get_skin_profile(r, g, b):
    luminance = .299 * r + .587 * g + .114 * b
    depth = "Fair" if luminance > 180 else "Medium" if luminance > 130 else "Dark" if luminance > 80 else "Deep"
    undertone = "NEUTRAL" if abs(r - b) < 25 else "OLIVE" if g > b + 15 and r < g + 35 else "WARM" if r > b + 30 else "COOL"
    return f"{depth} skin with {undertone.title()} undertones", undertone


def get_color_name_and_tone(r, g, b):
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    h *= 360
    if v < .15: return "Black / Very Dark", "NEUTRAL"
    if v > .9 and s < .1: return "Pure White", "NEUTRAL"
    if s < .15: return ("Light Gray" if v > .7 else "Dark Gray / Charcoal" if v < .4 else "Gray"), "NEUTRAL"
    if h < 15 or h >= 345: base, tone = "Red / Pink", "WARM"
    elif h < 45: base, tone = "Orange / Brown / Peach", "WARM"
    elif h < 75: base, tone = "Yellow", "WARM"
    elif h < 160: base, tone = "Green", "WARM" if h < 120 else "COOL"
    elif h < 260: base, tone = "Blue", "COOL"
    elif h < 315: base, tone = "Purple", "COOL"
    else: base, tone = "Pink / Magenta", "COOL"
    modifier = "Dark " if v < .4 else "Pale / Pastel " if v > .8 and s < .4 else "Muted / Faded " if s < .4 else ""
    return modifier + base, tone


def extract_palette(image_path):
    token = os.environ.get("HF_TOKEN")
    if not token:
        raise RuntimeError("The styling AI is not configured yet.")
    try:
        with open(image_path, "rb") as file:
            response = requests.post(HF_API_URL, headers={"Authorization": f"Bearer {token}"}, data=file.read(), timeout=90)
    except requests.RequestException as error:
        raise RuntimeError("The styling AI is taking too long to respond. Please try again in a minute.") from error
    if response.status_code != 200:
        raise RuntimeError("The background-removal service is busy. Please try again in a minute.")
    output_path = f"{image_path}.png"
    try:
        with open(output_path, "wb") as file:
            file.write(response.content)
        with Image.open(output_path) as image:
            image = image.convert("RGBA")
            image.thumbnail((180, 180))
            colors = image.getcolors(maxcolors=180 * 180) or []
    except (UnidentifiedImageError, OSError) as error:
        raise RuntimeError("The styling AI returned an unreadable image. Try another photo.") from error
    finally:
        remove_file(output_path)
    palette = []
    for _, rgba in sorted(((n, rgba) for n, rgba in colors if rgba[3] > 200), reverse=True):
        rgb = rgba[:3]
        if all(sum((a - b) ** 2 for a, b in zip(rgb, item["rgb"])) ** .5 >= 60 for item in palette):
            name, tone = get_color_name_and_tone(*rgb)
            palette.append({"rgb": rgb, "hex": "#%02x%02x%02x" % rgb, "name": name, "tone": tone})
        if len(palette) == 3: break
    if not palette:
        raise RuntimeError("I could not identify outfit colours. Try a brighter photo with one item in frame.")
    return palette


def build_style_advice(palette, user_tone, category):
    matching = next((color for color in palette if color["tone"] in {user_tone, "NEUTRAL"}), None)
    hero = (matching or palette[0])["name"]
    headline = f"{hero} works well with your {user_tone.title()} undertone." if matching else f"{hero} is bold against your {user_tone.title()} undertone—balance it with a neutral near your face."
    tips = {
        "Top": "Pair it with dark denim, cream, or charcoal bottoms for an easy repeatable look.",
        "Bottom": "Use a solid top in ivory, navy, or charcoal so this piece stays the focus.",
        "Dress": "Add one neutral layer and simple accessories so the colour palette reads intentional.",
        "Outerwear": "Keep the layer underneath neutral and repeat one colour from this piece in an accessory.",
        "Shoes / accessory": "Use it as the accent; repeat one small colour detail elsewhere in the outfit.",
    }
    return {"headline": headline, "pairing": tips[category], "hero": hero}


def recent_reports(username):
    try:
        with closing(get_db_connection()) as connection:
            ensure_style_tables(connection)
            with db_cursor(connection) as cursor:
                cursor.execute("SELECT id, category, colors_json, recommendation, is_favorite, created_at FROM style_reports WHERE username=%s ORDER BY is_favorite DESC, created_at DESC LIMIT 8", (username,))
                columns = [column[0] for column in cursor.description]
                reports = [dict(zip(columns, row)) for row in cursor.fetchall()]
        for report in reports:
            colors = report.pop("colors_json")
            report["colors"] = colors if isinstance(colors, list) else json.loads(colors)
            recommendation = report["recommendation"]
            report["recommendation"] = recommendation if isinstance(recommendation, dict) else json.loads(recommendation)
        return reports
    except (pg8000.dbapi.DatabaseError, RuntimeError, json.JSONDecodeError):
        app.logger.exception("Could not load saved style reports")
        return []


def save_report(username, category, palette, advice):
    try:
        with closing(get_db_connection()) as connection:
            ensure_style_tables(connection)
            with db_cursor(connection) as cursor:
                cursor.execute(
                    "INSERT INTO style_reports (username, category, colors_json, recommendation) VALUES (%s, %s, %s::jsonb, %s) RETURNING id",
                    (username, category, json.dumps(palette), json.dumps(advice)),
                )
                report_id = cursor.fetchone()[0]
            connection.commit()
        return report_id
    except (pg8000.dbapi.DatabaseError, RuntimeError):
        app.logger.exception("Could not save a style report")
        return None


@app.errorhandler(413)
def file_too_large(_error):
    flash("Please upload an image smaller than 10 MB.", "error")
    return redirect(url_for("home"))


@app.get("/")
def home():
    return render_template("index.html", reports=recent_reports(session["username"]) if "username" in session else [])


@app.post("/register")
def register():
    username, password = request.form.get("username", "").strip(), request.form.get("password", "")
    if not USERNAME_PATTERN.fullmatch(username):
        flash("Use 3–40 letters, numbers, dots, hyphens, or underscores for your username.", "error")
        return redirect(url_for("home"))
    if len(password) < 8:
        flash("Use a password with at least 8 characters.", "error")
        return redirect(url_for("home"))
    path = None
    try:
        path = save_valid_image(request.files.get("skin_photo"), "skin")
        profile, tone = get_skin_profile(*ColorThief(path).get_color(quality=2))
        password_hash = generate_password_hash(password)
        with closing(get_db_connection()) as connection:
            ensure_style_tables(connection)
            with db_cursor(connection) as cursor:
                cursor.execute("INSERT INTO users (username, password_hash, skin_tone) VALUES (%s, %s, %s)", (username, password_hash, tone))
            connection.commit()
    except pg8000.dbapi.IntegrityError:
        flash("That username is already in use. Please log in instead.", "error")
        return redirect(url_for("home"))
    except (ValueError, RuntimeError, pg8000.dbapi.DatabaseError) as error:
        app.logger.exception("Could not create an account")
        flash(str(error) if isinstance(error, (ValueError, RuntimeError)) else database_error_message(error), "error")
        return redirect(url_for("home"))
    finally:
        remove_file(path)
    session.clear(); session.update(username=username, skin_tone=tone, full_profile=profile)
    flash("Your colour profile is ready. Upload your first outfit when you are ready.", "success")
    return redirect(url_for("home"))


@app.post("/login")
def login():
    username, password = request.form.get("username", "").strip(), request.form.get("password", "")
    try:
        with closing(get_db_connection()) as connection:
            ensure_style_tables(connection)
            with db_cursor(connection) as cursor:
                cursor.execute("SELECT username, password_hash, skin_tone FROM users WHERE username=%s", (username,))
                row = cursor.fetchone()
                user = dict(zip([column[0] for column in cursor.description], row)) if row else None
                valid = bool(user and user.get("password_hash") and check_password_hash(user["password_hash"], password))
                if not valid:
                    flash("Incorrect username or password.", "error")
                    return redirect(url_for("home"))
    except (pg8000.dbapi.DatabaseError, RuntimeError) as error:
        app.logger.exception("Login database request failed")
        flash(database_error_message(error) if isinstance(error, pg8000.dbapi.DatabaseError) else str(error), "error")
        return redirect(url_for("home"))
    session.clear(); session.update(username=user["username"], skin_tone=user["skin_tone"], full_profile=f"Saved profile ({user['skin_tone'].title()} undertones)")
    return redirect(url_for("home"))


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


@app.post("/analyze")
def analyze_outfit():
    if "skin_tone" not in session:
        flash("Please log in before analyzing an outfit.", "error")
        return redirect(url_for("home"))
    path = None
    try:
        category = request.form.get("category", "Top")
        category = category if category in CATEGORIES else "Top"
        path = save_valid_image(request.files.get("outfit"), "outfit")
        palette = extract_palette(path)
        advice = build_style_advice(palette, session["skin_tone"], category)
        report_id = save_report(session["username"], category, palette, advice)
        if report_id is None: flash("Your report is ready, but it could not be saved to history this time.", "warning")
        return render_template("report.html", palette=palette, advice=advice, category=category, report_id=report_id)
    except (ValueError, RuntimeError, OSError) as error:
        app.logger.exception("Outfit analysis failed")
        flash(str(error), "error")
        return redirect(url_for("home"))
    except Exception:
        app.logger.exception("Unexpected outfit analysis failure")
        flash("The outfit could not be analysed this time. Please try a smaller JPG or PNG photo in a moment.", "error")
        return redirect(url_for("home"))
    finally:
        remove_file(path)


@app.post("/reports/<int:report_id>/favorite")
def toggle_favorite(report_id):
    if "username" not in session: abort(401)
    try:
        with closing(get_db_connection()) as connection:
            ensure_style_tables(connection)
            with db_cursor(connection) as cursor:
                cursor.execute("UPDATE style_reports SET is_favorite = NOT is_favorite WHERE id=%s AND username=%s", (report_id, session["username"]))
            connection.commit()
    except (pg8000.dbapi.DatabaseError, RuntimeError):
        app.logger.exception("Could not update a favourite style report")
        flash("Could not update that saved look. Please try again.", "error")
    return redirect(url_for("home"))


if __name__ == "__main__":
    app.run(debug=True)
