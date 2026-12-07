import io
import json

from pagine_agent.threads_token import refresh, renew_all


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_refresh_reads_new_token():
    seen = []

    def opener(url, timeout):
        seen.append(url)
        return _Resp(json.dumps({"access_token": "nuovo", "expires_in": 5184000}).encode())

    assert refresh("vecchio", opener=opener) == ("nuovo", 5184000)
    assert "grant_type=th_refresh_token" in seen[0] and "access_token=vecchio" in seen[0]


def test_renew_all_skips_pages_without_token_and_isolates_failures():
    pages = [{"tag": "A", "threads_token_env": "TH_A"},
             {"tag": "B", "threads_token_env": "TH_B"},
             {"tag": "C", "threads_token_env": "TH_C"},
             {"tag": "D"}]
    env = {"TH_A": "ta", "TH_B": "rotto", "TH_C": "", "GITHUB_REPOSITORY": "u/r",
           "GH_SECRETS_TOKEN": "gh"}
    stored = []

    def refresher(token):
        if token == "rotto":
            raise RuntimeError("token scaduto")
        return token + "-new", 60 * 86400

    done, failed = renew_all(pages, env, refresher=refresher,
                             storer=lambda repo, name, value, gh: stored.append((repo, name, value)))
    assert stored == [("u/r", "TH_A", "ta-new")]
    assert done == [("A", "scade tra 60 giorni")]
    assert failed == [("B", "token scaduto")]
