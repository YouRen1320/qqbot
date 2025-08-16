"""Image-reference validation must trust bounded bytes rather than response headers."""

from qqbot_app.plugin import image_gen


def test_image_magic_detection_accepts_supported_formats_only():
    assert image_gen._image_content_type(b"\x89PNG\r\n\x1a\nrest") == "image/png"
    assert image_gen._image_content_type(b"\xff\xd8\xffrest") == "image/jpeg"
    assert image_gen._image_content_type(b"GIF89arest") == "image/gif"
    assert image_gen._image_content_type(b"RIFF1234WEBPrest") == "image/webp"
    assert image_gen._image_content_type(b"<script>alert(1)</script>") is None
