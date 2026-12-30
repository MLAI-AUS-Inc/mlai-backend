"""What kind of picture somebody chose.

A JPG from a phone or a camera can carry a second picture behind the first, such as how far away things are or a large preview. Every
browser shows it as the photo it is. Pillow opens it as ``MPO`` with two frames, so a list of allowed kinds turned such a photo away as "not an
image", and a count of its frames took it for an animation.
"""


def kind_of(image) -> str:
    """The kind of an opened picture as people know it, such as ``JPEG``, ``PNG`` or ``WEBP``."""
    return "JPEG" if image.format == "MPO" else image.format or ""


def moves(image) -> bool:
    """Whether it is an animation. The pictures behind a JPG aren't: only the first one is ever shown."""
    return kind_of(image) != "JPEG" and getattr(image, "n_frames", 1) != 1
