"""Test del ciclo di pubblicazione con dati sintetici e un Facebook finto."""
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pagine_agent.media import LocalSource  # noqa: E402
from pagine_agent.runner import run_cycle  # noqa: E402

TZ = ZoneInfo("Europe/Rome")
HEADER = ("GIORNO;NOME_GIORNO;ARGOMENTO;ROMANZO;TIPO;MEDIA;TESTO;HASHTAGS;ORA;"
          "PIATTAFORME;LINK NEL PRIMO COMMENTO;STATO;POST_ID;ERRORE;ULTIMO_TENTATIVO;APPROVATO")
DAY = 330  # 26 novembre 2026


class FakeFB:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def publish(self, text, images=(), video=None, ai_label=False):
        self.calls.append((text, tuple(images), video, ai_label))
        if self.fail:
            from pagine_agent.facebook import FacebookError
            raise FacebookError("errore finto")
        return f"post-{len(self.calls)}"

    def first_comment(self, post_id, message):
        self.calls.append(("comment", post_id, message))


def _row(giorno, tipo, ora, testo="", media="", approvato="sì", link=""):
    cells = {"GIORNO": str(giorno), "TIPO": tipo, "ORA": ora, "TESTO": testo, "MEDIA": media,
             "HASHTAGS": "#test", "PIATTAFORME": "facebook", "LINK NEL PRIMO COMMENTO": link,
             "APPROVATO": approvato}
    names = HEADER.split(";")
    return ";".join(cells.get(name, "") for name in names)


def _setup(tmp_path, rows):
    page = tmp_path / "content" / "SdS"
    (page / "Images").mkdir(parents=True)
    (page / "Text").mkdir()
    (page / "reg2026.csv").write_text("\n".join([HEADER] + rows) + "\n", encoding="utf-8-sig")
    (page / "Images" / f"{DAY:03d}.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    config = {"timezone": "Europe/Rome", "state_dir": str(tmp_path / "state"),
              "grace_minutes": 30, "retry_minutes": 30}
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv"}]
    sources = {"SdS": LocalSource(str(page))}
    return config, pages, sources


def _now(hhmm):
    return datetime.strptime(f"2026-11-26 {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def test_publishes_only_approved_rows_when_due(tmp_path):
    rows = [
        _row(DAY, "Post", "19:00", testo="Testo A", media="", link="https://example.com/x"),
        _row(DAY, "Testo", "19:05", testo="Solo testo B", approvato=""),
    ]
    config, pages, sources = _setup(tmp_path, rows)
    fb = FakeFB()
    results = run_cycle(config, pages, sources, lambda page: fb, now=_now("19:30"))
    assert results == [("SdS", DAY, "Post", "published")]
    assert fb.calls[0][0].startswith("Testo A")
    assert fb.calls[1] == ("comment", "post-1", "https://example.com/x")
    state = json.loads((tmp_path / "state" / "SdS.json").read_text())
    assert state[f"{DAY}:Post:0"]["status"] == "published"


def test_not_due_before_time(tmp_path):
    config, pages, sources = _setup(tmp_path, [_row(DAY, "Post", "19:00", testo="A")])
    fb = FakeFB()
    assert run_cycle(config, pages, sources, lambda p: fb, now=_now("18:59")) == []
    assert fb.calls == []


def test_published_is_not_republished(tmp_path):
    config, pages, sources = _setup(tmp_path, [_row(DAY, "Testo", "19:00", testo="A")])
    fb = FakeFB()
    run_cycle(config, pages, sources, lambda p: fb, now=_now("19:10"))
    again = run_cycle(config, pages, sources, lambda p: fb, now=_now("19:40"))
    assert again == []
    assert len(fb.calls) == 1


def test_late_row_is_skipped_after_grace(tmp_path):
    config, pages, sources = _setup(tmp_path, [_row(DAY, "Testo", "19:00", testo="A")])
    fb = FakeFB()
    results = run_cycle(config, pages, sources, lambda p: fb, now=_now("20:00"))
    assert results == [("SdS", DAY, "Testo", "skipped-late")]
    assert fb.calls == []


def test_missing_media_is_skipped(tmp_path):
    config, pages, sources = _setup(tmp_path, [_row(DAY, "Video", "19:00", testo="A")])
    fb = FakeFB()
    results = run_cycle(config, pages, sources, lambda p: fb, now=_now("19:05"))
    assert results == [("SdS", DAY, "Video", "skipped-missing-media")]
    assert fb.calls == []


def test_failed_is_retried_after_retry_window(tmp_path):
    config, pages, sources = _setup(tmp_path, [_row(DAY, "Testo", "19:00", testo="A")])
    failing = FakeFB(fail=True)
    first = run_cycle(config, pages, sources, lambda p: failing, now=_now("19:05"))
    assert first == [("SdS", DAY, "Testo", "failed")]
    too_soon = run_cycle(config, pages, sources, lambda p: FakeFB(), now=_now("19:20"))
    assert too_soon == []
    ok = FakeFB()
    later = run_cycle(config, pages, sources, lambda p: ok, now=_now("19:40"))
    assert later == [("SdS", DAY, "Testo", "published")]


class FakeIG:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def publish_image(self, url, caption):
        self.calls.append(("publish", url, caption))
        if self.fail:
            from pagine_agent.facebook import FacebookError
            raise FacebookError("errore finto Instagram")
        return f"media-{len(self.calls)}"

    def first_comment(self, media_id, message):
        self.calls.append(("comment", media_id, message))


class PublicLocal(LocalSource):
    def public_url(self, folder, name):
        return f"https://example.test/{folder}/{name}"


def _rowp(giorno, tipo, ora, testo="", piattaforme="facebook", link=""):
    cells = {"GIORNO": str(giorno), "TIPO": tipo, "ORA": ora, "TESTO": testo,
             "HASHTAGS": "#test", "PIATTAFORME": piattaforme, "LINK NEL PRIMO COMMENTO": link,
             "APPROVATO": "sì"}
    names = HEADER.split(";")
    return ";".join(cells.get(name, "") for name in names)


def _setup_public(tmp_path, rows):
    config, pages, sources = _setup(tmp_path, rows)
    pages = [{**pages[0], "instagram_account_id": "17841407308300181"}]
    sources = {"SdS": PublicLocal(sources["SdS"].root)}
    return config, pages, sources


def test_platforms_parsing():
    from pagine_agent.registry import parse_registry
    text = "\n".join([HEADER,
                      _rowp(DAY, "Post", "19:00", piattaforme="facebook,instagram"),
                      _rowp(DAY, "Post", "20:00", piattaforme=""),
                      _rowp(DAY, "Post", "21:00", piattaforme="instagram")])
    rows = parse_registry(text)
    assert rows[0].platforms == ["facebook", "instagram"]
    assert rows[1].platforms == ["facebook"]
    assert rows[2].platforms == ["instagram"]


def test_instagram_only_publishes_image_with_public_url(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "Testo IG",
                                                           "instagram", link="https://example.com/x")])
    fb, ig = FakeFB(), FakeIG()
    results = run_cycle(config, pages, sources, lambda p: fb, now=_now("19:30"),
                        ig_factory=lambda p: ig)
    assert results == [("SdS", DAY, "Post", "published")]
    assert fb.calls == []
    assert ig.calls[0][0] == "publish"
    assert ig.calls[0][1] == f"https://example.test/Images/{DAY:03d}.jpg"
    assert ig.calls[0][2].startswith("Testo IG")
    assert ig.calls[1] == ("comment", "media-1", "https://example.com/x")
    state = json.loads((tmp_path / "state" / "SdS.json").read_text())
    assert state[f"{DAY}:Post:0:instagram"]["status"] == "published"
    assert f"{DAY}:Post:0" not in state


def test_both_platforms_keep_separate_state(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "Testo",
                                                           "facebook,instagram")])
    fb, ig = FakeFB(), FakeIG()
    results = run_cycle(config, pages, sources, lambda p: fb, now=_now("19:30"),
                        ig_factory=lambda p: ig)
    assert sorted(r[3] for r in results) == ["published", "published"]
    state = json.loads((tmp_path / "state" / "SdS.json").read_text())
    assert state[f"{DAY}:Post:0"]["status"] == "published"
    assert state[f"{DAY}:Post:0:instagram"]["status"] == "published"
    again = run_cycle(config, pages, sources, lambda p: fb, now=_now("19:40"),
                      ig_factory=lambda p: ig)
    assert again == []


def test_instagram_text_only_is_skipped(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Testo", "19:00", "Solo testo",
                                                           "instagram")])
    ig = FakeIG()
    results = run_cycle(config, pages, sources, lambda p: FakeFB(), now=_now("19:05"),
                        ig_factory=lambda p: ig)
    assert results == [("SdS", DAY, "Testo", "skipped-platform")]
    assert ig.calls == []


def test_instagram_not_configured_is_skipped(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "T", "instagram")])
    results = run_cycle(config, pages, sources, lambda p: FakeFB(), now=_now("19:05"))
    assert results == [("SdS", DAY, "Post", "skipped-platform")]


def test_instagram_failure_is_retried(tmp_path):
    config, pages, sources = _setup_public(tmp_path, [_rowp(DAY, "Post", "19:00", "T", "instagram")])
    first = run_cycle(config, pages, sources, lambda p: FakeFB(), now=_now("19:05"),
                      ig_factory=lambda p: FakeIG(fail=True))
    assert first == [("SdS", DAY, "Post", "failed")]
    later = run_cycle(config, pages, sources, lambda p: FakeFB(), now=_now("19:40"),
                      ig_factory=lambda p: FakeIG())
    assert later == [("SdS", DAY, "Post", "published")]
