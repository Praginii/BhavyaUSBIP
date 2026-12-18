"""Install pinned Android cloudflared packages for Gradle. Run before flutter build apk."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tarfile import open as tar_open
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {
    "aarch64": ("arm64-v8a", "80698b072b98ca2ac1d1ea32afea60274466df8f8e588ea428fe176d531849e1"),
    "arm": ("armeabi-v7a", "59fdf70be942bcefa397f98c48259d7c4c3422392a82b39c23352160e96aca8e"),
    "x86_64": ("x86_64", "89aa338735022fd3154ae0b423898dd3ad30aa008bb980fe0cab2db990eeae85"),
}


def extract(blob):
    if not blob.startswith(b"!<arch>\n"):
        raise ValueError("Not a Debian archive")
    offset = 8
    while offset < len(blob):
        header = blob[offset:offset + 60]
        size = int(header[48:58])
        offset += 60
        if header.startswith(b"data.tar.xz"):
            with tar_open(fileobj=BytesIO(blob[offset:offset + size]), mode="r:xz") as files:
                for entry in files:
                    if entry.isfile() and entry.name.endswith("/usr/bin/cloudflared"):
                        return files.extractfile(entry).read()
        offset += size + size % 2
    raise ValueError("Missing cloudflared")


if __name__ == "__main__":
    for arch, (abi, digest) in PACKAGES.items():
        cache = ROOT / "build" / f"{arch}.deb"
        if not cache.exists():
            cache.parent.mkdir(exist_ok=True)
            url = "https://packages.termux.dev/apt/termux-main/pool/main/c/cloudflared/"
            with urlopen(url + f"cloudflared_2026.12.2_{arch}.deb", timeout=90) as response:
                data = response.read()
        else:
            data = cache.read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected cloudflared checksum for {abi}")
        binary = extract(data)
        path = ROOT / "android/app/src/main/jniLibs" / abi / "libcloudflared.so"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(binary)
        print(abi, sha256(binary).hexdigest())
