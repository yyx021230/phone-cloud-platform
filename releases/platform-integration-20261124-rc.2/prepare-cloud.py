"""Stage verified RC.2 cloud images without replacing any running container."""
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import traceback


def error(kind, value, tb):
    msg = str(value)
    safe = msg if re.fullmatch(r"[A-Za-z0-9_:+-]{1,120}", msg) else "unclassified"
    print("rc2_prepare_blocked", kind.__name__, safe, traceback.extract_tb(tb)[-1].lineno, flush=True)


sys.excepthook = error
os.umask(0o077)
STAGE = pathlib.Path(sys.argv[1])
ROOT = pathlib.Path("/opt/phone-cloud-platform")
assert re.fullmatch(r"/opt/phone-cloud-staging/platform-integration-20261124-rc2\.[A-Za-z0-9_]+", str(STAGE))
assert STAGE.is_dir() and not STAGE.is_symlink() and shutil.disk_usage(STAGE).free > 2 * 1024 ** 3
SOURCE = "d1d4ab1f469391bed8232d16ca4757586ff53078"
NAMES = {"main": "phone-cloud-platform", "cps": "phone-cloud-cps-wecom",
         "batch": "phone-cloud-platform-xhs-batch-1"}
OLD = {"main": "sha256:17b5cd27cb37c0ac5d708baa42d78ce8b52554bf440b43db51335ec755a763a6",
       "cps": "sha256:0a4c51d92f51fcae18405d308e5abb983d850d6a791f819ba3774211c8ef815a",
       "batch": "sha256:be21335b016bf17e24cd0e0580f9e536944401c89f64506536d980edd7c75608"}
TARGET = {
    "main": {"public/app.js", "public/cps-wecom-integration-api.md", "public/index.html",
             "public/wecom-admin.js", "public/wecom-automation-ui.js", "server/index.mjs",
             "server/wecom-admin.mjs", "server/wecom-device-bindings.mjs"},
    "cps": {"server/cps-wecom/platform.mjs", "server/cps-wecom/protocol.mjs", "server/cps-wecom/service.mjs"},
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(args, *, env=None, data=None, timeout=40):
    p = subprocess.run(args, cwd=ROOT, env=env, input=data, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError("command_failed:" + args[0] + ":" + args[1] + ":" + str(p.returncode))
    return p.stdout


def inspect(name):
    return json.loads(run(["docker", "inspect", name]))[0]


def image(ref):
    return json.loads(run(["docker", "image", "inspect", ref]))[0]


def newfile(path, data):
    with path.open("xb") as stream:
        stream.write(data)


def save(name, value):
    newfile(STAGE / name, (json.dumps(value, indent=2) + "\n").encode())


raw = (STAGE / "manifest.json").read_bytes()
assert sha(raw) == sys.argv[2], "manifest_hash_changed"
manifest = json.loads(raw)
assert manifest["sourceCommit"] == SOURCE
refs = {row["file"]: row["sha256"] for row in manifest["packages"]}
live = {k: inspect(v) for k, v in NAMES.items()}
assert all(v["Image"] == OLD[k] and v["State"]["Running"] for k, v in live.items()), "image_baseline_changed"
assert not (STAGE / "prepared-launch.json").exists(), "stage_already_prepared"

expr = ("const fs=require('fs'),h=require('crypto');const paths=JSON.parse(process.argv[1]);"
        "for(const p of paths){const x=fs.lstatSync('/app/'+p);if(!x.isFile())process.exit(8);"
        "console.log(JSON.stringify([p,h.createHash('sha256').update(fs.readFileSync('/app/'+p)).digest('hex'),"
        "x.uid,x.gid,x.mode&511]));}")

cover = {}
old_metadata = {}
for k, allowed in TARGET.items():
    rows = {row["target"]: row for row in manifest["files"] if row["component"] == k}
    assert set(rows) == allowed, "unsafe_file_selection"
    got = [json.loads(line) for line in run(
        ["docker", "exec", NAMES[k], "node", "-e", expr, json.dumps(sorted(allowed))]).splitlines()]
    assert {p: digest for p, digest, *_ in got} == {p: r["currentSha256"] for p, r in rows.items()}, "live_file_hash_changed_" + k
    old_metadata[k] = {p: (uid, gid, mode) for p, _, uid, gid, mode in got}
    cover[k] = {p: r["candidateSha256"] for p, r in rows.items()}
    for kind, key in (("candidate", "candidateSha256"), ("rollback", "currentSha256")):
        name = k + "-" + kind + ".tar.gz"
        archive = STAGE / name
        assert sha(archive.read_bytes()) == refs[name], "archive_hash_changed"
        with tarfile.open(archive, "r:gz") as t:
            entries = t.getmembers()
            assert len(entries) == len(allowed) and {item.name for item in entries} == allowed
            for entry in entries:
                assert entry.isfile() and entry.size < 1000000
                data = t.extractfile(entry).read()
                assert sha(data) == rows[entry.name][key]
                out = STAGE / (k + "-" + kind) / entry.name
                out.parent.mkdir(parents=True, exist_ok=True)
                newfile(out, data)
                out.chmod(0o644)

active = ROOT / "ACTIVE_PLATFORM_RELEASE.json"
active_raw = active.read_bytes()
newfile(STAGE / "ACTIVE.before.json", active_raw)
before = {k: {"container": v["Id"], "image": v["Image"], "ref": v["Config"]["Image"],
              "start": v["State"]["StartedAt"]} for k, v in live.items()}

# Regenerate the existing Compose launch with exactly one change: the main
# image. The XHS variables are needed for interpolation only, never logged.
batch = live["batch"]
mount = [m for m in batch["Mounts"] if m["Destination"] == "/run/xhs-batch/config.json"
         and m["Type"] == "bind" and not m["RW"]]
assert len(mount) == 1 and pathlib.Path(mount[0]["Source"]).is_file()
env = dict(os.environ, XHS_BATCH_IMAGE=batch["Image"], XHS_BATCH_CONFIG_PATH=mount[0]["Source"],
           XHS_BATCH_DATABASE_URL=dict(v.split("=", 1) for v in batch["Config"]["Env"])["XHS_BATCH_DATABASE_URL"])
labels = live["main"]["Config"]["Labels"]
assert labels["com.docker.compose.project"] == "phone-cloud-platform"
assert labels["com.docker.compose.project.working_dir"] == str(ROOT)
files = labels["com.docker.compose.project.config_files"].split(",")
assert all(p.startswith(("/opt/phone-cloud-platform/", "/opt/phone-cloud-staging/"))
           and pathlib.Path(p).is_file() for p in files)
compose = ["docker", "compose", "--project-directory", str(ROOT), "-p", "phone-cloud-platform"]
for f in files:
    compose += ["-f", f]
get_config = ["config", "--format", "json"]
before_compose = json.loads(run(compose + get_config, env=env))
main_sc = before_compose["services"]["phone-cloud"]
ie = dict(v.split("=", 1) for v in image(before["main"]["ref"])["Config"]["Env"])
ie.update(main_sc.get("environment", {}))
assert ie == dict(v.split("=", 1) for v in live["main"]["Config"]["Env"]), "compose_live_env_drift"
assert sorted((m["type"], m["source"], m["target"], bool(m.get("read_only"))) for m in main_sc["volumes"]) == sorted(
    (m["Type"], m["Source"], m["Destination"], not m["RW"]) for m in live["main"]["Mounts"]), "compose_live_mount_drift"

tag_suffix = "platform-integration-20261124-rc2-d1d4ab1f-" + STAGE.name.split(".")[-1]
tags = {k: name + ":" + tag_suffix for k, name in
        {"main": "phone-cloud-platform", "cps": "phone-cloud-cps-wecom"}.items()}
new_images = {}
for k in TARGET:
    base = before[k]["ref"]
    assert re.fullmatch(r"[A-Za-z0-9_./:-]+", base) and image(base)["Id"] == OLD[k]
    context = STAGE / (k + "-candidate")
    recipe = ["FROM " + base]
    for path, (uid, gid, mode) in sorted(old_metadata[k].items()):
        recipe.append(f"COPY --chown={uid}:{gid} --chmod={mode:04o} {path} /app/{path}")
    recipe.append('LABEL org.opencontainers.image.revision="' + SOURCE + '"')
    newfile(context / "Dockerfile", ("\n".join(recipe) + "\n").encode())
    assert subprocess.run(["docker", "image", "inspect", tags[k]], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode != 0
    run(["docker", "build", "--pull=false", "--network", "none", "-t", tags[k], str(context)], timeout=110)
    new_images[k] = image(tags[k])["Id"]
    opts = ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--entrypoint", "node", tags[k]]
    lines = run(opts + ["-e", expr, json.dumps(sorted(TARGET[k]))]).splitlines()
    got = {p: (digest, (uid, gid, mode)) for p, digest, uid, gid, mode in map(json.loads, lines)}
    assert got == {p: (s, old_metadata[k][p]) for p, s in cover[k].items()}, "new_image_hash_or_mode"
    for p in sorted(TARGET[k]):
        if p.endswith((".js", ".mjs")):
            run(opts + ["--check", "/app/" + p], timeout=15)
    print("rc2_image_verified", k, new_images[k], flush=True)

save("compose.main.json", {"services": {"phone-cloud": {"image": tags["main"]}}})
compose += ["-f", str(STAGE / "compose.main.json")]
after_compose = json.loads(run(compose + get_config, env=env))
assert after_compose["services"]["phone-cloud"]["image"] == tags["main"]
after_compose["services"]["phone-cloud"]["image"] = main_sc["image"]
assert after_compose == before_compose, "compose_unexpected_change"

cps = live["cps"]
host, conf = cps["HostConfig"], cps["Config"]
assert host["NetworkMode"] == "host" and host["RestartPolicy"] == {"Name": "unless-stopped", "MaximumRetryCount": 0}
assert not cps["Mounts"] and conf["User"] == "node" and not host["Privileged"]
assert all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", v) for v in conf["Env"])
staged = "phone-cloud-cps-wecom-rc2-staged-" + STAGE.name.split(".")[-1]
run(["docker", "create", "--name", staged, "--network", "host", "--restart", "unless-stopped",
     "--user", "node", "--env-file", "/dev/stdin", tags["cps"]], data=("\n".join(conf["Env"]) + "\n").encode())
staged_inspect = inspect(staged)
assert staged_inspect["Image"] == new_images["cps"] and staged_inspect["State"]["Status"] == "created"
assert not staged_inspect["Mounts"]
for key in ("Entrypoint", "Cmd", "WorkingDir", "User", "Healthcheck"):
    assert staged_inspect["Config"].get(key) == conf.get(key), "cps_start_definition_drift"
assert sorted(staged_inspect["Config"]["Env"]) == sorted(conf["Env"]), "cps_environment_drift"


def normalize(x):
    return dict(x, OomKillDisable=bool(x.get("OomKillDisable")))


assert normalize(staged_inspect["HostConfig"]) == normalize(host), "cps_host_config_drift"
save("prepared-launch.json", {"source": SOURCE, "manifestSha256": sha(raw), "activeSha256": sha(active_raw),
                              "before": before, "tags": tags, "newImages": new_images, "mainCompose": compose,
                              "cpsStaged": staged, "cpsStagedId": staged_inspect["Id"], "hashes": cover})
print("rc2_launch_prepared", json.dumps(new_images), flush=True)
