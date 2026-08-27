import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ.setdefault("DATA_DIR", str(Path(__file__).parent / ".data"))

from app.main import RefreshService, Settings, extract_m3u_url, normalize_https, resolve_m3u_url, validate_playlist


def test_extract_m3u_url_and_upgrade_https() -> None:
    onclick = "copyToClipboard('http://example.com/index.php?s=abc&amp;t=multicast&channels=1&format=m3u'); return false;"
    assert extract_m3u_url(onclick) == "https://example.com/index.php?s=abc&t=multicast&channels=1&format=m3u"


def test_validate_playlist() -> None:
    validate_playlist(b"#EXTM3U\n#EXTINF:-1,Test\nhttp://127.0.0.1/live\n")


def test_normalize_https_keeps_query() -> None:
    assert normalize_https("http://a.test/x?a=1") == "https://a.test/x?a=1"


def test_resolve_m3u_url_prefers_clicked_clipboard_value() -> None:
    copied = "http://clicked.test/index.php?s=new&t=multicast&channels=1&format=m3u"
    onclick = "copyToClipboard('http://fallback.test/index.php?s=old&format=m3u')"
    assert resolve_m3u_url(copied, onclick) == "https://clicked.test/index.php?s=new&t=multicast&channels=1&format=m3u"


def test_refresh_response_is_rendered_after_lock_release() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = RefreshService(Settings("https://example.test", 360, 60, Path(directory)))

            async def fake_fetch() -> dict[str, object]:
                return {
                    "content": b"#EXTM3U\n#EXTINF:-1,Test\nhttp://127.0.0.1/live\n",
                    "selected_ip": "127.0.0.1",
                    "selected_type": "multicast",
                    "upstream_m3u_url": "https://example.test/list.m3u",
                    "channel_count": 1,
                }

            service._fetch_playlist = fake_fetch  # type: ignore[method-assign]
            result = await service.refresh()
            assert result["status"] == "ok"
            assert result["refresh_in_progress"] is False
            assert result["history_count"] == 1

    asyncio.run(run())


def test_history_deduplicates_and_honors_limit() -> None:
    with tempfile.TemporaryDirectory() as directory:
        service = RefreshService(Settings("https://example.test", 360, 60, Path(directory), history_limit=2))

        def result(url: str, ip: str) -> dict[str, object]:
            return {
                "upstream_m3u_url": url,
                "selected_ip": ip,
                "selected_type": "multicast",
                "channel_count": 1,
            }

        service._record_history(result("https://example.test/1.m3u", "1.1.1.1"), "2026-08-07T01:00:00+00:00")
        service._record_history(result("https://example.test/1.m3u", "1.1.1.2"), "2026-08-07T02:00:00+00:00")
        item = service.public_history()["items"][0]
        assert item["success_count"] == 2
        assert item["first_seen_at"] == "2026-08-07T01:00:00+00:00"
        assert item["last_success_at"] == "2026-08-07T02:00:00+00:00"
        assert item["selected_ip"] == "1.1.1.2"

        service._record_history(result("https://example.test/2.m3u", "2.2.2.2"), "2026-08-07T03:00:00+00:00")
        service._record_history(result("https://example.test/3.m3u", "3.3.3.3"), "2026-08-07T04:00:00+00:00")
        assert [item["upstream_m3u_url"] for item in service.public_history()["items"]] == [
            "https://example.test/3.m3u",
            "https://example.test/2.m3u",
        ]


def test_existing_success_state_is_backfilled_into_history() -> None:
    with tempfile.TemporaryDirectory() as directory:
        data_dir = Path(directory)
        state = {
            "status": "ok",
            "last_success_at": "2026-08-07T05:00:00+00:00",
            "selected_ip": "4.4.4.4",
            "selected_type": "multicast",
            "upstream_m3u_url": "https://example.test/current.m3u",
            "channel_count": 160,
        }
        (data_dir / "status.json").write_text(json.dumps(state), encoding="utf-8")

        service = RefreshService(Settings("https://example.test", 360, 60, data_dir))
        history = service.public_history()
        assert history["count"] == 1
        assert history["items"][0]["upstream_m3u_url"] == state["upstream_m3u_url"]
        assert (data_dir / "history.json").exists()
