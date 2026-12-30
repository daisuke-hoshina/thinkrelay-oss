"""Compare a ThinkRelay build to a clean source export without importing it."""

import json
from pathlib import Path
import sys
import tomllib

from thinkrelay import installer, release_store as store


def verify(source, wheel, wheel_digest, bundle, bundle_digest):
    """Compare two artifacts with a trusted, independently exported source tree."""
    data = store.read(wheel, private=False)
    release, files = store.unpack(data, wheel_digest)
    archive = store.read(bundle, private=False)
    store.require(store.digest(archive) == bundle_digest, "installer_digest_mismatch")

    info = tomllib.loads(store.read(source / "pyproject.toml", private=False).decode())["project"]
    version = release["version"]
    store.require(info["name"] == "thinkrelay" and info["version"] == version
                  and info["requires-python"] == ">=3.12" and info["dependencies"] == []
                  and info["readme"] in ("README.md", "public/README.md")
                  and info["scripts"] == {"thinkrelay": "thinkrelay.cli:main"},
                  "project_mismatch")
    root = source / "src" / "thinkrelay"
    paths = list(root.iterdir())
    store.require(all(path.suffix == ".py" and path.is_file() and not path.is_symlink()
                      for path in paths), "unexpected_source_entry")
    modules = {name for name in files if name.startswith("thinkrelay/")}
    store.require(modules == {"thinkrelay/" + p.name for p in paths}, "module_set_mismatch")
    for name in modules:
        store.require(files[name] == store.read(source / "src" / name, private=False),
                      "module_content_mismatch")

    # The wheel inspector already checked the allowed headers, entry point and RECORD.
    metadata = files[f"thinkrelay-{version}.dist-info/METADATA"]
    header, _, body = metadata.partition(b"\n\n")
    lines = header.decode().splitlines()
    classifiers = [line.removeprefix("Classifier: ") for line in lines if line.startswith("Classifier: ")]
    store.require(sorted(classifiers) == sorted(info["classifiers"])
                  and "Summary: " + info["description"] in lines
                  and "Description-Content-Type: text/markdown" in lines, "metadata_mismatch")
    license_path = f"thinkrelay-{version}.dist-info/licenses/LICENSE"
    if "Private :: Do Not Upload" in classifiers:
        store.require("b" not in version and license_path not in files and "license" not in info,
                      "metadata_mismatch")
    else:
        store.require(info.get("license") == "Apache-2.0" and info.get("license-files") == ["LICENSE"]
                      and license_path in files
                      and files[license_path] == store.read(source / "LICENSE", private=False),
                      "license_mismatch")
    store.require(body == store.read(source / info["readme"], private=False), "readme_mismatch")

    # Reconstruct with the trusted checker's manager. A different manager needs review.
    for name, contents in installer._sources():
        store.require(contents == files["thinkrelay/" + Path(name).name], "manager_mismatch")
    store.require(archive == installer._archive(embedded=data), "bundle_mismatch")
    return dict(status="matched", release=release, installer_sha256=bundle_digest,
                modules=len(modules), wheel_members=len(files), publication_authorized=False)


def main(argv):
    try:
        if len(argv) != 5:
            raise store.Blocked("expected_source_wheel_sha256_installer_sha256")
        source, wheel, expected, bundle, digest = argv
        result = verify(Path(source), Path(wheel), expected, Path(bundle), digest)
    except store.Blocked as exc:
        result = dict(status="hold", reason=exc.args[0])
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        result = dict(status="hold", reason="unverified_input")
    print(json.dumps(result))
    return 0 if result["status"] == "matched" else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
