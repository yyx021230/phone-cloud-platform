"""Activate one prepared component; stop on any drift and never replay tasks."""
import fcntl
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import traceback


STAGE = pathlib.Path(sys.argv[1])
PHASE = sys.argv[2]
ROOT = pathlib.Path("/opt/phone-cloud-platform")
NAMES = {"main": "phone-cloud-platform", "cps": "phone-cloud-cps-wecom",
         "batch": "phone-cloud-platform-xhs-batch-1",
         "db": "phone-cloud-postgres", "redis": "phone-cloud-redis"}


def error(kind, exc, tb):
    msg = str(exc)
    safe = msg if re.fullmatch(r"[A-Za-z0-9_.:+-]{1,120}", msg) else "unclassified"
    print("rc2_cutover_failed", PHASE, kind.__name__, safe, traceback.extract_tb(tb)[-1].lineno, flush=True)


sys.excepthook = error
os.umask(0o077)
assert PHASE in {"main", "cps"}
assert re.fullmatch(r"/opt/phone-cloud-staging/platform-integration-20261124-rc2\.[A-Za-z0-9_]+", str(STAGE))
assert STAGE.is_dir() and not STAGE.is_symlink()


def sha(x):
    return hashlib.sha256(x).hexdigest()


def run(a, *, env=None, timeout=45):
    p = subprocess.run(a, cwd=ROOT, env=env, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError("command_failed:" + a[0] + ":" + a[1] + ":" + str(p.returncode))
    return p.stdout


def inspect(name):
    return json.loads(run(["docker", "inspect", name]))[0]


lock = (ROOT / ".rc2-cloud-cutover.lock").open("a")
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
plan = json.loads((STAGE / "prepared-launch.json").read_bytes())
manifest_raw = (STAGE / "manifest.json").read_bytes()
assert plan["source"] == "d1d4ab1f469391bed8232d16ca4757586ff53078"
assert sha(manifest_raw) == plan["manifestSha256"] == sys.argv[3], "manifest_drift"
assert sha((ROOT / "ACTIVE_PLATFORM_RELEASE.json").read_bytes()) == plan["activeSha256"], "active_release_drift"
assert not (STAGE / (PHASE + "-applied.json")).exists(), "phase_already_applied"


def assert_old(k):
    now, typed = inspect(NAMES[k]), plan["before"][k]
    assert (now["Id"], now["Image"], now["State"]["StartedAt"]) == (
        typed["container"], typed["image"], typed["start"]), "running_identity_drift_" + k
    assert now["State"]["Running"], "old_component_not_running_" + k
    return now


def hashcheck(k, expected):
    expr = ("const f=require('fs'),c=require('crypto');for(const [p,s] of Object.entries(JSON.parse(process.argv[1]))){"
            "const a='/app/'+p;if(!f.lstatSync(a).isFile()||c.createHash('sha256').update(f.readFileSync(a)).digest('hex')!==s)"
            "process.exit(3);} console.log('verified');")
    assert run(["docker", "exec", NAMES[k], "node", "-e", expr, json.dumps(expected)], timeout=12).strip() == b"verified"


def active_info(k):
    p = inspect(NAMES[k])
    assert p["State"]["Running"] and p["Image"] == plan["newImages"][k]
    hashcheck(k, plan["hashes"][k])
    return {"id": p["Id"], "image": p["Image"], "pid": p["State"]["Pid"],
            "startedAt": p["State"]["StartedAt"], "restarts": p["RestartCount"]}


def ready(k, seconds):
    deadline = time.monotonic() + seconds
    code = ("const http=require('http');"
            "const [field,fallback,path]=process.argv.slice(1);"
            "const q=http.get({host:'127.0.0.1',port:process.env[field]||fallback,path,timeout:2300},"
            "r=>{r.resume();process.exit(r.statusCode===200?0:3)});"
            "q.on('error',()=>process.exit(3));q.on('timeout',()=>q.destroy());")
    args = ["PORT", "8787", "/readyz"] if k == "main" else ["CPS_PORT", "8797", "/healthz"]
    while time.monotonic() < deadline:
        try:
            run(["docker", "exec", NAMES[k], "node", "-e", code, *args], timeout=5)
            return
        except (RuntimeError, subprocess.TimeoutExpired):
            time.sleep(1.5)
    raise RuntimeError("ready_deadline_" + k)


def running_resources():
    names = {k: inspect(NAMES[k]) for k in ("db", "redis", "batch")}
    assert all(t["State"]["Running"] for t in names.values())
    return {k: (v["Id"], v["State"]["StartedAt"]) for k, v in names.items()}


batch, old_cps = assert_old("batch"), assert_old("cps")
stable_resources = running_resources()
marker = json.loads(run(["docker", "image", "inspect", plan["tags"][PHASE]]))[0]
assert marker["Id"] == plan["newImages"][PHASE], "candidate_image_tag_drift"
current = [x for x in json.loads(manifest_raw)["files"] if x["component"] == PHASE]
hashcheck(PHASE, {x["target"]: x["currentSha256"] for x in current})
staged = inspect(plan["cpsStaged"])
assert staged["Id"] == plan["cpsStagedId"] and staged["Image"] == plan["newImages"]["cps"]
assert staged["State"]["Status"] == "created"
assert sorted(staged["Config"]["Env"]) == sorted(old_cps["Config"]["Env"])
if PHASE == "main":
    assert_old("main")
    mounts = [m for m in batch["Mounts"] if m["Destination"] == "/run/xhs-batch/config.json" and not m["RW"]]
    assert len(mounts) == 1 and pathlib.Path(mounts[0]["Source"]).is_file()
    env = dict(os.environ, XHS_BATCH_IMAGE=batch["Image"], XHS_BATCH_CONFIG_PATH=mounts[0]["Source"],
               XHS_BATCH_DATABASE_URL=dict(x.split("=", 1) for x in batch["Config"]["Env"])["XHS_BATCH_DATABASE_URL"])
    cmd = plan["mainCompose"]
    assert cmd[:6] == ["docker", "compose", "--project-directory", str(ROOT), "-p", "phone-cloud-platform"]
    assert cmd[-2:] == ["-f", str(STAGE / "compose.main.json")]
    old_config = json.loads(run(cmd[:-2] + ["config", "--format", "json"], env=env))
    new_config = json.loads(run(cmd + ["config", "--format", "json"], env=env))
    assert new_config["services"]["phone-cloud"]["image"] == plan["tags"]["main"]
    new_config["services"]["phone-cloud"]["image"] = old_config["services"]["phone-cloud"]["image"]
    assert new_config == old_config, "compose_scope_drift"
    print("rc2_cutover_start main", flush=True)
    run(cmd + ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "phone-cloud"], env=env, timeout=70)
    ready("main", 135)
    result = active_info("main")
    assert_old("cps")
else:
    assert (STAGE / "main-applied.json").is_file()
    active_info("main")
    ready("main", 8)
    probe = ("const {Pool}=require('pg');const p=new Pool({connectionString:process.env.CPS_DATABASE_URL,"
             "connectionTimeoutMillis:2000,statement_timeout:2500,max:1});"
             "(async()=>{let c;try{c=await p.connect();await c.query('BEGIN READ ONLY');"
             "const r=await c.query(\"select count(*)::int n from phone_cloud_cps_wecom a cross join lateral "
             "jsonb_array_elements(a.data->'leads') t where t->>'stage' in "
             "('dispatching','submitted','reconcile','callback_inflight')\");"
             "await c.query('ROLLBACK');console.log(r.rows[0].n)}catch{process.exitCode=3}finally{c?.release();"
             "await p.end()}})();")
    assert run(["docker", "exec", NAMES["cps"], "node", "-e", probe], timeout=7).strip() == b"0", "cps_in_flight"
    previous = "phone-cloud-cps-wecom-before-rc2-" + STAGE.name.split(".")[-1]
    assert subprocess.run(["docker", "inspect", previous], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0
    print("rc2_cutover_start cps", flush=True)
    run(["docker", "stop", "-t", "20", NAMES["cps"]], timeout=35)
    assert not inspect(NAMES["cps"])["State"]["Running"], "cps_stop_unconfirmed"
    run(["docker", "rename", NAMES["cps"], previous])
    run(["docker", "rename", plan["cpsStaged"], NAMES["cps"]])
    run(["docker", "start", NAMES["cps"]])
    ready("cps", 35)
    result = dict(active_info("cps"), rollbackContainer=previous)
assert running_resources() == stable_resources, "unexpected_database_batch_or_redis_change"
with (STAGE / (PHASE + "-applied.json")).open("x") as f:
    json.dump(result, f, indent=2)
print("rc2_cutover_healthy", PHASE, json.dumps(result), flush=True)
