"""Create checked file overlays and rollback archives locally; never contact production."""
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def source(ref, path):
    return git("show", f"{ref}:{path}")


def rebase(current, base, candidate):
    if current == base:
        return candidate
    with tempfile.TemporaryDirectory(prefix="phone-cloud-overlay-") as tmp:
        paths = []
        for name, data in (("production", current), ("base", base), ("candidate", candidate)):
            path = Path(tmp) / name
            path.write_bytes(data)
            paths.append(str(path))
        return subprocess.check_output(["git", "merge-file", "-p", *paths])


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASE = "9a4f8f0adc6657c38191c789134242427dcbcb81"
PROFILE = "releases/xhs-creator-loading-20261123-rc.1/files/小红书数据同步.py"
XHS_ROLLBACK = "releases/xhs-transport-read-20261120-rc.4/files/小红书数据同步.py"
HOT = {
    "scripts/wecom_customer_invitation.py": "windows-agent/scripts/wecom_customer_invitation.py",
    "scripts/wecom-search-stability-20261123-rc1/wecom_remark_preview.py": "windows-agent/scripts/wecom_remark_preview.py",
}


def prepare(ref, previous, output):
    commit = git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    subprocess.run(["git", "diff", "--quiet", BASE, commit, "--",
                    "deploy/mediamtx-pacing", "experiments", "media-egress",
                    "docs/SCREEN_SYNC_FRAME_LOCAL_20261123.md", "screen-client",
                    "public/vendor/screen-control.js", "windows-agent/whip-publisher",
                    ":(glob)windows-agent/src/screen*", ":(glob)server/screen*"],
                   cwd=ROOT, check=True)
    obs = json.loads((HERE / "PRODUCTION_BASELINE.json").read_text())
    if not output.is_dir() or any(output.iterdir()):
        raise ValueError("Provide an empty local staging directory")
    files = []
    blobs = {}

    def add(component, target, current, proposed, expected):
        path = Path(target)
        if path.is_absolute() or ".." in path.parts or digest(current) != expected:
            raise ValueError(f"Unverified production baseline: {component}/{target}")
        if proposed == current:
            raise ValueError(f"Unexpected no-op: {component}/{target}")
        blobs.setdefault(component, {})[target] = (current, proposed)
        files.append({"component": component, "target": target, "currentSha256": expected,
                      "candidateSha256": digest(proposed)})

    for component in ("main", "cps"):
        for target, expected in obs[component].items():
            prior = previous / "candidate" / component / target
            base = source(BASE, target)
            current = prior.read_bytes() if prior.is_file() else base
            proposed = rebase(current, base, source(commit, target))
            add(component, target, current, proposed, expected)

    for target, expected in obs["agent"].items():
        if target in HOT:
            path = HOT[target]
            add("windows-leaves", target, source(BASE, path), source(commit, path), expected)
        else:
            # These four verified, unapplied rc.3 overlays preserve the exact
            # production loader, unrelated Agent behavior and target ACLs.
            path = "windows-agent/" + target
            if source(commit, path) != source(BASE, path):
                raise ValueError(f"Unexpected new Agent core delta: {target}")
            add("windows-agent", target, (previous / "rollback" / "agent" / target).read_bytes(),
                (previous / "candidate" / "agent" / target).read_bytes(), expected)
    x = obs["xhs"]
    if x["path"] != "D:\\PhoneCloud\\agent\\scripts\\小红书数据同步.py":
        raise ValueError("Unexpected collector target")
    add("xhs-collector", "scripts/小红书数据同步.py", source(commit, XHS_ROLLBACK),
        source(commit, PROFILE), x["sha"])

    packages = []
    for component, group in sorted(blobs.items()):
        for index, variant in enumerate(("rollback", "candidate")):
            name = component + "-" + variant + ".tar.gz"
            with tarfile.open(output / name, "x:gz") as pack:
                for target, pair in sorted(group.items()):
                    from io import BytesIO
                    item = tarfile.TarInfo(target)
                    item.size = len(pair[index])
                    item.mode = 0o644
                    pack.addfile(item, BytesIO(pair[index]))
            with tarfile.open(output / name, "r:gz") as check:
                if set(check.getnames()) != set(group):
                    raise ValueError("Archive member mismatch")
                for target, pair in group.items():
                    if check.extractfile(target).read() != pair[index]:
                        raise ValueError("Archive file mismatch")
            packages.append({"file": name, "sha256": digest((output / name).read_bytes()), "files": len(group)})
    manifest = {"sourceCommit": commit, "baseCommit": BASE, "scope": "local-only",
                "files": files, "packages": packages, "deployed": False}
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(f"{commit}: {len(files)} paths, {len(packages)} archives, not deployed")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("Usage: prepare-local.py <committed candidate> <verified rc.3 stage> <empty output>")
    prepare(sys.argv[1], Path(sys.argv[2]).resolve(strict=True), Path(sys.argv[3]).resolve(strict=True))
