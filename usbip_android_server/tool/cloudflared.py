"""Install pinned Android cloudflared packages for Gradle. Run before flutter build apk."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tarfile import open as tar_open
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {
    "aarch64": ("arm64-v8a", "6b234ee89fd0ebbe96f96db5b773ba5ffb0442d02f04341d66af2bf545e616bf"),
    "arm": ("armeabi-v7a", "3cfd2eb8f5c96a1c65e690039f3a5c7165a399aa1d23c8570f082c61a652c728"),
    "x86_64": ("x86_64", "7d1604f829a6a389dc0018b4b4bbaadf37d711b649a7ff4b014feabc638f28e5"),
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
            with urlopen(url + f"cloudflared_2026.12.0_{arch}.deb", timeout=90) as response:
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
