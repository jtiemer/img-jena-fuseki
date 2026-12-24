"""Compile src/shiro-auth and execute focused Java unit tests against Fuseki's bundled JAR (#184)."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
SHIRO_SRC_DIR = ROOT_DIR / "src" / "shiro-auth" / "src"
SHIRO_TEST_DIR = ROOT_DIR / "tests" / "shiro_auth"
FUSEKI_VERSIONS_ENV = ROOT_DIR / "fuseki-versions.env"
TEST_MAIN_CLASS = "io.github.jtiemer.pgfuseki.shiro.ShiroAuthUnitTest"


def _read_fuseki_pin() -> tuple[str, str]:
    text = FUSEKI_VERSIONS_ENV.read_text(encoding="utf-8")
    ver_m = re.search(r"^FUSEKI_VERSION=(.+)$", text, flags=re.MULTILINE)
    sha_m = re.search(r"^FUSEKI_SHA512=(.+)$", text, flags=re.MULTILINE)
    if not ver_m or not sha_m:
        raise RuntimeError(f"FUSEKI_VERSION or FUSEKI_SHA512 missing from {FUSEKI_VERSIONS_ENV}")
    return ver_m.group(1).strip(), sha_m.group(1).strip().lower()


def _javac_major_version(javac_bin: Path) -> int | None:
    res = subprocess.run([str(javac_bin), "-version"], capture_output=True, text=True, check=False)
    out = (res.stdout + " " + res.stderr).strip()
    match = re.search(r"javac\s+(\d+)", out)
    return int(match.group(1)) if match else None


def _resolve_jdk_bins() -> tuple[Path, Path]:
    candidates: list[Path] = []
    env_home = os.environ.get("JAVA_HOME")
    if env_home:
        candidates.append(Path(env_home) / "bin")
    which_javac = shutil.which("javac")
    if which_javac:
        candidates.append(Path(which_javac).resolve().parent)
    jvm_dir = Path("/usr/lib/jvm")
    if jvm_dir.is_dir():
        for entry in sorted(jvm_dir.iterdir(), reverse=True):
            if entry.is_dir() and (entry / "bin" / "javac").is_file():
                candidates.append(entry / "bin")

    seen: set[Path] = set()
    for bin_dir in candidates:
        resolved = bin_dir.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        javac_bin = resolved / "javac"
        java_bin = resolved / "java"
        if not (javac_bin.is_file() and java_bin.is_file()):
            continue
        major = _javac_major_version(javac_bin)
        if major is not None and major >= 17:
            return javac_bin, java_bin

    raise RuntimeError("JDK >= 17 (javac + java) is required to compile and test src/shiro-auth")


def _sha512_file(path: Path) -> str:
    h = hashlib.sha512()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest().lower()


def _download_fuseki_jar(cache_dir: Path) -> Path:
    version, expected_sha = _read_fuseki_pin()
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_jar = cache_dir / f"fuseki-server-{version}.jar"
    if cached_jar.is_file() and cached_jar.stat().st_size > 0:
        return cached_jar

    tarball = f"apache-jena-fuseki-{version}.tar.gz"
    urls = (
        f"https://downloads.apache.org/jena/binaries/{tarball}",
        f"https://archive.apache.org/dist/jena/binaries/{tarball}",
    )
    with tempfile.TemporaryDirectory(prefix="pgfuseki-fuseki-dl-") as tmp:
        dl_path = Path(tmp) / tarball
        last_exc: Exception | None = None
        for url in urls:
            try:
                urllib.request.urlretrieve(url, dl_path)  # noqa: S310 - pinned official Apache HTTPS URLs
                last_exc = None
                break
            except (urllib.error.URLError, OSError) as exc:
                last_exc = exc
        if last_exc is not None:
            raise RuntimeError(f"failed to download {tarball} from Apache mirrors: {last_exc}") from last_exc

        got_sha = _sha512_file(dl_path)
        if got_sha != expected_sha:
            raise RuntimeError(f"SHA-512 mismatch for {tarball}: expected {expected_sha}, got {got_sha}")

        target_member = f"apache-jena-fuseki-{version}/fuseki-server.jar"
        with tarfile.open(dl_path, "r:gz") as tf:
            member = tf.getmember(target_member)
            extracted = tf.extractfile(member)
            if extracted is None:
                raise RuntimeError(f"{target_member} not found in {tarball}")
            tmp_jar = cache_dir / f".fuseki-server-{version}.jar.part"
            with tmp_jar.open("wb") as out:
                shutil.copyfileobj(extracted, out)
            tmp_jar.replace(cached_jar)
    return cached_jar


def _extract_jar_from_image(image_ref: str, dest_dir: Path) -> Path:
    runtime = os.environ.get("ENGINE") or ("podman" if shutil.which("podman") else "docker")
    dest_dir.mkdir(parents=True, exist_ok=True)
    jar_path = dest_dir / "fuseki-server.jar"
    res = subprocess.run(
        [runtime, "run", "--rm", "--entrypoint", "cat", image_ref, "/fuseki/app/fuseki-server.jar"],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"failed to extract fuseki-server.jar from {image_ref}: {err}")
    jar_path.write_bytes(res.stdout)
    return jar_path


def run_tests(*, fuseki_jar: Path | None, from_image: str | None, cache_dir: Path) -> int:
    javac_bin, java_bin = _resolve_jdk_bins()
    main_sources = sorted(str(p) for p in SHIRO_SRC_DIR.rglob("*.java"))
    test_sources = sorted(str(p) for p in SHIRO_TEST_DIR.rglob("*.java"))
    if not main_sources:
        raise RuntimeError(f"no Java sources found under {SHIRO_SRC_DIR}")
    if not test_sources:
        raise RuntimeError(f"no Java tests found under {SHIRO_TEST_DIR}")

    with tempfile.TemporaryDirectory(prefix="pgfuseki-shiro-test-") as tmp:
        tmp_path = Path(tmp)
        if fuseki_jar is not None:
            jar_path = fuseki_jar.resolve()
            if not jar_path.is_file():
                raise RuntimeError(f"fuseki-server.jar not found: {jar_path}")
        elif from_image is not None:
            jar_path = _extract_jar_from_image(from_image, tmp_path)
        else:
            jar_path = _download_fuseki_jar(cache_dir)

        main_classes = tmp_path / "main-classes"
        test_classes = tmp_path / "test-classes"
        main_classes.mkdir()
        test_classes.mkdir()

        # 1. Compile production sources in isolation so they never depend on test classes.
        subprocess.run(
            [str(javac_bin), "-Xlint:all", "-cp", str(jar_path), "-d", str(main_classes), *main_sources],
            check=True,
        )

        # 2. Compile Java unit tests against production classes + fuseki-server.jar.
        test_cp = os.pathsep.join([str(main_classes), str(jar_path)])
        subprocess.run(
            [str(javac_bin), "-cp", test_cp, "-d", str(test_classes), *test_sources],
            check=True,
        )

        # 3. Execute Java unit test suite with assertions enabled.
        run_cp = os.pathsep.join([str(test_classes), str(main_classes), str(jar_path)])
        subprocess.run([str(java_bin), "-ea", "-cp", run_cp, TEST_MAIN_CLASS], check=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile and unit-test src/shiro-auth against fuseki-server.jar.")
    parser.add_argument("--fuseki-jar", type=Path, default=None, help="Path to an existing fuseki-server.jar.")
    parser.add_argument(
        "--from-image",
        default=None,
        help="Extract /fuseki/app/fuseki-server.jar offline from a local pgfuseki container image.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path.home() / ".cache" / "pgfuseki-fuseki-jar",
        help="Cache directory for SHA-512 verified fuseki-server.jar downloads.",
    )
    args = parser.parse_args(argv)
    return run_tests(fuseki_jar=args.fuseki_jar, from_image=args.from_image, cache_dir=args.cache_dir)


if __name__ == "__main__":
    sys.exit(main())
