import base64
import datetime
import io
import json
from urllib import request

from reels_autopublish import cli
from reels_autopublish.buffer import BufferClient


def test_cleanup_dry_run(tmp_path, capsys):
    (tmp_path / "output" / "20200101" / "videos").mkdir(parents=True)
    (tmp_path / "reels.toml").write_text("")
    code = cli.main(["--config", str(tmp_path / "reels.toml"), "cleanup", "--dry-run"])
    assert code == 0
    assert "1 day folder(s)" in capsys.readouterr().out
    assert (tmp_path / "output" / "20200101").exists()
    assert datetime.date.today().year >= 2020


def test_preflight_all_skipped(tmp_path, capsys):
    code = cli.main(["--config", str(tmp_path / "reels.toml"), "preflight", "--skip",
                     "binaries", "disk", "tracks", "state", "drive", "buffer"])
    assert code == 0
    assert "PREFLIGHT OK" in capsys.readouterr().out


def test_publish_reel_reports_and_logs_partial_success(cfg, monkeypatch, capsys):
    monkeypatch.setattr(BufferClient, "load_channels", lambda self: {
        "instagram": "ig", "tiktok": "tk", "youtube": "yt",
    })
    calls = []

    def transport(query, variables, token):
        channel = variables["input"]["channelId"]
        calls.append(channel)
        if channel == "tk":
            raise TimeoutError("response timed out")
        return {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "ig-post"}}}}

    client = BufferClient(cfg, transport=transport, token="token")
    monkeypatch.setattr("reels_autopublish.buffer.BufferClient", lambda cfg: client)
    code = cli.main(["--config", str(cfg.root / "reels.toml"), "publish-reel",
                     "--video-url", "https://example.com/reel.mp4", "--title", "title",
                     "--caption", "caption", "--name", "reel.mp4"])

    output = capsys.readouterr()
    assert code == 1
    assert calls == ["ig", "tk"]
    assert json.loads(output.out) == {"instagram": {"id": "ig-post"}}
    assert "tiktok" in output.err and "Not attempted: youtube" in output.err
    assert cfg.publish_log.read_text().splitlines()[1].endswith(",reel.mp4,,ig-post,,")


def test_upload_video_and_publish_by_asset_id(cfg, monkeypatch, capsys):
    video = cfg.root / "vídeo.MP4"
    video.write_bytes(b"video bytes")
    config = ["--config", str(cfg.root / "reels.toml")]
    posts = []

    def transport(query, variables, token):
        if "organizations" in query:
            return {"data": {"account": {"organizations": [{"id": "org"}]}}}
        posts.append(variables["input"])
        return {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "post"}}}}

    class UploadOpener:
        def open(self, upload, timeout):
            assert upload.full_url == "https://uploads.buffer.com/uploads"
            assert upload.get_method() == "POST"
            assert upload.get_header("Authorization") == "Bearer token"
            assert upload.get_header("Tus-resumable") == "1.0.0"
            assert upload.get_header("Content-type") == "application/offset+octet-stream"
            assert upload.get_header("Content-length") == upload.get_header("Upload-length") == "11"
            metadata = dict(pair.split(" ", 1) for pair in upload.get_header("Upload-metadata").split(","))
            assert base64.b64decode(metadata["filename"]).decode() == video.name
            assert base64.b64decode(metadata["organizationId"]) == b"org"
            assert upload.data.read() == b"video bytes"
            return io.BytesIO(b'{"id":"asset-123","status":"ready"}')

    client = BufferClient(cfg, transport=transport, token="token")
    cfg.secrets_dir.mkdir()
    cfg.buffer_channels.write_text(json.dumps({"instagram": "ig", "youtube": "yt"}))
    monkeypatch.setattr("reels_autopublish.buffer.BufferClient", lambda cfg: client)
    monkeypatch.setattr(request, "build_opener", lambda *handlers: UploadOpener())

    assert cli.main([*config, "buffer-upload", str(video)]) == 0
    asset_id = capsys.readouterr().out.strip()
    assert asset_id == "asset-123"
    assert cli.main([*config, "publish-reel", "--asset-id", asset_id, "--title", "title",
                     "--caption", "caption", "--networks", "instagram", "youtube", "--cover-ms", "2000",
                     "--draft"]) == 0

    instagram, youtube = posts
    assert instagram["assets"] == [{"video": {"id": asset_id, "metadata": {"thumbnailOffset": 2000}}}]
    assert youtube["assets"] == [{"video": {"id": asset_id}}]
    assert youtube["metadata"]["youtube"]["type"] == "short"
    assert all(post["saveToDraft"] for post in posts)
