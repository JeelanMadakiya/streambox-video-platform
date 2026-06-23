# StreamBox

A modern multi-user Flask video streaming platform. Creators can publish and manage videos while viewers discover, search, like, and comment on content.

## Features

- Video upload and FFmpeg transcoding to H.264/AAC MP4
- Automatic thumbnail generation with FFmpeg
- Browser streaming with HTTP range request support
- Secure registration, login, logout, and password hashing
- Creator profiles with editable bios
- Search across titles, descriptions, and creators
- Video views, likes, and comments
- Creator Studio for uploads, analytics, and deletion
- Modern responsive discovery and watch interfaces
- Local storage by default, optional private AWS S3 storage
- SQLite metadata database

## Run locally

1. Install Python 3.10+ and FFmpeg.
2. Create and activate a virtual environment.
3. Install dependencies and run the app:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

Without FFmpeg, existing MP4 files can still be uploaded, but other formats and automatic thumbnails require FFmpeg.

## AWS S3

Copy `.env.example` to `.env`, set `STORAGE_BACKEND=s3`, and provide the S3 configuration and AWS credentials. Load the environment variables before starting the app. Videos remain private and are streamed through one-hour presigned URLs.

## Tests

```powershell
pytest
```

## Production notes

For a production deployment, run transcoding in a background task queue, add CSRF protection and email verification, validate file contents, rate-limit social actions, and serve video files through a CDN.
# streambox-video-platform
