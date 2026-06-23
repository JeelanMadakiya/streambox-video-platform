import os
import shutil
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
import click

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY", "dev-secret-change-me"),
        DATABASE=str(Path(app.instance_path) / "videos.sqlite3"),
        MAX_CONTENT_LENGTH=int(os.getenv("MAX_CONTENT_LENGTH_MB", "1024")) * 1024 * 1024,
        STORAGE_BACKEND=os.getenv("STORAGE_BACKEND", "local"),
        LOCAL_VIDEO_DIR=os.getenv("LOCAL_VIDEO_DIR", str(Path(app.instance_path) / "videos")),
        S3_BUCKET=os.getenv("S3_BUCKET"),
        S3_REGION=os.getenv("S3_REGION"),
        S3_PREFIX=os.getenv("S3_PREFIX", "videos"),
    )
    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    Path(app.config["LOCAL_VIDEO_DIR"]).mkdir(parents=True, exist_ok=True)

    def db():
        connection = sqlite3.connect(app.config["DATABASE"])
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def init_db():
        with db() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    bio TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    original_filename TEXT NOT NULL,
                    storage_key TEXT NOT NULL,
                    thumbnail_key TEXT,
                    content_type TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    views INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS likes (
                    user_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, video_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS comments (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    video_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE
                );
                """
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(videos)")}
            migrations = {
                "user_id": "ALTER TABLE videos ADD COLUMN user_id TEXT",
                "description": "ALTER TABLE videos ADD COLUMN description TEXT NOT NULL DEFAULT ''",
                "thumbnail_key": "ALTER TABLE videos ADD COLUMN thumbnail_key TEXT",
                "views": "ALTER TABLE videos ADD COLUMN views INTEGER NOT NULL DEFAULT 0",
            }
            for name, statement in migrations.items():
                if name not in columns:
                    connection.execute(statement)

    def storage():
        return S3Storage(app.config) if app.config["STORAGE_BACKEND"] == "s3" else LocalStorage(Path(app.config["LOCAL_VIDEO_DIR"]))

    init_db()

    @app.before_request
    def load_user():
        g.user = None
        if session.get("user_id"):
            with db() as connection:
                g.user = connection.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()

    @app.template_filter("filesize")
    def filesize(value):
        size = float(value)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.1f} {unit}"
            size /= 1024

    @app.get("/")
    def home():
        query = request.args.get("q", "").strip()
        with db() as connection:
            videos = connection.execute(
                """
                SELECT v.*, u.username,
                       (SELECT COUNT(*) FROM likes WHERE video_id = v.id) AS like_count,
                       (SELECT COUNT(*) FROM comments WHERE video_id = v.id) AS comment_count
                FROM videos v LEFT JOIN users u ON u.id = v.user_id
                WHERE (? = '' OR v.title LIKE ? OR v.description LIKE ? OR u.username LIKE ?)
                ORDER BY v.created_at DESC
                """,
                (query, f"%{query}%", f"%{query}%", f"%{query}%"),
            ).fetchall()
        return render_template("home.html", videos=videos, query=query)

    @app.get("/health")
    def health():
        stylesheet = Path(app.static_folder) / "style.css"
        return {
            "status": "ok",
            "static_folder": app.static_folder,
            "stylesheet_exists": stylesheet.exists(),
        }

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            error = validate_registration(username, email, password)
            if not error:
                try:
                    user_id = uuid.uuid4().hex
                    with db() as connection:
                        connection.execute(
                            "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?)",
                            (user_id, username, email, generate_password_hash(password), "", now()),
                        )
                    session.clear()
                    session["user_id"] = user_id
                    flash("Welcome to StreamBox. Your creator profile is ready.", "success")
                    return redirect(url_for("dashboard"))
                except sqlite3.IntegrityError:
                    error = "That username or email is already registered."
            flash(error, "error")
        return render_template("auth.html", mode="register")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            identity = request.form.get("identity", "").strip()
            with db() as connection:
                user = connection.execute(
                    "SELECT * FROM users WHERE username = ? OR email = ?", (identity, identity.lower())
                ).fetchone()
            if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
                session.clear()
                session["user_id"] = user["id"]
                return redirect(url_for("dashboard"))
            flash("Incorrect username, email, or password.", "error")
        return render_template("auth.html", mode="login")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("home"))

    @app.get("/dashboard")
    @login_required
    def dashboard():
        with db() as connection:
            videos = connection.execute(
                """
                SELECT v.*, (SELECT COUNT(*) FROM likes WHERE video_id = v.id) AS like_count,
                (SELECT COUNT(*) FROM comments WHERE video_id = v.id) AS comment_count
                FROM videos v WHERE user_id = ? ORDER BY created_at DESC
                """,
                (g.user["id"],),
            ).fetchall()
        return render_template("dashboard.html", videos=videos)

    @app.route("/profile/<username>", methods=["GET", "POST"])
    def profile(username):
        with db() as connection:
            user = connection.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if user is None:
                abort(404)
            if request.method == "POST":
                if not g.user or g.user["id"] != user["id"]:
                    abort(403)
                bio = request.form.get("bio", "").strip()[:300]
                connection.execute("UPDATE users SET bio = ? WHERE id = ?", (bio, user["id"]))
                flash("Profile updated.", "success")
                return redirect(url_for("profile", username=username))
            videos = connection.execute(
                """
                SELECT v.*, ? AS username,
                       (SELECT COUNT(*) FROM likes WHERE video_id = v.id) AS like_count
                FROM videos v WHERE user_id = ? ORDER BY created_at DESC
                """,
                (user["username"], user["id"]),
            ).fetchall()
            stats = connection.execute(
                """
                SELECT COUNT(*) AS video_count, COALESCE(SUM(views), 0) AS total_views,
                       (SELECT COUNT(*) FROM likes l JOIN videos lv ON lv.id = l.video_id
                        WHERE lv.user_id = ?) AS total_likes
                FROM videos WHERE user_id = ?
                """,
                (user["id"], user["id"]),
            ).fetchone()
        return render_template("profile.html", profile_user=user, videos=videos, stats=stats)

    @app.post("/upload")
    @login_required
    def upload():
        uploaded = request.files.get("video")
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()[:1000]
        if not uploaded or not uploaded.filename:
            flash("Choose a video file to upload.", "error")
            return redirect(url_for("dashboard"))
        original_name = secure_filename(uploaded.filename)
        extension = Path(original_name).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            flash("Unsupported video format.", "error")
            return redirect(url_for("dashboard"))

        video_id = uuid.uuid4().hex
        temp_dir = Path(app.instance_path) / "processing" / video_id
        temp_dir.mkdir(parents=True, exist_ok=True)
        source, output, thumbnail = temp_dir / f"source{extension}", temp_dir / "stream.mp4", temp_dir / "thumbnail.jpg"
        uploaded.save(source)
        try:
            process_video(source, output, thumbnail)
            key, thumbnail_key = f"{video_id}.mp4", None
            storage().save(output, key, "video/mp4")
            if thumbnail.exists():
                thumbnail_key = f"{video_id}.jpg"
                storage().save(thumbnail, thumbnail_key, "image/jpeg")
            with db() as connection:
                connection.execute(
                    """
                    INSERT INTO videos
                    (id, user_id, title, description, original_filename, storage_key, thumbnail_key,
                     content_type, size, status, views, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (video_id, g.user["id"], title or Path(original_name).stem, description, original_name,
                     key, thumbnail_key, "video/mp4", output.stat().st_size, "ready", 0, now()),
                )
            flash("Video uploaded and ready to stream.", "success")
        except Exception as exc:
            app.logger.exception("Video upload failed")
            flash(f"Upload failed: {exc}", "error")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return redirect(url_for("dashboard"))

    @app.get("/watch/<video_id>")
    def watch(video_id):
        with db() as connection:
            if connection.execute("SELECT 1 FROM videos WHERE id = ?", (video_id,)).fetchone() is None:
                abort(404)
            viewed = set(session.get("viewed_videos", []))
            if video_id not in viewed:
                connection.execute("UPDATE videos SET views = views + 1 WHERE id = ?", (video_id,))
                viewed.add(video_id)
                session["viewed_videos"] = list(viewed)[-200:]
            video = connection.execute(
                """
                SELECT v.*, u.username, (SELECT COUNT(*) FROM likes WHERE video_id = v.id) AS like_count
                FROM videos v LEFT JOIN users u ON u.id = v.user_id WHERE v.id = ?
                """,
                (video_id,),
            ).fetchone()
            comments = connection.execute(
                """
                SELECT c.*, u.username FROM comments c JOIN users u ON u.id = c.user_id
                WHERE c.video_id = ? ORDER BY c.created_at DESC
                """,
                (video_id,),
            ).fetchall()
            liked = bool(g.user and connection.execute(
                "SELECT 1 FROM likes WHERE user_id = ? AND video_id = ?", (g.user["id"], video_id)
            ).fetchone())
        return render_template("watch.html", video=video, comments=comments, liked=liked)

    @app.get("/stream/<video_id>")
    def stream(video_id):
        video = get_video(db, video_id)
        return storage().response(video["storage_key"], video["content_type"])

    @app.get("/thumbnail/<video_id>")
    def thumbnail(video_id):
        video = get_video(db, video_id)
        if not video["thumbnail_key"]:
            abort(404)
        return storage().response(video["thumbnail_key"], "image/jpeg")

    @app.post("/like/<video_id>")
    @login_required
    def like(video_id):
        get_video(db, video_id)
        with db() as connection:
            existing = connection.execute(
                "SELECT 1 FROM likes WHERE user_id = ? AND video_id = ?", (g.user["id"], video_id)
            ).fetchone()
            if existing:
                connection.execute("DELETE FROM likes WHERE user_id = ? AND video_id = ?", (g.user["id"], video_id))
            else:
                connection.execute("INSERT INTO likes VALUES (?, ?, ?)", (g.user["id"], video_id, now()))
        return redirect(url_for("watch", video_id=video_id))

    @app.post("/comment/<video_id>")
    @login_required
    def comment(video_id):
        get_video(db, video_id)
        body = request.form.get("body", "").strip()[:500]
        if body:
            with db() as connection:
                connection.execute("INSERT INTO comments VALUES (?, ?, ?, ?, ?)", (uuid.uuid4().hex, g.user["id"], video_id, body, now()))
        return redirect(url_for("watch", video_id=video_id))

    @app.post("/delete/<video_id>")
    @login_required
    def delete(video_id):
        video = get_video(db, video_id)
        if video["user_id"] != g.user["id"]:
            abort(403)
        storage().delete(video["storage_key"])
        if video["thumbnail_key"]:
            storage().delete(video["thumbnail_key"])
        with db() as connection:
            connection.execute("DELETE FROM videos WHERE id = ?", (video_id,))
        flash("Video deleted.", "success")
        return redirect(url_for("dashboard"))

    @app.errorhandler(413)
    def too_large(_error):
        flash("The uploaded file is too large.", "error")
        return redirect(url_for("dashboard")), 413

    @app.cli.command("regenerate-thumbnails")
    def regenerate_thumbnails():
        """Generate thumbnails for existing locally stored videos."""
        if app.config["STORAGE_BACKEND"] != "local":
            raise click.ClickException("This command currently supports local storage only.")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise click.ClickException("FFmpeg is not installed or is not available in PATH.")

        root = Path(app.config["LOCAL_VIDEO_DIR"])
        generated = 0
        with db() as connection:
            videos = connection.execute(
                "SELECT id, storage_key, thumbnail_key FROM videos"
            ).fetchall()
            for video in videos:
                source = root / video["storage_key"]
                thumbnail_key = video["thumbnail_key"] or f'{video["id"]}.jpg'
                thumbnail = root / thumbnail_key
                if not source.exists() or thumbnail.exists():
                    continue
                generate_thumbnail(ffmpeg, source, thumbnail)
                connection.execute(
                    "UPDATE videos SET thumbnail_key = ? WHERE id = ?",
                    (thumbnail_key, video["id"]),
                )
                generated += 1
        click.echo(f"Generated {generated} thumbnail(s).")

    return app


def login_required(view):
    @wraps(view)
    def wrapped(**kwargs):
        if g.user is None:
            flash("Sign in to continue.", "error")
            return redirect(url_for("login"))
        return view(**kwargs)
    return wrapped


def validate_registration(username, email, password):
    if len(username) < 3 or not username.replace("_", "").isalnum():
        return "Username must be at least 3 characters and use only letters, numbers, or underscores."
    if "@" not in email:
        return "Enter a valid email address."
    if len(password) < 8:
        return "Password must contain at least 8 characters."
    return None


def now():
    return datetime.now(timezone.utc).isoformat()


def get_video(db_factory, video_id):
    with db_factory() as connection:
        video = connection.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
    if video is None:
        abort(404)
    return video


def process_video(source, output, thumbnail):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if source.suffix.lower() != ".mp4":
            raise RuntimeError("FFmpeg is required to process non-MP4 uploads")
        shutil.copy2(source, output)
        return
    transcode = subprocess.run(
        [ffmpeg, "-y", "-i", str(source), "-c:v", "libx264", "-preset", "fast", "-crf", "23",
         "-c:a", "aac", "-movflags", "+faststart", str(output)],
        capture_output=True,
    )
    if transcode.returncode != 0:
        raise RuntimeError("FFmpeg could not process this video")
    generate_thumbnail(ffmpeg, output, thumbnail)


def generate_thumbnail(ffmpeg, source, thumbnail):
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-ss",
            "0.1",
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-vf",
            "scale=1280:-2",
            str(thumbnail),
        ],
        capture_output=True,
    )
    if result.returncode != 0 or not thumbnail.exists():
        raise RuntimeError("FFmpeg could not generate the video thumbnail")


class LocalStorage:
    def __init__(self, root):
        self.root = root

    def save(self, source, key, _content_type):
        shutil.copy2(source, self.root / key)

    def delete(self, key):
        (self.root / key).unlink(missing_ok=True)

    def response(self, key, content_type):
        path = self.root / key
        if not path.exists():
            abort(404)
        return send_file(path, mimetype=content_type, conditional=True)


class S3Storage:
    def __init__(self, config):
        import boto3
        if not config["S3_BUCKET"]:
            raise RuntimeError("S3_BUCKET is required when using S3 storage")
        self.bucket, self.prefix = config["S3_BUCKET"], config["S3_PREFIX"].strip("/")
        self.client = boto3.client("s3", region_name=config["S3_REGION"])

    def _key(self, key):
        return f"{self.prefix}/{key}" if self.prefix else key

    def save(self, source, key, content_type):
        self.client.upload_file(str(source), self.bucket, self._key(key), ExtraArgs={"ContentType": content_type})

    def delete(self, key):
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))

    def response(self, key, _content_type):
        return redirect(self.client.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": self._key(key)}, ExpiresIn=3600))


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)
