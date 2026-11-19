import base64
import binascii
import io
import time
from dataclasses import dataclass

from PIL import Image

from .contracts import MAX_IMAGE_BYTES

MAX_IMAGE_PIXELS = 20_000_000
MAX_TOTAL_BYTES = 64 * 1024 * 1024
TTL_SECONDS = 3 * 60 * 60 + 30 * 60
MEDIA_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png"}


@dataclass(frozen=True)
class Photo:
    body: bytes
    media_type: str


def decode_image(encoded: str) -> Photo:
    try:
        body = base64.b64decode(encoded, validate=True)
        if not body or len(body) > MAX_IMAGE_BYTES:
            raise ValueError("La imagen supera el tamaño permitido.")
        with Image.open(io.BytesIO(body), formats=list(MEDIA_TYPES)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("La imagen supera la resolución permitida.")
            image.verify()
            return Photo(body, MEDIA_TYPES[image.format])
    except (binascii.Error, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Adjuntá una imagen JPEG o PNG válida de hasta 5 MiB.") from exc


class ImageVault:
    def __init__(self):
        self._images: dict[int, tuple[Photo, float]] = {}
        self._bytes = 0

    def expire(self) -> None:
        now = time.monotonic()
        for job_id in [job_id for job_id, (_, expiry) in self._images.items() if expiry <= now]:
            self.remove(job_id)

    def can_hold(self, photo: Photo) -> bool:
        self.expire()
        return self._bytes + len(photo.body) <= MAX_TOTAL_BYTES

    def put(self, job_id: int, photo: Photo) -> None:
        self.remove(job_id)
        self._images[job_id] = (photo, time.monotonic() + TTL_SECONDS)
        self._bytes += len(photo.body)

    def get(self, job_id: int) -> Photo | None:
        self.expire()
        entry = self._images.get(job_id)
        return entry[0] if entry else None

    def remove(self, job_id: int) -> None:
        entry = self._images.pop(job_id, None)
        if entry:
            self._bytes -= len(entry[0].body)
