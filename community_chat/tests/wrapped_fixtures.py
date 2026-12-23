"""An in-memory stand-in for the private bucket, and sample media, for Wrapped tests."""

import io
from types import SimpleNamespace
from urllib.parse import urlencode

from google.api_core.exceptions import NotFound, PreconditionFailed
from PIL import Image

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
JPEG_HEAD = b"\xff\xd8\xff\xe0"


def photo(kind="JPEG", size=(640, 480), exif=None):
    out = io.BytesIO()
    picture = Image.new("RGB", size, (200, 120, 40))
    if exif is not None:
        picture.save(out, kind, exif=exif)
    else:
        picture.save(out, kind)
    return out.getvalue()


def poster():
    return photo(size=(1200, 630))


class FakeBlob:
    def __init__(self, bucket, name, generation=None):
        self.bucket, self.name, self.generation = bucket, name, generation
        self.cache_control = None
        self.size = self.content_type = None

    def upload_from_file(self, data, content_type=None, if_generation_match=None, timeout=None):
        if if_generation_match == 0 and self.name in self.bucket.objects:
            raise PreconditionFailed("exists")
        self.bucket.counter += 1
        self.generation = self.bucket.counter
        self.bucket.objects[self.name] = SimpleNamespace(
            name=self.name, generation=self.generation, data=data.read(), content_type=content_type,
            cache_control=self.cache_control,
        )

    def _stored(self):
        found = self.bucket.objects.get(self.name)
        if found is None or (self.generation is not None and int(self.generation) != found.generation):
            raise NotFound(self.name)
        return found

    def generate_signed_url(self, **params):
        self.bucket.signed.append({"name": self.name, **params})
        query = {key: params[key] for key in ("method", "generation", "response_disposition") if params.get(key)}
        return f"https://storage.example.test/{self.name}?{urlencode(query)}"

    def reload(self, timeout=None):
        found = self._stored()
        self.generation, self.size, self.content_type = found.generation, len(found.data), found.content_type

    def download_as_bytes(self, start=0, end=None, timeout=None):
        data = self._stored().data
        return data[start:] if end is None else data[start:end + 1]

    def delete(self, timeout=None):
        self._stored()
        if self.bucket.fail_deletes:
            raise OSError("storage down")
        del self.bucket.objects[self.name]


class FakeBucket:
    """Create-once objects with generations, like the real bucket's contract."""

    def __init__(self):
        self.objects, self.signed, self.counter, self.fail_deletes = {}, [], 100, False

    def blob(self, name, generation=None):
        return FakeBlob(self, name, generation)

    def list_blobs(self, prefix="", versions=False, timeout=None, max_results=None):
        found = [item for name, item in sorted(self.objects.items()) if name.startswith(prefix)]
        return iter(found[:max_results] if max_results else found)

    def put(self, name, data, content_type):
        """What an operator's signed PUT would have stored."""
        self.blob(name).upload_from_file(io.BytesIO(data), content_type=content_type, if_generation_match=0)

    def names(self, prefix="wrapped/"):
        return sorted(name for name in self.objects if name.startswith(prefix))
