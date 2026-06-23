import io

import pytest

import app as video_app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(
        video_app,
        "process_video",
        lambda source, output, thumbnail: output.write_bytes(source.read_bytes()),
    )
    application = video_app.create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.sqlite3"),
            "LOCAL_VIDEO_DIR": str(tmp_path / "videos"),
            "SECRET_KEY": "test",
        }
    )
    return application.test_client()


def register(client, username="creator"):
    return client.post(
        "/register",
        data={"username": username, "email": f"{username}@example.com", "password": "password123"},
        follow_redirects=True,
    )


def upload_video(client, title="Demo clip"):
    return client.post(
        "/upload",
        data={
            "title": title,
            "description": "A test description",
            "video": (io.BytesIO(b"video-content"), "demo.mp4"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def video_id(client):
    return client.get("/").data.split(b"/watch/")[1].split(b'"')[0].decode()


def test_register_upload_search_and_profile(client):
    register(client)
    response = upload_video(client)
    assert b"Demo clip" in response.data
    assert b"ready to stream" in response.data
    assert b"Demo clip" in client.get("/?q=Demo").data
    assert b"Demo clip" in client.get("/profile/creator").data


def test_stream_supports_range_requests(client):
    register(client)
    upload_video(client)
    response = client.get(f"/stream/{video_id(client)}", headers={"Range": "bytes=0-4"})
    assert response.status_code == 206
    assert response.data == b"video"


def test_views_likes_and_comments(client):
    register(client)
    upload_video(client)
    identifier = video_id(client)
    watched = client.get(f"/watch/{identifier}")
    assert b"1 views" in watched.data
    liked = client.post(f"/like/{identifier}", follow_redirects=True)
    assert b"1 Liked" in liked.data
    commented = client.post(f"/comment/{identifier}", data={"body": "Fantastic work!"}, follow_redirects=True)
    assert b"Fantastic work!" in commented.data
    assert b"1 views" in commented.data


def test_profile_shows_creator_stats(client):
    register(client)
    upload_video(client)
    client.get(f"/watch/{video_id(client)}")
    response = client.get("/profile/creator")
    assert b"1 videos" in response.data
    assert b"1 views" in response.data


def test_upload_and_delete_require_login(client):
    response = upload_video(client)
    assert b"Sign in to continue" in response.data
    register(client)
    upload_video(client)
    identifier = video_id(client)
    response = client.post(f"/delete/{identifier}", follow_redirects=True)
    assert b"Your studio is ready" in response.data


def test_rejects_unsupported_extension(client):
    register(client)
    response = client.post(
        "/upload",
        data={"video": (io.BytesIO(b"nope"), "notes.txt")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert b"Unsupported video format" in response.data
