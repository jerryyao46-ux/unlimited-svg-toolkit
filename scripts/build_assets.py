"""Generate an original application icon; no network or third-party artwork."""
from pathlib import Path
from PIL import Image, ImageDraw
from importlib import metadata
import shutil


def main():
    root = Path(__file__).resolve().parents[1]
    output = root / "build"
    output.mkdir(exist_ok=True)
    image = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((8, 8, 248, 248), radius=58, fill="#2449D8")
    draw.rounded_rectangle((26, 26, 230, 230), radius=46, fill="#315CEB")
    draw.line([(69, 75), (69, 143)], fill="white", width=18)
    draw.arc((60, 99, 196, 211), 0, 180, fill="white", width=18)
    draw.line([(187, 75), (187, 152)], fill="white", width=18)
    draw.line([(69, 66), (187, 66)], fill="#9BBEFF", width=3)
    for x in (69, 128, 187):
        draw.rounded_rectangle((x-7, 59, x+7, 73), radius=3, fill="white")
    draw.ellipse((117, 173, 139, 195), fill="#7DE3DA")
    image.save(output / "app.ico", sizes=[(16,16), (24,24), (32,32), (48,48), (64,64), (128,128), (256,256)])
    license_dir = output / "third_party_licenses"
    license_dir.mkdir(exist_ok=True)
    for package in ("uv", "Pillow", "PyMuPDF", "numpy"):
        distribution = metadata.distribution(package)
        for entry in distribution.files or ():
            if "license" in entry.name.lower() or "copying" in entry.name.lower():
                source = distribution.locate_file(entry)
                if source.is_file():
                    name = package + "-" + str(entry).replace("/", "_").replace("\\", "_")
                    shutil.copyfile(source, license_dir / name)
    (output / "dependencies.txt").write_text("\n".join(sorted(f"{dist.metadata['Name']}=={dist.version}" for dist in metadata.distributions())), encoding="utf-8")


if __name__ == "__main__":
    main()
