import pytest

from rss_automated.canonical import (
    canonicalize, is_safe_media_url, key_from_archive_line, normalize_url, youtube_id,
)

VID = "dQw4w9WgXcQ"


@pytest.mark.parametrize("url", [
    f"https://www.youtube.com/watch?v={VID}",
    f"https://youtube.com/watch?v={VID}&t=42s&feature=share",
    f"https://m.youtube.com/watch?v={VID}",
    f"https://music.youtube.com/watch?v={VID}&list=RD123",
    f"https://youtu.be/{VID}",
    f"https://youtu.be/{VID}?si=abcdef",
    f"https://www.youtube.com/shorts/{VID}",
    f"https://www.youtube.com/live/{VID}?feature=shared",
    f"https://www.youtube.com/embed/{VID}",
    f"https://www.youtube-nocookie.com/embed/{VID}",
    f"http://www.youtube.com/v/{VID}",
])
def test_every_youtube_form_has_one_key(url):
    c = canonicalize(url)
    assert c.key == f"youtube:{VID}"
    assert c.url == f"https://www.youtube.com/watch?v={VID}"


def test_shorts_hint_does_not_change_key():
    c = canonicalize(f"https://www.youtube.com/shorts/{VID}")
    assert c.media_kind == "short"
    assert c.key == canonicalize(f"https://youtu.be/{VID}").key


def test_feed_video_id_wins():
    assert canonicalize("https://example.com/whatever", VID).key == f"youtube:{VID}"


def test_non_video_youtube_urls_are_not_videos():
    assert youtube_id("https://www.youtube.com/@3blue1brown") is None
    assert youtube_id("https://www.youtube.com/watch?v=short") is None
    assert youtube_id("https://notyoutube.com/watch?v=" + VID) is None


def test_generic_normalisation():
    a = normalize_url("HTTP://WWW.Example.com:80/post/1/?utm_source=x&b=2&a=1#comments")
    b = normalize_url("https://example.com/post/1?a=1&b=2&fbclid=zzz")
    assert a == b == "https://example.com/post/1?a=1&b=2"


def test_generic_keeps_meaningful_query_and_port():
    assert normalize_url("https://example.com:8443/x?id=5") == "https://example.com:8443/x?id=5"


def test_archive_line_keys():
    assert key_from_archive_line(f"youtube {VID}") == [f"youtube:{VID}", f"youtube {VID}"]
    assert key_from_archive_line("Vimeo 12345") == ["vimeo 12345"]
    assert key_from_archive_line("garbage") == []


def test_safe_media_url():
    assert is_safe_media_url("https://example.com/v")
    assert not is_safe_media_url("file:///etc/passwd")
    assert not is_safe_media_url("--exec=rm")
    assert not is_safe_media_url("javascript:alert(1)")
