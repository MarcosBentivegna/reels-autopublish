import datetime
import json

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
