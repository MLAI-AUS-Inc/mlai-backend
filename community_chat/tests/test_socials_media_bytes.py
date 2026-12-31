"""Offline destination and byte checks. No decoder processes or provider requests."""

from hashlib import sha256
from io import BytesIO
from struct import pack
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from PIL.PngImagePlugin import PngInfo

from community_chat.socials import CalendarError
from community_chat.socials_media_bytes import detect_mime, inspect_media


def picture(fmt="PNG", dimensions=(600, 600), mode="RGB", **options):
    file = BytesIO()
    Image.new(mode, dimensions).save(file, format=fmt, **options)
    return file.getvalue()


def box(kind, payload):
    return pack(">I4s", 8 + len(payload), kind) + payload


def movie(*, brand=b"isom", seconds=4, codec=b"avc1", handler=b"vide", offset=0,
          ref=b"url ", flags=1, dimensions=(360, 640), rate=30):
    """Small synthetic container with a single track and self-contained samples."""
    ftyp = box(b"ftyp", brand + bytes(4))
    ticks = bytes(12) + pack(">II", 1000, seconds * 1000)
    count = seconds * rate
    sample = b"\x00\x00\x00\x04\x65\x88\x84\x21"
    config = box(b"avcC", b"\x01\x64\x00\x1f\xff\xe1\x00\x01\x67\x01\x00\x01\x68")
    entry = bytes(6) + b"\0\1" + bytes(16) + pack(">HH", *dimensions) + bytes(50) + config
    table = (
        box(b"stsd", pack(">II", 0, 1) + box(codec, entry))
        + box(b"stsz", pack(">III", 0, len(sample), count))
        + box(b"stco", pack(">III", 0, 1, len(ftyp) + 8 + offset))
    )
    refs = box(b"dref", pack(">II", 0, 1) + box(ref, pack(">I", flags)))
    info = box(b"dinf", refs) + box(b"stbl", table)
    media = box(b"mdhd", ticks) + box(b"hdlr", bytes(8) + handler) + box(b"minf", info)
    return (ftyp + box(b"mdat", sample * count)
            + box(b"moov", box(b"mvhd", ticks) + box(b"trak", box(b"mdia", media))))


class SocialMediaBytesTests(TestCase):
    def inspect(self, data, mime="image/png", platform="instagram", **options):
        return inspect_media(BytesIO(data), mime, platform, size=len(data), **options)

    def test_png_accepted_without_jpeg_roundtrip_or_leaking_metadata(self):
        meta = PngInfo()
        meta.add_text("Comment", "private image metadata")
        raw = picture(pnginfo=meta)
        for platform in ("linkedin", "instagram", "twitter", "facebook"):
            with self.subTest(platform=platform):
                result = self.inspect(raw, platform=platform)
                self.assertEqual(result.mime, "image/png")
                self.assertEqual((result.width, result.height), (600, 600))
                self.assertIsNone(result.duration)
                self.assertEqual(result.file.tell(), 0)
                data = result.file.read()
                self.assertNotIn(b"private image metadata", data)
                self.assertEqual(result.sha256, sha256(data).hexdigest())
                self.assertEqual(result.size, len(data))
                self.assertEqual(Image.open(BytesIO(data)).format, "PNG")

    def test_tiktok_white_matte_and_bounded_aspect_preserving_resize(self):
        raw = picture(dimensions=(1200, 1600), mode="RGBA")
        result = self.inspect(raw, platform="tiktok")
        self.assertEqual(result.mime, "image/jpeg")
        self.assertIn("white background", result.conversion)
        self.assertEqual((result.width, result.height), (1080, 1440))
        self.assertEqual(self.inspect(raw, platform="tiktok").sha256, result.sha256)
        self.assertEqual(Image.open(result.file).getpixel((4, 4)), (255, 255, 255))

    def test_supported_still_images_and_orientation(self):
        exif = Image.Exif()
        exif[274] = 6  # Rotate 90 degrees clockwise.
        jpeg = self.inspect(picture("JPEG", (900, 600), exif=exif), "image/jpeg")
        self.assertEqual((jpeg.width, jpeg.height), (600, 900))
        self.assertFalse(Image.open(jpeg.file).getexif())
        for fmt in ("GIF", "WEBP", "BMP"):
            raw = picture(fmt)
            file = BytesIO(raw)
            file.seek(8)
            mime = detect_mime(file)
            self.assertEqual(file.tell(), 0)
            self.assertEqual(mime, "image/" + fmt.lower())
            self.assertEqual(self.inspect(raw, mime).mime, "image/png")

    def test_reject_unsupported_animated_or_damaged_images(self):
        animated = picture("GIF", save_all=True, append_images=[Image.new("RGB", (600, 600), "red")])
        for data, mime in ((b"<svg>", "image/svg+xml"), (b"<html>error", "image/png"),
                           (picture(), "image/jpeg"), (picture()[:-24], "image/png"),
                           (picture("JPEG")[:64], "image/jpeg"), (animated, "image/gif")):
            with self.subTest(mime=mime), self.assertRaises(CalendarError):
                self.inspect(data, mime)

    def test_enforce_actual_size_and_pixel_cap_before_decode(self):
        raw = picture()
        for size in (True, 0, len(raw) - 1, len(raw) + 1, 500 * 1024 * 1024 + 1):
            with self.subTest(size=size), self.assertRaises(CalendarError):
                inspect_media(BytesIO(raw), "image/png", "twitter", size=size)
        wide = picture(dimensions=(8193, 1))
        with patch("PIL.PngImagePlugin.PngImageFile.load", side_effect=AssertionError), self.assertRaises(CalendarError):
            self.inspect(wide)

    def test_destination_restrictions_no_silent_crop_or_wrong_media_type(self):
        for platform, dimensions in (("linkedin", (550, 400)), ("twitter", (2, 2)),
                                     ("instagram", (1080, 2400)), ("youtube", (1080, 1920))):
            with self.subTest(platform=platform), self.assertRaises(CalendarError):
                self.inspect(picture(dimensions=dimensions), platform=platform)

    def test_mp4_and_mov_read_duration_dimensions_rewind_no_reencoding(self):
        for brand, mime in ((b"isom", "video/mp4"), (b"qt  ", "video/quicktime")):
            raw = movie(brand=brand)
            result = self.inspect(raw, mime, "tiktok")
            self.assertEqual((result.width, result.height, result.duration), (360, 640, 4))
            self.assertEqual(result.file.read(), raw)
            self.assertIsNone(result.conversion)
            self.assertEqual(result.sha256, sha256(raw).hexdigest())

    def test_no_external_references_missing_video_or_forged_lengths(self):
        for raw in (movie(ref=b"urn "), movie(flags=0), movie(offset=5000000),
                    movie(handler=b"soun"), movie(codec=b"encv"), movie(brand=b"qt  "),
                    movie()[:-1], movie()[:24], b"\x00\x00\x00\x10ftypmp42" + bytes(32)):
            with self.assertRaises(CalendarError):
                self.inspect(raw, "video/mp4")

    def test_video_destination_limits_include_linkedin_identity(self):
        for platform, raw in (("tiktok", movie(seconds=2)), ("tiktok", movie(rate=5)),
                              ("twitter", movie(dimensions=(2000, 2000))), ("linkedin", movie(seconds=601))):
            with self.subTest(platform=platform), self.assertRaises(CalendarError):
                self.inspect(raw, "video/mp4", platform)
        self.assertEqual(self.inspect(movie(seconds=601), "video/mp4", "linkedin", organization=True).duration, 601)


class ConnectorTransportTests(TestCase):
    def test_exact_source_and_public_dns_before_tls(self):
        from contextlib import ExitStack
        from rest_framework.exceptions import ValidationError
        from startup_updates.mcp.social_files import download

        with ExitStack() as stack, patch("socket.getaddrinfo") as dns, patch("socket.create_connection") as connect:
            for address in ("http://files.oaiusercontent.com/file", "https://files.oaiusercontent.com.evil.org/x",
                            "https://user@files.oaiusercontent.com/x", "https://files.oaiusercontent.com:444/x",
                            "https://files.oaiusercontent.com//attacker", "https://files.oaiusercontent.com/x#y",
                            "https://127.0.0.1/x", "https://files.oaiusercontent.com/\n"):
                with self.assertRaises(ValidationError):
                    download(stack, [{"file_id": "f", "download_url": address}], {0})
            dns.assert_not_called()
            for ip in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "::1", "::ffff:127.0.0.1"):
                dns.return_value = [(None, None, None, None, (addr, 443)) for addr in ("8.8.8.8", ip)]
                with self.assertRaises(ValidationError):
                    download(stack, [{"file_id": "f", "download_url": "https://files.oaiusercontent.com/x"}], {0})
            connect.assert_not_called()

    def test_no_redirects_compression_excess_or_truncated_bytes(self):
        from contextlib import ExitStack
        from rest_framework.exceptions import ValidationError
        from startup_updates.mcp.social_files import download

        raw = picture()
        item = {"file_id": "f", "download_url": "https://files.oaiusercontent.com/x?sig=secret"}
        for status, headers in ((302, {}), (200, {"Content-Encoding": "gzip"}),
                                (200, {"Content-Length": str(len(raw)+1)}),
                                (200, {"Content-Length": str(600*1024*1024)}),
                                (200, {"Content-Type": "text/html"})):
            with ExitStack() as stack, patch("startup_updates.mcp.social_files._Connection") as connection:
                response = connection.return_value.getresponse.return_value.__enter__.return_value
                response.status = status
                response.getheader.side_effect = headers.get
                response.read1.side_effect = [raw, b""]
                with self.assertRaises(ValidationError) as error:
                    download(stack, [item], {0})
                self.assertNotIn("secret", str(error.exception))
                connection.return_value.request.assert_called_once()
                connection.return_value.close.assert_called_once()
