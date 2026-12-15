"""Pack only the idle frames from Chat's approved artwork for account portraits.

Run with desktop/src/features/roo-avatar/assets/sprites as the sole argument.
The authoring sheet, pose sequence and layer masks stay owned by Chat.
"""
import io
import json
import sys
import zipfile
from pathlib import Path

from PIL import Image

OUTPUT = Path(__file__).resolve().parents[1] / "community_chat/roo_avatar/portraits-v1.zip"


def pack(source):
    """Create a reproducible archive of complete poses and cropped overlays."""
    manifest = json.loads((source / "roo-avatar-sprites.v3.json").read_bytes())
    data = {key: manifest[key] for key in ("layers", "headPairs", "ensembles", "furs", "cell")}
    data["idle"] = manifest["animations"]["idle"]
    sheets = {}

    def collect(node):
        if isinstance(node, list):
            for value in node:
                collect(value)
        elif isinstance(node, dict):
            if "file" in node:
                for key in ("file", "mask"):
                    if node.get(key):
                        sheets[node[key]] = (node["cell"]["width"], node["cell"]["height"])
            else:
                for value in node.values():
                    collect(value)

    collect(data)
    with zipfile.ZipFile(OUTPUT, "w") as archive:
        archive.writestr(zipfile.ZipInfo("index.json"), json.dumps(data), compress_type=zipfile.ZIP_DEFLATED)
        for name, (width, height) in sorted(sheets.items()):
            with Image.open(source / name) as image:
                sheet = Image.new("RGBA", (width, height * len(data["idle"])))
                for index, pose in enumerate(data["idle"]):
                    row, column = divmod(pose["frame"], manifest["columns"])
                    x, y = column * width, row * height
                    sheet.paste(image.crop((x, y, x + width, y + height)), (0, index * height))
                result = io.BytesIO()
                sheet.save(result, "WEBP", lossless=True, method=3)
                archive.writestr(zipfile.ZipInfo(name), result.getvalue())


if __name__ == "__main__":
    pack(Path(sys.argv[1]))
