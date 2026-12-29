#!/usr/bin/env python3
"""Publish axent-farm to a public GitHub repo, set Actions secrets and start the first run.

Needs a GitHub token with rights to create a repo, push workflows and write repo secrets:
  - classic PAT:   scopes `repo` + `workflow`
  - fine-grained:  Administration RW, Contents RW, Workflows RW, Secrets RW, Variables RW

Token comes from --token or the GITHUB_TOKEN env var (never written to disk by this script).

    python publish_github.py --token ghp_... --repo axent-farm \
        --email you@example.com --password "pw" [--solver-key CAP-XXXX]

Without --solver-key the repo runs in the free mode: hourly workflow, real Chrome under Xvfb on the runner.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
API = "https://api.github.com"
API_VERSION = "2022-11-28"
WORKFLOW_FILE = "axent-farm.yml"


def log(msg: str) -> None:
    print(f"[publish] {msg}", flush=True)


def gh(method: str, token: str, path: str, **kw) -> requests.Response:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "axent-farm-publisher",
    }
    return requests.request(method, path if path.startswith("http") else API + path, headers=headers, timeout=60, **kw)


def git(*args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env:
        full_env.update(env)
    return subprocess.run(["git", *args], cwd=str(ROOT), env=full_env, text=True, capture_output=True, check=check)


def encrypt_secret(public_key_b64: str, value: str) -> str:
    from nacl import encoding, public  # PyNaCl

    pub = public.PublicKey(public_key_b64.encode(), encoding.Base64Encoder())
    sealed = public.SealedBox(pub).encrypt(value.encode("utf-8"))
    return base64.b64encode(sealed).decode("ascii")


def set_secret(token: str, repo: str, name: str, value: str) -> None:
    key_resp = gh("GET", token, f"/repos/{repo}/actions/secrets/public-key")
    key_resp.raise_for_status()
    key = key_resp.json()
    payload = {"encrypted_value": encrypt_secret(key["key"], value), "key_id": key["key_id"]}
    r = gh("PUT", token, f"/repos/{repo}/actions/secrets/{name}", json=payload)
    if r.status_code not in (201, 204):
        raise RuntimeError(f"set secret {name}: {r.status_code} {r.text[:200]}")
    log(f"secret {name} set")


def set_variable(token: str, repo: str, name: str, value: str) -> None:
    r = gh("POST", token, f"/repos/{repo}/actions/variables", json={"name": name, "value": value})
    if r.status_code == 409:  # already exists -> patch
        r = gh("PATCH", token, f"/repos/{repo}/actions/variables/{name}", json={"name": name, "value": value})
    if r.status_code not in (201, 204):
        raise RuntimeError(f"set variable {name}: {r.status_code} {r.text[:200]}")
    log(f"variable {name}={value} set")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""), help="GitHub PAT (or GITHUB_TOKEN env)")
    ap.add_argument("--repo", default="axent-farm", help="repository name to create/use")
    ap.add_argument("--email", required=True, help="AxentHost account email (AXENT_EMAIL secret)")
    ap.add_argument("--password", required=True, help="AxentHost account password (AXENT_PASSWORD secret)")
    ap.add_argument("--solver-key", default="", help="optional capsolver/2captcha key; omit for the free browser-under-Xvfb mode")
    ap.add_argument("--provider", default="capsolver", choices=["capsolver", "2captcha"], help="SOLVER_PROVIDER variable")
    ap.add_argument("--no-dispatch", action="store_true", help="do not start a workflow run after publishing")
    args = ap.parse_args()

    token = (args.token or "").strip()
    if not token:
        raise SystemExit("no GitHub token: pass --token or set GITHUB_TOKEN")
    if not (ROOT / ".git").exists():
        raise SystemExit(f"{ROOT} is not a git repository")

    try:
        import nacl  # noqa: F401
    except ImportError:
        raise SystemExit("PyNaCl missing: python -m pip install pynacl")

    me = gh("GET", token, "/user")
    if me.status_code != 200:
        raise SystemExit(f"token rejected by GitHub ({me.status_code}): {me.text[:200]}")
    login = me.json()["login"]
    log(f"authenticated as {login}")

    repo_name = args.repo
    full = f"{login}/{repo_name}"
    created = gh("POST", token, "/user/repos", json={
        "name": repo_name, "private": False, "auto_init": False,
        "description": "AxentHost hourly credit farmer (claims + daily wheel)",
    })
    if created.status_code == 201:
        log(f"repo {full} created (public)")
        branch = "main"
    elif created.status_code == 422:
        info = gh("GET", token, f"/repos/{full}")
        if info.status_code != 200:
            raise SystemExit(f"repo {full} not creatable: {created.json().get('message')} / {info.status_code}")
        branch = info.json().get("default_branch") or "main"
        log(f"repo {full} exists (default branch {branch})")
    else:
        raise SystemExit(f"create repo failed ({created.status_code}): {created.text[:300]}")

    if git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != branch:
        raise SystemExit(f"local branch is not {branch!r} — switch first: git branch -M {branch}")

    remote_url = f"https://github.com/{full}.git"
    remotes = git("remote").stdout.split()
    if "origin" in remotes:
        git("remote", "set-url", "origin", remote_url)
    else:
        git("remote", "add", "origin", remote_url)
    log(f"remote origin -> {remote_url}")

    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    push = git("-c", f"http.extraheader=AUTHORIZATION: basic {basic}", "push", "-u", "origin", "HEAD:refs/heads/" + branch, check=False)
    if push.returncode != 0:
        print(push.stdout)
        print(push.stderr, file=sys.stderr)
        raise SystemExit("git push failed (token needs Contents: RW and Workflows: RW to push .github/workflows)")
    log(f"pushed to {full} ({branch})")

    set_secret(token, full, "AXENT_EMAIL", args.email)
    set_secret(token, full, "AXENT_PASSWORD", args.password)
    if args.solver_key.strip():
        set_secret(token, full, "CAPSOLVER_KEY", args.solver_key)
        set_variable(token, full, "SOLVER_PROVIDER", args.provider)
        log("mode: solver (CAPSOLVER_KEY set)")
    else:
        log("mode: free browser-xvfb (no CAPSOLVER_KEY -> Chrome under Xvfb on the runner)")

    wf = gh("GET", token, f"/repos/{full}/actions/workflows")
    state = None
    if wf.status_code == 200:
        for w in wf.json().get("workflows", []):
            if w.get("path", "").endswith(WORKFLOW_FILE):
                state = w.get("state")
                wid = w.get("id")
                if state != "active":
                    gh("PUT", token, f"/repos/{full}/actions/workflows/{wid}/enable")
                    log(f"workflow {WORKFLOW_FILE} enabled (was {state})")
                else:
                    log(f"workflow {WORKFLOW_FILE} active")
                break
    if state is None:
        log(f"warning: workflow {WORKFLOW_FILE} not listed yet — open Actions tab once")

    if not args.no_dispatch:
        d = gh("POST", token, f"/repos/{full}/actions/workflows/{WORKFLOW_FILE}/dispatches", json={"ref": branch})
        if d.status_code == 204:
            log("first run dispatched (Actions tab shows it within a few seconds)")
        else:
            log(f"dispatch failed ({d.status_code}): {d.text[:200]}")

    log(f"done: https://github.com/{full}")
    log("check: https://github.com/{}/actions".format(full))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
