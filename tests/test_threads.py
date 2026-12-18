import io
import json

from pagine_agent.runner import run_cycle
from tests.test_runner import DAY, FakeFB, _now, _rowp, _setup_public


class FakeTH:
    def __init__(self):
        self.calls = []

    def publish(self, text, image_url=None):
        self.calls.append(("publish", text, image_url))
        return f"th-{len(self.calls)}"

    def first_comment(self, post_id, message):
        self.calls.append(("reply", post_id, message))


def _pages_th(pages):
    return [{**pages[0], "threads_user_id": "123"}]


def test_threads_post_with_image_and_reply(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "Ciao",
                                                           "facebook,threads", link="https://x.it")])
    fb, th = FakeFB(), FakeTH()
    results = run_cycle(config, _pages_th(pages), sources, lambda p: fb, now=_now("19:30"),
                        th_factory=lambda p: th)
    assert sorted(r[3] for r in results) == ["published", "published"]
    assert th.calls[0] == ("publish", "Ciao\n\n#test", f"https://example.test/Images/{DAY:03d}.jpg")
    assert th.calls[1] == ("reply", "th-1", "https://x.it")
    state = json.loads((tmp_path / "state" / "SdS.json").read_text())
    assert state[f"{DAY}:Post:0:threads"]["status"] == "published"
    assert run_cycle(config, _pages_th(pages), sources, lambda p: fb, now=_now("19:40"),
                     th_factory=lambda p: th) == []


def test_threads_text_only(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Testo", "19:00", "Solo testo", "threads")])
    th = FakeTH()
    results = run_cycle(config, _pages_th(pages), sources, lambda p: FakeFB(), now=_now("19:30"),
                        th_factory=lambda p: th)
    assert results == [("SdS", DAY, "Testo", "published")]
    assert th.calls[0][2] is None


def test_threads_not_configured_is_skipped(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "T", "threads")])
    results = run_cycle(config, pages, sources, lambda p: FakeFB(), now=_now("19:30"),
                        th_factory=lambda p: FakeTH())
    assert results == [("SdS", DAY, "Post", "skipped-platform")]


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_threads_publisher_flow():
    from pagine_agent.threads import ThreadsPublisher
    seen = []
    replies = [{"id": "c1"}, {"status": "FINISHED"}, {"id": "p1"}]

    def opener(request, timeout):
        seen.append((request.get_method(), request.full_url))
        return _Resp(json.dumps(replies.pop(0)).encode())

    th = ThreadsPublisher("42", "tok", opener=opener, status_delay=0)
    assert th.publish("ciao") == "p1"
    assert seen[0] == ("POST", "https://graph.threads.net/v1.0/42/threads")
    assert seen[2] == ("POST", "https://graph.threads.net/v1.0/42/threads_publish")


def test_threads_text_too_long():
    import pytest
    from pagine_agent.threads import ThreadsError, ThreadsPublisher
    with pytest.raises(ThreadsError):
        ThreadsPublisher("42", "tok").publish("x" * 501)


def test_threads_missing_token_fails_only_threads(tmp_path):
    from pagine_agent.threads import ThreadsError
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "Ciao",
                                                           "facebook,threads")])
    fb = FakeFB()

    def factory(page):
        raise ThreadsError("Threads: user id o token mancanti")

    results = run_cycle(config, _pages_th(pages), sources, lambda p: fb, now=_now("19:30"),
                        th_factory=factory)
    assert sorted(r[3] for r in results) == ["failed", "published"]
