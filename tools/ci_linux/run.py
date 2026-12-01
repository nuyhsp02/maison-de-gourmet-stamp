"""Pinned Linux branch-runtime verification. No production or remote mutations."""
import argparse
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import uuid

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
LOCK = json.loads((HERE / "inputs.lock.json").read_text())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def record(path, value):
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, indent=2)
        file.write("\n")


def now():
    return datetime.now(timezone.utc).isoformat()


def command(args, **kwargs):
    return subprocess.check_output(args, **kwargs).decode().strip()


def download(url, target, expected=None, size=None):
    # curl uses the host's normal trust store; never disable TLS verification.
    subprocess.run(["curl", "--proto", "=https", "--proto-redir", "=https",
                    "--location", "--fail", "--silent", "--show-error",
                    "--connect-timeout", "30", "--max-time", "180",
                    "--output", str(target), url], check=True)
    data = target.read_bytes()
    if expected and digest(data) != expected:
        raise RuntimeError("Public input checksum mismatch: " + target.name)
    if size is not None and len(data) != size:
        raise RuntimeError("Public input size mismatch: " + target.name)
    return data


def deb_data(data):
    """Read the data.tar member of a public Debian ar archive, without installing."""
    if data[:8] != b"!<arch>\n":
        raise ValueError("Not a Debian ar archive")
    offset = 8
    while offset < len(data):
        header = data[offset:offset + 60]
        if header[58:60] != b"`\n":
            raise ValueError("Invalid ar header")
        size = int(header[48:58])
        name = header[:16].decode().strip().rstrip("/")
        offset += 60
        if name.startswith("data.tar"):
            payload = data[offset:offset + size]
            if name.endswith(".zst"):
                payload = subprocess.check_output(["zstd", "--decompress", "--stdout"], input=payload)
            return payload
        offset += size + size % 2
    raise ValueError("Missing data archive")


def prepare(out, ref):
    out.mkdir(parents=True, exist_ok=False)
    context = out / "context"
    context.mkdir()
    (context / "wheels").mkdir()
    commit = command(["git", "rev-parse", ref + "^{commit}"], cwd=REPO)
    tree = command(["git", "rev-parse", commit + "^{tree}"], cwd=REPO)
    for name, expected in LOCK["source_locks"].items():
        data = subprocess.check_output(["git", "show", commit + ":" + name], cwd=REPO)
        if digest(data) != expected:
            raise RuntimeError("Branch dependency scope changed; review its locked runtime: " + name)
    archive = subprocess.check_output(["git", "archive", "--format=tar", commit], cwd=REPO)
    (out / "source.tar").write_bytes(archive)
    record(out / "SOURCE.json", dict(commit=commit, source_tree=tree,
                                    archive_sha256=digest(archive)))
    for name in ("Dockerfile", "inputs.lock.json", "fingerprint.py"):
        shutil.copyfile(HERE / name, context / name)
    (context / "apt-pins.txt").write_text("\n".join(
        name + "=" + version for name, version in LOCK["apt_packages"].items()) + "\n")
    (context / "ubuntu.sources").write_text(
        "Types: deb\nURIs: https://snapshot.ubuntu.com/ubuntu/" + LOCK["ubuntu_snapshot"] +
        "/\nSuites: noble noble-updates noble-security\nComponents: main universe\n"
        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n")
    # Minimal Ubuntu has no HTTPS CA bundle. Bootstrap from the pinned public
    # Ubuntu package; apt still verifies Release signatures with Ubuntu's keyring.
    bootstrap = LOCK["bootstrap_ca"]
    data = download(bootstrap["url"], out / "bootstrap-ca.deb", bootstrap["sha256"])
    with tarfile.open(fileobj=io.BytesIO(deb_data(data))) as package:
        certificates = [member for member in package.getmembers()
                        if member.isfile() and member.name.startswith("./usr/share/ca-certificates/")
                        and member.name.endswith(".crt")]
        if not certificates:
            raise RuntimeError("No public CA certificates in pinned package")
        (context / "bootstrap-ca.pem").write_bytes(b"\n".join(
            package.extractfile(member).read() for member in sorted(certificates, key=lambda m: m.name)))
    sqlite = LOCK["sqlite"]
    source = download(sqlite["source_url"], out / "sqlite-source.tar.gz")
    with tarfile.open(fileobj=io.BytesIO(source)) as package:
        data = package.extractfile("sqlite-autoconf-3510300/sqlite3.c").read()
    if digest(data) != sqlite["sha256"] or hashlib.sha3_256(data).hexdigest() != sqlite["sha3_256"]:
        raise RuntimeError("SQLite public source checksum mismatch")
    (context / "sqlite3.c").write_bytes(data)

    def wheel(item):
        download(item["url"], context / "wheels" / item["file"], item["sha256"], item["size"])
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(wheel, LOCK["wheels"]))
    for mode, names in (("test", LOCK["test_runtime"] + LOCK["test_dependencies"]),
                        ("prod", LOCK["prod_runtime"])):
        entries = [item for item in LOCK["wheels"] if item["name"] in names]
        (context / ("requirements-" + mode + ".txt")).write_text("\n".join(
            item["name"] + "==" + item["version"] + " --hash=sha256:" + item["sha256"]
            for item in entries) + "\n")
    for path in context.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    context.chmod(0o755)
    record(out / "CONTEXT.json", {str(p.relative_to(context)): digest(p.read_bytes())
                                 for p in sorted(context.rglob("*")) if p.is_file()})
    record(out / "PREPARED.json", dict(time_utc=now(), source=commit,
                                      public_inputs_only=True, retries=0))


def check_context(out):
    expected = json.loads((out / "CONTEXT.json").read_text())
    actual = {str(p.relative_to(out / "context")): digest(p.read_bytes())
              for p in (out / "context").rglob("*") if p.is_file()}
    if actual != expected:
        raise RuntimeError("Prepared build inputs changed")
    for name in ("Dockerfile", "inputs.lock.json", "fingerprint.py"):
        if digest((HERE / name).read_bytes()) != expected[name]:
            raise RuntimeError("Recipe changed since prepare: " + name)


def build(out):
    check_context(out)
    builder = "maison-reproduce-" + uuid.uuid4().hex[:12]
    tag = "maison-linux-repro:" + builder.rsplit("-", 1)[1]
    record(out / "BUILD-ATTEMPT.json", dict(attempt=1, time_utc=now(), builder=builder,
                                          tag=tag, no_cache=True, pull=True, retries=0))
    created = False
    code = 1
    cleanup = None
    try:
        with (out / "build.log").open("x") as log:
            subprocess.run(["docker", "buildx", "create", "--name", builder, "--driver",
                            "docker-container", "--driver-opt", "image=" + LOCK["buildkit_image"]],
                           stdout=log, stderr=subprocess.STDOUT, check=True)
            created = True
            result = subprocess.run(["docker", "buildx", "build", "--builder", builder,
                                     "--platform", LOCK["platform"], "--no-cache", "--pull",
                                     "--progress=plain", "--load", "--tag", tag,
                                     "--iidfile", str(out / "image.id"), str(out / "context")],
                                    stdout=log, stderr=subprocess.STDOUT)
            code = result.returncode
    finally:
        if created:
            result = subprocess.run(["docker", "buildx", "rm", builder], capture_output=True)
            cleanup = result.returncode
            (out / "builder-cleanup.log").write_bytes(result.stdout + result.stderr)
        record(out / "BUILD-RESULT.json", dict(exit_code=code, finished_utc=now(),
            builder_cleanup_exit_code=cleanup,
            image_id=(out / "image.id").read_text().strip() if (out / "image.id").exists() else None,
            input_manifest_sha256=digest((out / "CONTEXT.json").read_bytes()),
            runner_sha256=digest(Path(__file__).read_bytes())))
    if code or cleanup:
        raise RuntimeError("Build or temporary-builder cleanup failed; do not retry automatically")


def image(out):
    result = json.loads((out / "BUILD-RESULT.json").read_text())
    identity = (out / "image.id").read_text().strip()
    if result["exit_code"] != 0 or result["builder_cleanup_exit_code"] != 0:
        raise RuntimeError("Build and temporary-builder cleanup must both pass")
    if identity != result["image_id"]:
        raise RuntimeError("Candidate image identity changed")
    return identity


def container(out, name):
    return ["docker", "run", "--rm", "--name", name, "--pull=never", "--platform", LOCK["platform"],
            "--network", "none", "--read-only", "--user", "65534:65534", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--tmpfs", "/tmp:rw,exec,mode=1777,size=768m",
            "--memory", "1024m", "--cpus", "2"]


def verify(out):
    check_context(out)
    name = "maison-fingerprint-" + uuid.uuid4().hex[:12]
    guest = "set -eu; /opt/maison-prod/.venv/bin/python -IB /opt/ci-inputs/fingerprint.py prod; " \
            "/opt/test/.venv/bin/python -IB /opt/ci-inputs/fingerprint.py test"
    with (out / "fingerprint.log").open("x") as log:
        result = subprocess.run(container(out, name) + [image(out), "sh", "-c", guest],
                                stdout=log, stderr=subprocess.STDOUT)
    values = [json.loads(line) for line in (out / "fingerprint.log").read_text().splitlines()
              if line.startswith('{')]
    passed = result.returncode == 0 and {v["mode"] for v in values} == {"test", "prod"} \
        and all(all(v["checks"].values()) for v in values)
    record(out / "FINGERPRINTS.json", dict(passed=passed, results=values,
            exit_code=result.returncode, image_id=image(out)))
    if not passed:
        raise RuntimeError("Runtime fingerprint gate failed; no regression authorized")


GUEST = r'''set -eu
umask 077
mkdir /tmp/source
cd /tmp/source
tar -xf -
git init -q -b isolated-test-fixture
git -c core.autocrlf=false add --force -- .
test "$(git write-tree)" = "$EXPECTED_SOURCE_TREE"
git -c user.name='Isolated test fixture' -c user.email='fixture@users.noreply.github.com' commit -q -m 'Temporary test fixture; source provenance recorded externally'
python -IB /opt/ci-inputs/fingerprint.py test
python -m pip check
python -B tools/check_sqlite_runtime.py --require-fixed
node --version
py=0
python -B -m pytest -q -p no:cacheprovider -ra --tb=short --junitxml=/tmp/results.xml app/tests tests || py=$?
python -B - <<'PY'
from xml.etree import ElementTree as E
from collections import Counter
import json
root=E.parse('/tmp/results.xml')
counts=Counter();load=[]
for t in root.iter('testcase'):
    status=next((s for s in ['failure','error','skipped'] if t.find(s) is not None),'passed')
    counts[status]+=1
    if t.get('name')=='test_400_visitors_30_concurrent':load.append({'status':status,'seconds':t.get('time')})
print('PYTHON_RESULT_JSON '+json.dumps({'counts':dict(counts),'original_load':load,'testcases':sum(counts.values())}))
PY
js=0
node --test app/tests/*.test.cjs >/tmp/javascript.tap || js=$?
cat /tmp/javascript.tap
printf 'SUITE_EXIT_CODES python=%s javascript=%s\n' "$py" "$js"
test "$py" = 0 && test "$js" = 0
'''


def test(out):
    check_context(out)
    fingerprints = json.loads((out / "FINGERPRINTS.json").read_text())
    if not fingerprints["passed"] or fingerprints["image_id"] != image(out):
        raise RuntimeError("Fingerprint verification required")
    source = json.loads((out / "SOURCE.json").read_text())
    if digest((out / "source.tar").read_bytes()) != source["archive_sha256"]:
        raise RuntimeError("Source archive changed")
    record(out / "REGRESSION-ATTEMPT.json", dict(attempt=1, started_utc=now(),
                                              source=source["commit"], timeout_seconds=600, retries=0))
    name = "maison-regression-" + uuid.uuid4().hex[:12]
    args = container(out, name) + ["-i", "-e", "MAISON_HTTP_TESTS=1", "-e", "MAISON_HTTPS_TEST=1", "-e", "PYTHONUTF8=1",
            "-e", "PYTHONIOENCODING=utf-8", "-e", "EXPECTED_SOURCE_TREE=" + source["source_tree"],
            image(out), "sh", "-c", GUEST]
    timed_out = False
    with (out / "source.tar").open("rb") as src, (out / "regression.log").open("x") as log:
        try:
            code = subprocess.run(args, stdin=src, stdout=log, stderr=subprocess.STDOUT, timeout=600).returncode
        except subprocess.TimeoutExpired:
            timed_out, code = True, 124
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
    result = dict(exit_code=code, timed_out=timed_out, finished_utc=now(), source=source["commit"],
                  image_id=image(out))
    for line in (out / "regression.log").read_text().splitlines():
        if line.startswith("PYTHON_RESULT_JSON "):
            result["python"] = json.loads(line.partition(" ")[2])
        if line.startswith("# ") and any(line.startswith("# " + key + " ") for key in
                ("tests", "pass", "fail", "cancelled", "skipped", "todo", "duration_ms")):
            parts = line.split()
            result.setdefault("javascript", {})[parts[1]] = parts[2]
    record(out / "REGRESSION-RESULT.json", result)
    print(json.dumps(result))
    if code:
        raise RuntimeError("Regression failed; original result retained, no retry")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "build", "verify", "test"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ref", default="HEAD", help="Committed branch source; prepare stage only")
    args = parser.parse_args()
    os.umask(0o077)
    out = args.output.resolve()
    if out == REPO or REPO in out.parents:
        parser.error("Keep generated artifacts outside the Git repository")
    if args.stage == "prepare":
        prepare(out, args.ref)
    else:
        {"build": build, "verify": verify, "test": test}[args.stage](out)


if __name__ == "__main__":
    main()
