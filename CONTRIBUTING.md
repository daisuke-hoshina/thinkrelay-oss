# Contributing to ThinkRelay

Use synthetic examples. Keep real project configuration, local sessions, application logs and credentials out of patches. Describe the expected behavior, failure case, tests run and limitations. Check [SECURITY.md](SECURITY.md) before reporting security issues.

Unless explicitly stated otherwise, contributions intentionally submitted for inclusion are under the [Apache License 2.0](LICENSE). Only submit material you have the right to contribute. Preserve relevant notices and mark modified files when redistributing.

## Offline tests

Use a disposable checkout on Linux with Python 3.12+ and Git. Run the following from the source root. The default suite uses temporary projects and synthetic clients. Host isolation and native client probes are opt-in. Some restricted environments skip local socket tests.

```sh
PYTHONPATH="$PWD/src:$PWD/tests" python3 -BPS -m unittest discover -s tests
```

## Local release build

Start from a **clean** source export with the build tools already installed. The beta build was tested with Python 3.14.11, setuptools 84.2.1 and wheel 0.46.3. Use the same environment, timestamp and file modes for byte comparisons. Do not mix files from another release.

```sh
umask 077
export SOURCE_DATE_EPOCH=1798592400
mkdir dist
python3 -IB -m pip wheel --no-index --no-cache-dir --no-deps --no-build-isolation --wheel-dir dist .
wheel=dist/thinkrelay-1.0.0b7-py3-none-any.whl
hash=$(sha256sum "$wheel" | cut -d' ' -f1)
python3 -IBS install.py --wheel "$wheel" --sha256 "$hash" --bundle dist/thinkrelay-install.pyz
```

To check the package, use the verification script and Python modules from an independently trusted copy. Pass the clean export root, wheel, expected wheel digest, installer and expected installer digest in that order. Use independently obtained expected values when verifying downloads. A local build does not publish anything.

```sh
PYTHONPATH="$PWD/src" python3 -BPS examples/verify_distribution.py "$PWD" "$wheel" "$hash" \
  dist/thinkrelay-install.pyz "$(sha256sum dist/thinkrelay-install.pyz | cut -d' ' -f1)"
```

## Dependencies and notices

The Python package declares no third-party runtime dependencies. Python, Git, the build tools, Bubblewrap and vendor applications are external prerequisites for their respective workflows. This distribution does not bundle vendor binaries, models or accounts. External services have their own terms.
