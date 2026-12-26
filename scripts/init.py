#!/usr/bin/env python3
"""efmesh-stack init: local test CA + certs, fresh random logins, rendered broker config, Sonoran env.

Everything secret goes to .run/ (gitignored, 0700/0600). Nothing secret is printed or put in argv:
passwords are made here with `secrets`, hashed here (mosquitto $7$ PBKDF2-SHA512), and written to files.
Idempotent: existing secrets/certs are kept; rendered files are rewritten.

    python3 scripts/init.py [--mode local|prod]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
RUN = STACK / ".run"
BROKER_DIR = Path(os.environ.get("EFMESH_BROKER_DIR", STACK.parent / "efmesh-broker")).resolve()
INGEST_DIR = Path(os.environ.get("EFMESH_INGEST_DIR", STACK.parent / "efmesh-ingest")).resolve()
PAGES_DIR = Path(os.environ.get("EFMESH_PAGES_DIR", STACK.parent / "efmesh-pages")).resolve()
OPENSSL = shutil.which("openssl", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin") or "openssl"

LOCAL_NAMES = ["mqtt.efmesh.local", "camp-mqtt.efmesh.local", "localhost", "broker"]
LOCAL_IPS = ["127.0.0.1"]
SITE_NAMES = ["efmesh.local", "www.efmesh.local", "localhost"]

# 8883 logins (config/passwd) and camp logins (config/passwd-camp). observer/rogue are local tests only.
LOGINS_8883 = ["efgw", "ingest", "sonoran"]
LOGINS_8883_TEST = ["observer", "rogue"]
LOGINS_CAMP = ["camp-sherwood"]
DB_SECRETS = ["POSTGRES_PASSWORD", "AZMSH_INGEST_PASSWORD", "AZMSH_API_PASSWORD", "AZMSH_JOBS_PASSWORD"]

# Published channel PSKs, as efmesh-ingest has them (config.DEFAULT_CHANNELS).
sys.path.insert(0, str(INGEST_DIR))
from efmesh_ingest import crypto  # noqa: E402
from efmesh_ingest.config import DEFAULT_CHANNELS  # noqa: E402


def secret_file(name: str, nbytes: int = 24) -> Path:
    p = RUN / "secrets" / name
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(p.parent, 0o700)
        # url-safe, no '@', ':' or '/', so it can sit inside a DSN unescaped
        p.write_text(secrets.token_urlsafe(nbytes))
        os.chmod(p, 0o600)
    return p


def read(name: str) -> str:
    return secret_file(name).read_text().strip()


def mosq_hash(pw: str) -> str:
    """mosquitto 2 password-file hash: $7$<iter>$<b64 salt>$<b64 pbkdf2-sha512>."""
    salt = secrets.token_bytes(64)
    it = 20000
    dk = hashlib.pbkdf2_hmac("sha512", pw.encode(), salt, it, 64)
    return f"$7${it}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    tmp.replace(path)


def ossl(*args: str) -> None:
    subprocess.run([OPENSSL, *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_certs(mode: str) -> None:
    """Local test CA + server/site certs, only if absent. In prod these are placeholders until the ACME
    certificate is installed (efmesh-deploy efmesh-cert); keys there are 0600."""
    d = RUN / "certs"
    d.mkdir(parents=True, exist_ok=True)
    if (d / "server.crt").exists() and (d / "site.crt").exists():
        return
    cakey = RUN / "secrets" / "ca.key"   # the CA key never sits in the mounted certs dir
    ossl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "60",
         "-subj", "/CN=efmesh-stack local test CA", "-keyout", str(cakey), "-out", str(d / "ca.crt"),
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
         "-addext", "subjectKeyIdentifier=hash")
    for name, dns in (("server", LOCAL_NAMES), ("site", SITE_NAMES)):
        san = ",".join([f"DNS:{n}" for n in dns] + [f"IP:{i}" for i in LOCAL_IPS])
        ext = d / f"{name}.ext"
        # Python >= 3.13 verifies with VERIFY_X509_STRICT: the leaf needs AKI/SKI and key usage.
        ext.write_text(f"subjectAltName={san}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n"
                       "keyUsage=critical,digitalSignature\nsubjectKeyIdentifier=hash\n"
                       "authorityKeyIdentifier=keyid,issuer\n")
        ossl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-subj", f"/CN={dns[0]}",
             "-keyout", str(d / f"{name}.key"), "-out", str(d / f"{name}.csr"))
        ossl("x509", "-req", "-in", str(d / f"{name}.csr"), "-CA", str(d / "ca.crt"), "-CAkey", str(cakey),
             "-set_serial", str(secrets.randbits(63)), "-days", "60", "-extfile", str(ext), "-out", str(d / f"{name}.crt"))
        (d / f"{name}.csr").unlink()
        ext.unlink()
    for f in d.iterdir():
        # Local: containers run as other uids (mosquitto, nginx) and read through a Colima bind mount, so
        # 0644. Prod: keys 0600 (efmesh-deploy sets owners).
        os.chmod(f, 0o600 if (mode == "prod" and f.suffix == ".key") else 0o644)
    os.chmod(cakey, 0o600)


MOSQUITTO_UID = 1883   # eclipse-mosquitto image


def split_camp_blocks(acl: str) -> tuple[str, list[str]]:
    """Split an ACL into (everything except `user camp-*` blocks, [camp blocks]). A block runs from its
    `user` line to the next `user` line or blank line. Camp logins are per-deployment data, never template."""
    keep, camps, cur = [], [], None
    for line in acl.splitlines():
        if line.startswith("user "):
            if cur is not None:
                camps.append("\n".join(cur))
            cur = [line] if line.split()[1].startswith("camp-") else None
            if cur is None:
                keep.append(line)
        elif cur is not None and line.strip() and not line.startswith("#"):
            cur.append(line)
        else:
            if cur is not None:
                camps.append("\n".join(cur))
                cur = None
            keep.append(line)
    if cur is not None:
        camps.append("\n".join(cur))
    return "\n".join(keep) + "\n", camps


def merge_passwd(path: Path, users: list[str], mode: int) -> None:
    """Add a line for each missing user; keep every existing line (and its hash) untouched."""
    have = path.read_text() if path.exists() else ""
    names = {l.split(":", 1)[0] for l in have.splitlines() if ":" in l}
    add = "".join(f"{u}:{mosq_hash(read(u + '.pw'))}\n" for u in users if u not in names)
    if add or not path.exists():
        write(path, have + add, mode)


def render_broker(mode: str) -> None:
    """Idempotent. Re-running never removes or rehashes an existing login and never drops a camp:
    - passwd (8883): missing stack logins are added, existing lines kept;
    - passwd-camp: prod creates it EMPTY once and never touches it again (camps are added by the operator /
      efmesh-deploy); local adds the test login camp-sherwood if missing;
    - acl = efmesh-broker/config/acl (the single source of every non-test rule, ingest's msh/EFS write and
      the read-only sonoran login included) WITHOUT any camp block + acl.camps
      (+ acl.test locally). acl.camps holds the real camp blocks: created empty once, never rewritten. Camp
      blocks found in an existing `acl` but missing from acl.camps are moved there first, so nothing is lost.
    - prod: files 0600 owned by the mosquitto uid (when run as root); local: 0644 (Colima bind mounts)."""
    out = RUN / "broker"
    out.mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o755 if mode == "local" else 0o750)
    fmode = 0o644 if mode == "local" else 0o600
    shutil.copyfile(BROKER_DIR / "config" / "mosquitto.conf", out / "mosquitto.conf")
    base, _example = split_camp_blocks((BROKER_DIR / "config" / "acl").read_text())
    # ... and its comment line naming the example camp, so nothing of the example reaches a server.
    base = "".join(l for l in base.splitlines(keepends=True) if "camp-sherwood" not in l)
    camps_file = out / "acl.camps"
    camps = camps_file.read_text() if camps_file.exists() else ""
    if (out / "acl").exists():
        _, existing = split_camp_blocks((out / "acl").read_text())
        test_users = {b.splitlines()[0] for b in split_camp_blocks(
            (STACK / "config/broker/acl.test").read_text())[1]} if mode == "local" else set()
        for b in existing:
            if b.splitlines()[0] not in test_users and b not in camps:
                camps += ("\n" if camps else "") + b + "\n"
    if not camps_file.exists() or camps != camps_file.read_text():
        write(camps_file, camps or "# Camp logins (user camp-<name> + 3 topic lines per gateway id). Never rewritten.\n",
              fmode)
    acl = base + "\n" + camps_file.read_text()
    if mode == "local":
        acl += (STACK / "config/broker/acl.test").read_text()
    write(out / "acl", acl, fmode)
    merge_passwd(out / "passwd", LOGINS_8883 + (LOGINS_8883_TEST if mode == "local" else []), fmode)
    merge_passwd(out / "passwd-camp", LOGINS_CAMP if mode == "local" else [], fmode)
    if mode == "prod":
        if os.geteuid() == 0:
            for f in out.iterdir():
                os.chown(f, MOSQUITTO_UID, MOSQUITTO_UID)
            os.chown(out, MOSQUITTO_UID, MOSQUITTO_UID)
        else:
            print(f"note: not root, so {out} is not chowned to uid {MOSQUITTO_UID} (do it before starting the broker)")


def null_key() -> str:
    """Sonoran's CHANNEL_KEYS: one random 256-bit key per install that no mesh channel uses (P6 option c:
    Sonoran reads only the decoded msh/EFS feed and holds none of the published channel keys)."""
    p = RUN / "secrets" / "sonoran_null.key"
    if not p.exists():
        p.write_text(base64.b64encode(secrets.token_bytes(32)).decode())
        os.chmod(p, 0o600)
    k = p.read_text().strip()
    published = {base64.b64encode(crypto.expand_psk(v)).decode() for v in DEFAULT_CHANNELS.values()}
    if k in published:
        raise SystemExit("sonoran_null.key equals a published channel key; delete it and re-run")
    return k


def render_sonoran(mode: str) -> None:
    tpl = (STACK / "config/sonoran/sonoran.env.in").read_text()
    common = {
        "SONORAN_MQTT_PASSWORD": read("sonoran.pw"),
        "SONORAN_NULL_KEY": null_key(),
        **{k: read(k.lower() + ".pw") for k in DB_SECRETS},
    }
    # Compose (containers on the sonoran-internal network) and native (host processes, local mode).
    variants = {
        "sonoran.env": {"DB_HOSTPORT": "timescaledb:5432", "MQTT_HOST": "mqtt.efmesh.com" if mode == "prod"
                        else "broker", "MQTT_PORT": "8883", "WEB_BIND_PORT": "8000",
                        "RADIO_OVERRIDES_PATH": "/stack/config/sonoran/nodes.yaml"},
        "sonoran.native.env": {"DB_HOSTPORT": "127.0.0.1:15432", "MQTT_HOST": "127.0.0.1", "MQTT_PORT": "18883",
                               "WEB_BIND_PORT": "18000",
                               "RADIO_OVERRIDES_PATH": str(STACK / "config/sonoran/nodes.yaml")},
    }
    for fname, v in variants.items():
        text = tpl
        for k, val in {**common, **v}.items():
            text = text.replace(f"@{k}@", val)
        left = re.findall(r"@[A-Z_]+@", text)
        if left:
            raise SystemExit(f"unfilled placeholders in {fname}: {left}")
        write(RUN / fname, text, 0o600)


def organiser_site() -> str:
    """Local: efmesh-pages site/organiser/ at HEAD, WITHOUT data/ (synthetic fixtures; they must never be served
    as real), into .run/organiser-site for the organiser container. Same rule as production (efmesh-deploy
    docs/ORGANISER.md: git archive | tar --exclude data). Rewritten on every run; committed files only."""
    out = RUN / "organiser-site"
    if not (PAGES_DIR / ".git").exists():
        return f"organiser site skipped ({PAGES_DIR} not found)"
    tar = subprocess.run(["git", "-C", str(PAGES_DIR), "archive", "--format=tar", "HEAD", "site/organiser"],
                         check=True, capture_output=True).stdout
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    pre = "site/organiser/"
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        keep = []
        for m in tf.getmembers():
            rel = m.name[len(pre):] if m.name.startswith(pre) else ""
            if (not rel or rel == "data" or rel.startswith("data/") or rel == "flow.html"
                    or not (m.isfile() or m.isdir())):  # flow.html: no data source, dropped (lead 12-22)
                continue
            m.name = rel
            keep.append(m)
        tf.extractall(out, members=keep, filter="data")
    for d, _, files in os.walk(out):
        os.chmod(d, 0o755)
        for f in files:
            os.chmod(os.path.join(d, f), 0o644)
    if (out / "data").exists() or not (out / "heat.html").is_file():
        raise SystemExit("organiser site: data/ present or heat.html missing")
    return "organiser site in .run/organiser-site (no data/)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["local", "prod"], default="local")
    a = ap.parse_args()
    RUN.mkdir(exist_ok=True)
    os.chmod(RUN, 0o755)  # colima bind mounts need traverse; secrets/ itself is 0700
    # Test logins (observer, rogue, the example camp) exist in local mode only.
    for u in LOGINS_8883 + (LOGINS_8883_TEST + LOGINS_CAMP if a.mode == "local" else []):
        # Logins that go on a radio must fit MQTTConfig.password (31 bytes): 18 bytes -> 24 chars, 144 bits.
        secret_file(u + ".pw", 18)
    for k in DB_SECRETS:
        secret_file(k.lower() + ".pw")
    secret_file("status.token", 32)
    make_certs(a.mode)
    render_broker(a.mode)
    render_sonoran(a.mode)
    for d in ("internal", "internal/organiser", "ingest", "logs", "pids", "sonoran-cwd", "stamps"):
        (RUN / d).mkdir(exist_ok=True)
    os.chmod(RUN / "internal", 0o750)
    # efmesh-ingest --heat-json writes heat.json (0640) here; the organiser container mounts ONLY this
    # directory, read-only (never internal/ itself: busy.json and stats.json live there).
    os.chmod(RUN / "internal" / "organiser", 0o750)
    if a.mode == "local":
        print(organiser_site())
    print(f"init ok ({a.mode}): .run/certs, .run/secrets (0600), .run/broker, .run/sonoran*.env")
    return 0


if __name__ == "__main__":
    sys.exit(main())
