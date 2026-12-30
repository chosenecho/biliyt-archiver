import hashlib
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from biliyt.bilibili.archiver import BilibiliArchiver, _ModuleInterrupted
from biliyt.bilibili.attachments import sync_attachments
from biliyt.bilibili.client import BilibiliApiError, BilibiliAuthError, BilibiliRiskControlError
from biliyt.bilibili.render import render_comments_markdown, render_dynamic_markdown
from biliyt.platform import Platform
from biliyt.state import StateStore

A = "https://i0.hdslb.com/bfs/a.jpg?z=1&a=%2F"
B = "https://i1.biliimg.com/b.png"
C = "https://i2.hdslb.com/c.webp"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def bundle(*urls):
    reply = dict(rpid=23, content=dict(pictures=[dict(img_src=url) for url in urls]))
    return dict(type=1, oid="52", carrier_title="demo", pinned=[reply], up_replied=[reply], top=[reply])


def ledger(folder):
    return [json.loads(line) for line in (folder / "images.jsonl").read_bytes().splitlines()]


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "target"
    target = SimpleNamespace(id="demo", platform=Platform.BILIBILI, download_dir=root)
    state = StateStore(tmp_path / "state")
    events = []
    archiver = BilibiliArchiver(state, on_event=lambda name, data: events.append((name, data)))
    buffer = io.BytesIO()
    Image.new("RGB", (4, 5), "red").save(buffer, "PNG")
    data = buffer.getvalue()
    calls = []
    responses = {}

    def download(url):
        calls.append(url)
        result = responses.get(url, data)
        if isinstance(result, Exception):
            raise result
        return result

    def sync(kind="comment_images", **kwargs):
        return sync_attachments(archiver, target, SimpleNamespace(download_image=download), kind, **kwargs)

    return SimpleNamespace(
        root=root,
        folder=root / "comment_images",
        state=state,
        events=events,
        calls=calls,
        responses=responses,
        data=data,
        sync=sync,
    )


@pytest.mark.parametrize(
    "path",
    [
        "x.comments.json",
        "videos/x.comments.json",
        "comments/1-52.json",
        "articles/topic/comments.json",
        "dynamics/01/comments.json",
    ],
)
def test_comment_sources(env, path):
    doc = bundle(A[6:], B)
    root = doc["top"][0]
    root["content"]["pictures"][0].update(img_width=4, img_height=5)
    root["replies"] = [
        dict(
            rpid_str="999999999999999999",
            content=dict(pictures=[dict(img_src=A)]),
            replies=[dict(rpid=33, content=dict(pictures=[dict(img_src=C)]))],
        )
    ]
    src = write(env.root / path, doc)
    md = src.with_suffix(".md")
    md.write_text(render_comments_markdown(title="demo", bundle=doc, oid="52", rtype=1), encoding="utf-8")
    assert env.sync().saved == 2
    assert env.calls == [A, B]
    refs = json.loads((env.folder / "links.json").read_bytes())
    assert refs[A] == [
        dict(section="1:52", rpid="23", position=1, width=4, height=5),
        dict(section="1:52", rpid="999999999999999999", position=1, width=None, height=None),
    ]
    assert refs[B][0]["position"] == 2
    digest = sha(env.data)
    obj = f"objects/{digest[:2]}/{digest}.png"
    assert ledger(env.folder) == [
        dict(url_sha256=sha(url.encode()), path=obj, sha256=digest, width=4, height=5, size=len(env.data))
        for url in [A, B]
    ]
    assert (env.folder / obj).read_bytes() == env.data
    assert md.read_text(encoding="utf-8").count("comment_images/" + obj) == 3
    assert env.sync(full=True).already_archived == 2
    assert env.calls == [A, B]
    assert json.loads(src.read_bytes()) == doc


def test_cards_and_refresh(env):
    card = {"live": {"cover": A}, "archive": {"cover": B}, "common": {"cover": B}}
    doc = dict(id_str="93", modules=dict(module_dynamic=dict(major=card, additional=card)))
    doc["orig"] = dict(
        id_str="44",
        modules=dict(module_dynamic=dict(additional={"music": {"cover": A}})),
        orig=dict(modules=dict(module_dynamic=dict(major={"ugc": {"cover": C}}))),
    )
    src = write(env.root / "dynamics/example/dynamic.json", doc)
    md = src.with_suffix(".md")
    md.write_text(render_dynamic_markdown(doc), encoding="utf-8")
    assert env.sync("card_images").saved == 1
    links = env.root / "card_images/links.json"
    assert json.loads(links.read_bytes()) == {A: [["93", "author", "live"]] * 2 + [["93", "forwarded", "music"]]}
    assert md.read_text(encoding="utf-8").count("../../card_images/objects/") == 3
    md.write_bytes(b"manual text")
    doc["modules"]["module_dynamic"]["additional"] = {"ugc": {"cover": B}}
    write(src, doc)
    assert env.sync("card_images").saved == 1
    assert json.loads(links.read_bytes()) == {
        A: [["93", "author", "live"], ["93", "forwarded", "music"]],
        B: [["93", "author", "ugc"]],
    }
    assert env.calls == [A, B]
    assert md.read_bytes() == b"manual text"


def test_limit_dry_run_and_independent_fill(env):
    src = write(env.root / "comments/1-52.json", bundle(A, B, C))
    src.with_suffix(".md").write_bytes(b"manual")
    assert env.sync(dry_run=True).discovered == 3
    assert not env.folder.exists() and not env.calls and not env.state.state_dir.exists()
    assert env.sync(limit_override=1).saved == 1
    assert src.with_suffix(".md").read_bytes() == b"manual"
    src.unlink()
    assert env.sync(limit_override=1).saved == 1
    assert env.sync().saved == 1
    assert env.calls == [A, B, C]
    obj = env.folder / ledger(env.folder)[0]["path"]
    obj.unlink()
    assert env.sync().saved == 1
    assert obj.read_bytes() == env.data
    obj.write_bytes(b"manual")
    assert env.sync().failed == 3
    assert obj.read_bytes() == b"manual"


@pytest.mark.parametrize("error", [BilibiliRiskControlError, BilibiliAuthError])
def test_interrupt_and_retry(env, error):
    write(env.root / "v.comments.json", bundle(A, B, C))
    env.responses[B] = error("stop")
    with pytest.raises(_ModuleInterrupted) as stopped:
        env.sync()
    assert isinstance(stopped.value.cause, error)
    assert stopped.value.stats.saved == 1
    assert env.calls == [A, B]
    assert len(ledger(env.folder)) == 1
    assert env.events[-1][0] == "ext_module_done"
    (rec,) = env.state.load_failed()
    assert (rec.item_type, rec.url) == ("comment_images", "biliyt://image/" + sha(B.encode()))
    env.responses.clear()
    assert env.sync(record=rec).saved == 1
    assert env.calls == [A, B, B]
    assert not env.state.load_failed()
    rec.url = "https://i0.hdslb.com/not-in-map"
    assert env.sync(record=rec).failed == 1
    assert len(env.calls) == 3


def test_unavailable_and_bad_data(env):
    write(env.root / "v.comments.json", bundle(A, B, C))
    env.responses.update({A: BilibiliApiError("gone", http_status=404), B: env.data[:-15], C: b"<html>"})
    assert env.sync().failed == 3
    assert not (env.folder / "objects").exists()
    key = sha(A.encode())
    missing = env.folder / "unavailable.json"
    item = json.loads(missing.read_bytes())[key]
    evidence = (env.folder / item["evidence"]).read_bytes()
    assert sha(evidence) == item["evidence_sha256"]
    assert json.loads(evidence) == dict(key=key, reason="http_404")
    env.responses.clear()
    stats = env.sync()
    assert stats.closed == 1 and stats.saved == 2
    assert env.sync(full=True).saved == 1
    assert json.loads(missing.read_bytes()) == {}
    assert not env.state.load_failed()


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "//localhost/a",
        "https://i0.hdslb.com.evil/a",
        "https://user@i0.hdslb.com/x",
        "https://evil.com\\@i0.hdslb.com/x",
        "https://i0.hdslb.com:443/a",
        "https://i0.hdslb.com\n/a",
    ],
)
def test_unsafe_source(env, url):
    write(env.root / "v.comments.json", bundle(url, A))
    stats = env.sync()
    assert stats.failed == 1 and stats.saved == 1
    assert env.calls == [A]


def test_untrusted_ledger(env):
    write(env.root / "v.comments.json", bundle(A))
    assert env.sync().saved == 1
    (row,) = ledger(env.folder)
    row["path"] = "../outside"
    write(env.folder / "images.jsonl", row)
    assert env.sync().failed == 1
    assert env.calls == [A]
    assert ledger(env.folder) == [row]


@pytest.mark.parametrize("status", [302, 401, 403, 412, 429])
def test_real_client_offline(env, status):
    from contextlib import contextmanager

    from biliyt.bilibili.client import BilibiliWebClient

    requests = []

    @contextmanager
    def stream(method, url, **options):
        requests.append((method, url, options["allow_redirects"]))
        yield SimpleNamespace(status_code=status, headers={"location": "https://localhost/x"})

    client = BilibiliWebClient(session=SimpleNamespace(stream=stream), sleeper=lambda _: None)
    target = SimpleNamespace(id="demo", platform=Platform.BILIBILI, download_dir=env.root)
    write(
        env.root / "dynamics/x/dynamic.json",
        dict(id_str="77", modules=dict(module_dynamic=dict(major={"music": {"cover": A}}))),
    )
    archiver = BilibiliArchiver(env.state)
    if status == 302:
        assert sync_attachments(archiver, target, client, "card_images").failed == 1
    else:
        with pytest.raises(_ModuleInterrupted) as stopped:
            sync_attachments(archiver, target, client, "card_images")
        assert stopped.value.cause.http_status == status
        assert client.circuit_open
    assert requests == [("GET", A, False)]
    (rec,) = env.state.load_failed()
    assert rec.item_type == "card_images"
    assert A not in env.state.failed_file.read_text(encoding="utf-8")
    assert env.sync("card_images", record=rec).saved == 1


def test_bad_mapping_does_not_overwrite(env):
    write(env.root / "v.comments.json", bundle(A))
    path = write(env.folder / "links.json", [])
    assert env.sync().failed == 1
    assert path.read_bytes() == b"[]"
    assert not env.calls


def test_evidence_escape(env):
    write(env.root / "v.comments.json", bundle(A))
    write(env.folder / "unavailable.json", {sha(A.encode()): dict(evidence="../x", reason="gone", evidence_sha256="x")})
    assert env.sync().failed == 1
    assert not env.calls


def test_localized_dynamic_and_edited_footer(env):
    draw = {"draw": {"items": [{"src": C}]}}
    doc = dict(
        id_str="99",
        type="DYNAMIC_TYPE_DRAW",
        modules=dict(module_dynamic=dict(major=draw, additional={"ugc": {"cover": A}})),
    )
    path = write(env.root / "dynamics/test/dynamic.json", doc)
    rel = f"images/01_{hashlib.sha1(C.encode()).hexdigest()[:10]}.png"
    img = path.parent / rel
    img.parent.mkdir()
    img.write_bytes(env.data)
    md = path.with_suffix(".md")
    md.write_text(render_dynamic_markdown(doc, {C: rel}), encoding="utf-8")
    assert env.sync("card_images").saved == 1
    assert env.calls == [A]
    updated = md.read_text(encoding="utf-8")
    assert rel in updated and "card_images/objects/" in updated
    md.write_text(updated + "personal notes", encoding="utf-8")
    before = md.read_bytes()
    doc["modules"]["module_dynamic"]["additional"] = {}
    write(path, doc)
    assert env.sync("card_images").failed == 0
    assert md.read_bytes() == before


def test_preexisting_url_digest_and_partial_delivery(env):
    source = A.replace("https:", "http:")
    ref = dict(section="1:52", rpid="45", position=1, width=None, height=None)
    path = write(env.folder / "links.json", {source: [ref]})
    before = path.read_bytes()
    assert env.sync().saved == 1
    assert ledger(env.folder)[0]["url_sha256"] == sha(source.encode())
    assert path.read_bytes() == before
    assert env.calls == [A]


def test_damaged_source_does_not_block_other_sections(env):
    bad = write(env.root / "comments/1-66.json", {})
    bad.write_bytes(b"{")
    write(env.root / "comments/1-52.json", bundle(A))
    stats = env.sync()
    assert stats.saved == stats.failed == 1
    assert bad.read_bytes() == b"{"


def test_multipart_snapshots_deduplicate_by_comment_not_section(env):
    first = bundle(A)
    second = bundle(A)
    second["top"].append(dict(rpid=24, content=dict(pictures=[dict(img_src=A)])))
    write(env.root / "videos/p1.comments.json", first)
    write(env.root / "videos/p2.comments.json", second)
    assert env.sync().saved == 1
    links = json.loads((env.folder / "links.json").read_bytes())
    assert [r["rpid"] for r in links[A]] == ["23", "24"]
    assert env.calls == [A]
    write(env.root / "videos/p2.comments.json", bundle(B))
    assert env.sync().failed == 1
    assert env.calls == [A]


def test_retry_through_archiver(env):
    from contextlib import nullcontext

    write(env.root / "v.comments.json", bundle(A))
    env.responses[A] = OSError("network error")
    assert env.sync().failed == 1
    (rec,) = env.state.load_failed()
    target = SimpleNamespace(
        id="demo", platform=Platform.BILIBILI, download_dir=env.root, source="https://space.bilibili.com/123"
    )
    client = SimpleNamespace(download_image=lambda url: env.data)
    archiver = BilibiliArchiver(env.state, client_factory=lambda _: nullcontext(client))
    assert archiver.retry_failed_item(target, rec) == ("downloaded", "")
    assert not env.state.load_failed()
