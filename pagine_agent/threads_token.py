"""Rinnovo dei token Threads (durano 60 giorni) e aggiornamento dei secret GitHub.

Per ogni pagina di config/pages.json che ha "threads_token_env", legge il token
dalla variabile d'ambiente con quel nome, lo rinnova e riscrive il secret con
lo stesso nome. Le pagine senza token vengono saltate.

Uso (workflow threads-token, una volta a settimana):
  THREADS_TOKEN_CDL=... GH_SECRETS_TOKEN=... GITHUB_REPOSITORY=utente/repo \
  python -m pagine_agent.threads_token

GH_SECRETS_TOKEN: token GitHub fine-grained del proprietario del repo con il
permesso «Secrets: read and write» su questo repo.
"""
import argparse
import base64
import json
import os
import sys
import urllib.parse
import urllib.request

REFRESH_URL = "https://graph.threads.net/refresh_access_token"


def refresh(token, opener=urllib.request.urlopen):
    query = urllib.parse.urlencode({"grant_type": "th_refresh_token", "access_token": token})
    with opener(f"{REFRESH_URL}?{query}", timeout=60) as response:
        data = json.loads(response.read().decode("utf-8"))
    if not data.get("access_token"):
        raise RuntimeError(f"Rinnovo Threads senza token: {data}")
    return data["access_token"], int(data.get("expires_in", 0))


def _github(method, url, token, body=None):
    request = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=60) as response:
        text = response.read().decode("utf-8")
        return json.loads(text) if text else {}


def store_secret(repo, name, value, gh_token):
    from nacl import encoding, public

    key = _github("GET", f"https://api.github.com/repos/{repo}/actions/secrets/public-key", gh_token)
    sealed = public.SealedBox(public.PublicKey(key["key"].encode(), encoding.Base64Encoder()))
    encrypted = base64.b64encode(sealed.encrypt(value.encode())).decode()
    _github("PUT", f"https://api.github.com/repos/{repo}/actions/secrets/{name}", gh_token,
            {"encrypted_value": encrypted, "key_id": key["key_id"]})


def renew_all(pages, env, refresher=refresh, storer=store_secret):
    """Restituisce (rinnovati, falliti): liste di (tag, dettaglio)."""
    done, failed = [], []
    for page in pages:
        name = page.get("threads_token_env")
        token = env.get(name, "") if name else ""
        if not token:
            continue
        try:
            new_token, expires = refresher(token)
            storer(env["GITHUB_REPOSITORY"], name, new_token, env["GH_SECRETS_TOKEN"])
            done.append((page["tag"], f"scade tra {expires // 86400} giorni"))
        except Exception as exc:  # un token rotto non deve bloccare gli altri
            failed.append((page["tag"], str(exc)[:200]))
    return done, failed


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pagine_agent.threads_token")
    parser.add_argument("--config", default="config/pages.json")
    args = parser.parse_args(argv)
    with open(args.config, encoding="utf-8") as fh:
        pages = json.load(fh)["pages"]
    done, failed = renew_all(pages, os.environ)
    if not done and not failed:
        print("Nessun token Threads configurato: niente da rinnovare")
    for tag, detail in done:
        print(f"[{tag}] token Threads rinnovato: {detail}")
    for tag, detail in failed:
        print(f"[{tag}] rinnovo token Threads FALLITO: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
