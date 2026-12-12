"""A disposable local PostgreSQL (and optional PostgREST) for behaviour tests.

It only ever talks to a cluster it created itself in the directory it is given:
no DSN, URL or key is accepted from the environment, and `.env` is never read,
so it cannot be pointed at a real project.

Roles and default privileges imitate Supabase (anon, authenticated,
service_role with BYPASSRLS, and a non-superuser owner whose new objects are
granted to all three), because that is what a migration's REVOKEs have to undo.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

import httpx

ROOT = Path(__file__).resolve().parents[1]
DATABASE = "csg_disposable"
OWNER = "sb_owner"

_BOOTSTRAP = f"""
CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;
CREATE ROLE authenticator LOGIN NOINHERIT;
GRANT anon, authenticated, service_role TO authenticator;
CREATE ROLE {OWNER} LOGIN NOSUPERUSER BYPASSRLS;
GRANT anon, authenticated, service_role TO {OWNER};
ALTER SCHEMA public OWNER TO {OWNER};
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER} IN SCHEMA public
    GRANT ALL ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER} IN SCHEMA public
    GRANT ALL ON SEQUENCES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE {OWNER} IN SCHEMA public
    GRANT ALL ON FUNCTIONS TO anon, authenticated, service_role;
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Cluster:
    pg_bin: Path
    port: int
    rest_url: Optional[str] = None
    service_key: Optional[str] = None

    def run_sql(self, sql: str, *, user: str = OWNER, database: str = DATABASE,
                role: Optional[str] = None) -> subprocess.CompletedProcess[str]:
        """Run SQL through psql. `role` does SET ROLE first, as PostgREST does."""
        script = (f"SET ROLE {role};\n" if role else "") + sql
        return subprocess.run(
            [str(self.pg_bin / "psql"), "-X", "-q", "-t", "-A", "-F", "|",
             "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(self.port),
             "-U", user, "-d", database],
            input=script, capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "PGCLIENTENCODING": "UTF8"},
        )

    def sql(self, sql: str, **kw: object) -> str:
        done = self.run_sql(sql, **kw)  # type: ignore[arg-type]
        if done.returncode != 0:
            raise RuntimeError(done.stderr.strip())
        return done.stdout.strip()

    def apply_file(self, path: Path) -> None:
        self.sql(path.read_text(encoding="utf-8"))
        if self.rest_url:
            self.reload_schema()

    def reload_schema(self) -> None:
        self.sql("NOTIFY pgrst, 'reload schema';")
        time.sleep(1.0)


# The cluster listens only on loopback, has a random secret and is destroyed with
# its run, so the token only has to outlive the longest run that uses it.
TOKEN_LIFETIME_SECONDS = 7 * 24 * 3600


def _jwt(secret: str, role: str) -> str:
    def enc(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    head = enc(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = enc(json.dumps({"role": role, "exp": int(time.time()) + TOKEN_LIFETIME_SECONDS}).encode())
    sign = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{enc(sign)}"


@contextmanager
def disposable_cluster(
    base_dir: Path, pg_bin: Path, *, postgrest: Optional[Path] = None,
    sql_files: tuple[Path, ...] = (), max_rows: Optional[int] = None,
) -> Iterator[Cluster]:
    """Create, start and finally destroy a cluster under `base_dir`.

    `max_rows` sets PostgREST's `db-max-rows` (its per-request row cap), so paging
    code can be exercised against a cap lower than the page size it asks for."""
    pg_bin = Path(pg_bin)
    data = Path(base_dir) / "pgdata"
    if data.exists():
        raise RuntimeError(f"refusing to reuse an existing data directory: {data}")
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    subprocess.run([str(pg_bin / "initdb"), "-D", str(data), "-U", "postgres",
                    "--auth=trust", "--encoding=UTF8", "--no-locale"], check=True, **quiet)
    port = _free_port()
    rest: Optional[subprocess.Popen[bytes]] = None
    try:
        subprocess.run(
            [str(pg_bin / "pg_ctl"), "-D", str(data), "-w", "-l", str(Path(base_dir) / "postgres.log"),
             "-o", f"-p {port} -c listen_addresses=127.0.0.1 -c timezone=UTC", "start"],
            check=True, **quiet)
        cluster = Cluster(pg_bin=pg_bin, port=port)
        cluster.sql(f"CREATE DATABASE {DATABASE};", user="postgres", database="postgres")
        cluster.sql(_BOOTSTRAP, user="postgres")
        for path in (ROOT / "schema.sql",) if not sql_files else sql_files:
            cluster.apply_file(path)
        if postgrest:
            secret = secrets.token_hex(32)
            rest_port = _free_port()
            config = Path(base_dir) / "postgrest.conf"
            config.write_text(
                f'db-uri = "postgres://authenticator@127.0.0.1:{port}/{DATABASE}"\n'
                'db-schemas = "public"\ndb-anon-role = "anon"\n'
                f'jwt-secret = "{secret}"\nserver-host = "127.0.0.1"\nserver-port = {rest_port}\n'
                + (f'db-max-rows = {int(max_rows)}\n' if max_rows else ''),
                encoding="utf-8")
            log = open(Path(base_dir) / "postgrest.log", "ab")
            cluster.rest_url = f"http://127.0.0.1:{rest_port}"
            cluster.service_key = _jwt(secret, "service_role")
            # The Windows PostgREST binary now and then exits within a second of
            # printing "listening". That is the binary, not the database or the code
            # under test, so a start that dies is retried (twice); one that does not
            # come up in 30 seconds, or dies every time, still fails the run.
            for attempt in range(1, 4):
                rest = subprocess.Popen(
                    [str(postgrest), str(config)], stdout=log, stderr=log,
                    env={**os.environ, "PATH": str(pg_bin) + os.pathsep + os.environ.get("PATH", "")})
                deadline = time.monotonic() + 30
                up = False
                while True:
                    try:
                        if httpx.get(cluster.rest_url + "/", timeout=2).status_code < 500:
                            up = True
                            break
                    except httpx.HTTPError:
                        pass
                    if rest.poll() is not None or time.monotonic() > deadline:
                        break
                    time.sleep(0.3)
                if up:
                    break
                code = rest.poll()
                rest.kill()
                rest.wait(timeout=10)
                if code is None or attempt == 3:
                    raise RuntimeError(f"PostgREST did not start (exit code {code}, attempt {attempt}); see postgrest.log")
        yield cluster
    finally:
        if rest is not None:
            rest.kill()
            rest.wait(timeout=10)
        subprocess.run([str(pg_bin / "pg_ctl"), "-D", str(data), "-m", "immediate", "-w", "stop"], **quiet)
        shutil.rmtree(data, ignore_errors=True)
