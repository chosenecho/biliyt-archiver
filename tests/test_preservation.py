"""Exercise conversion guards with yt-dlp's real file writers, offline."""

from dataclasses import replace

import pytest
from test_media import local_ydl as local_ydl
from test_media import sample_files as sample_files
from test_media import streams, target_for

from biliyt.downloader import SyncEngine
from biliyt.options import build_download_opts
from biliyt.outputs import Files, LocalFiles, ProtectOutputsPP
from biliyt.state import StateStore

STEM = "2026-01-01 - demo [BVdemo]"


def test_legacy_display_id_only_allows_read_only_recovery(tmp_path):
    target = target_for(tmp_path, write_video=True)
    target.download_dir.mkdir(parents=True)
    info = target.download_dir / (STEM + ".info.json")
    info.write_bytes(b'{"display_id":"BVdemo"}')
    files = LocalFiles(target, set()).files["BVdemo"]
    files.validate_owner(target, "BVdemo", read_only=True)
    with pytest.raises(RuntimeError, match="元数据归属冲突"):
        files.validate_owner(target, "BVdemo")


@pytest.mark.parametrize(("stem", "metadata"), [
    ("title BVdemo", '{"display_id":"BVdemo"}'),
    ("title [BVother]", '{"display_id":"BVdemo"}'),
    (STEM, '{"display_id":"bvdemo"}'),
    (STEM, '{"id":"BVother","display_id":"BVdemo"}'),
    (STEM, '{"id":null,"display_id":"BVdemo"}'),
    (STEM, '{"_type":"playlist","display_id":"BVdemo"}'),
    (STEM, '{}'),
])
def test_read_only_recovery_rejects_ambiguous_metadata(tmp_path, stem, metadata):
    target = target_for(tmp_path, write_video=True)
    target.download_dir.mkdir(parents=True)
    info = target.download_dir / (stem + ".info.json")
    info.write_text(metadata, encoding="utf-8")
    with pytest.raises(RuntimeError, match="元数据归属冲突"):
        Files(metadata_paths=[info]).validate_owner(target, "BVdemo", read_only=True)


def test_incremental_absolute_audio_template_preserves_video(tmp_path, local_ydl, sample_files):
    local_ydl.combined_only = True
    target = target_for(tmp_path, write_audio=True)
    root = target.download_dir
    root.mkdir(parents=True)
    target = replace(target, filename_template=str(root / target.filename_template))
    video = root / (STEM + ".mp4")
    video.write_bytes(sample_files[0].read_bytes())
    original = video.read_bytes(), video.stat().st_mtime_ns
    state = StateStore(target.state_dir)
    result = SyncEngine(state, ydl_factory=local_ydl).sync_target(target)
    assert (video.read_bytes(), video.stat().st_mtime_ns) == original
    assert result.downloaded == 1 and not result.failed, result.errors
    assert streams(video.with_suffix(".m4a")) == {"audio"}
    assert state.read_archive_video_ids(target.id) == {"BVdemo"}


@pytest.mark.parametrize("nested", [True, False])
def test_nonempty_temp_video_is_never_archived(tmp_path, local_ydl, nested):
    target = target_for(tmp_path, write_video=True, embed_metadata=False, embed_chapters=False)
    temp = (target.download_dir if nested else tmp_path) / "scratch"
    temp.mkdir(parents=True)
    target = replace(target, temp_dir=temp)
    source = temp / (STEM + ".mp4")
    source.write_bytes(b"garbage")
    state = StateStore(target.state_dir)
    result = SyncEngine(state, ydl_factory=local_ydl).sync_target(target, full=True)
    assert result.failed == 1 and not result.downloaded
    assert source.read_bytes() == b"garbage"
    assert not (target.download_dir / source.name).exists()
    assert not state.read_archive_video_ids(target.id)


def test_unidentified_empty_audio_blocks_local_extraction(tmp_path, local_ydl, sample_files):
    target = replace(target_for(tmp_path, write_video=True, write_audio=True),
                     filename_template="%(title)s.%(ext)s")
    target.download_dir.mkdir(parents=True)
    video = target.download_dir / "demo.mp4"
    video.write_bytes(sample_files[0].read_bytes())
    audio = video.with_suffix(".m4a")
    audio.touch()
    state = StateStore(target.state_dir)
    result = SyncEngine(state, ydl_factory=local_ydl).sync_target(target)
    assert result.failed == 1 and state.load_failed()
    assert video.read_bytes() == sample_files[0].read_bytes() and audio.read_bytes() == b""


@pytest.mark.parametrize("metadata", ["{", '{"id":"BVdemo","_type":"playlist"}', '{"id":"BVother"}'])
def test_audio_repair_preserves_conflicting_metadata(tmp_path, local_ydl, sample_files, metadata):
    target = target_for(tmp_path, source="@demo", write_video=True, write_audio=True)
    target.download_dir.mkdir(parents=True)
    video = target.download_dir / (STEM + ".mp4")
    video.write_bytes(sample_files[0].read_bytes())
    audio = video.with_suffix(".m4a")
    audio.touch()
    info = video.with_suffix(".info.json")
    info.write_text(metadata, encoding="utf-8")
    originals = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (video, audio, info)}
    state = StateStore(target.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)

    def check_failure(result, attempt):
        assert result.failed == 1 and not result.downloaded, result.errors
        assert not state.read_archive_video_ids(target.id)
        failure, = state.load_failed()
        assert failure.video_id == "BVdemo" and failure.attempts == attempt
        assert "元数据归属冲突" in failure.error
        for path, original in originals.items():
            assert (path.read_bytes(), path.stat().st_mtime_ns) == original

    check_failure(engine.sync_target(target, full=True), 1)
    retry, = engine.retry_failed({target.id: target})
    check_failure(retry, 2)


@pytest.mark.parametrize("metadata", ["{", '{"id":"BVdemo","_type":"playlist"}', '{"id":"BVother"}'])
def test_video_only_retry_preserves_conflicting_metadata(tmp_path, local_ydl, metadata):
    target = target_for(tmp_path, source="@demo", write_video=True)
    target.download_dir.mkdir(parents=True)
    video = target.download_dir / (STEM + ".mp4")
    video.write_bytes(b"saved video")
    info = video.with_suffix(".info.json")
    info.write_text(metadata, encoding="utf-8")
    originals = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (video, info)}
    state = StateStore(target.state_dir)
    state.record_failure(target_id=target.id, platform=target.platform.value, url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    engine = SyncEngine(state, ydl_factory=local_ydl)
    retry, = engine.retry_failed({target.id: target})
    assert retry.failed == 1 and not retry.downloaded, retry.errors
    assert not state.read_archive_video_ids(target.id)
    failure, = state.load_failed()
    assert failure.video_id == "BVdemo" and failure.attempts == 2
    assert "元数据归属冲突" in failure.error
    for path, original in originals.items():
        assert (path.read_bytes(), path.stat().st_mtime_ns) == original


def test_video_only_retry_uses_metadata_for_title_template(tmp_path, local_ydl):
    target = replace(target_for(tmp_path, source="@demo", write_video=True),
                     filename_template="%(title)s.%(ext)s")
    target.download_dir.mkdir(parents=True)
    video = target.download_dir / "demo [another].mp4"
    video.write_bytes(b"saved video")
    video.with_suffix(".info.json").write_text('{"id":"BVdemo"}', encoding="utf-8")
    state = StateStore(target.state_dir)
    state.record_failure(target_id=target.id, platform=target.platform.value, url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    engine = SyncEngine(state, ydl_factory=local_ydl)
    retry, = engine.retry_failed({target.id: target})
    assert not retry.failed and not state.load_failed()
    assert state.read_archive_video_ids(target.id) == {"BVdemo"}
    assert not local_ydl.calls


def test_local_files_keeps_each_subtitle_format(tmp_path):
    target = target_for(tmp_path)
    target.download_dir.mkdir(parents=True)
    paths = {target.download_dir / (STEM + suffix) for suffix in (".zh.srt", ".zh.vtt")}
    for path in paths:
        path.write_bytes(b"saved")
    assert LocalFiles(target, set()).files["BVdemo"].subtitle_paths == paths


@pytest.mark.parametrize("conflict", [True, False])
@pytest.mark.parametrize("suffix", [".jpg", ".png", ".webp", ".zh.srt", ".zh.ass", ".zh.vtt", ".ZH.vtt"])
def test_preserve_conversion_files(tmp_path, local_ydl, conflict, suffix):
    cover = suffix in {".jpg", ".png", ".webp"}
    target = target_for(tmp_path, write_thumbnail=cover, convert_thumbnail="png",
                        write_subtitles=not cover, subtitle_langs=["all"], subtitle_format="vtt")
    root = target.download_dir
    root.mkdir(parents=True)
    original = root / (STEM + suffix)
    original.write_bytes(b"original")
    stamp = original.stat().st_mtime_ns
    metadata = root / (STEM + ".info.json")
    if conflict:
        metadata.write_bytes(b'{"id":"BVother"}')
    state = StateStore(target.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    result = engine.sync_target(target, full=conflict)
    assert original.read_bytes() == b"original" and original.stat().st_mtime_ns == stamp
    if conflict:
        assert result.failed == 1 and state.load_failed()
        assert metadata.read_bytes() == b'{"id":"BVother"}'
        assert set(root.iterdir()) == {original, metadata}
    else:
        assert not result.failed, result.errors
        expected = {original} if cover else {original, root / (STEM + ".en.vtt")}
        if suffix == ".ZH.vtt" and original != root / (STEM + ".zh.vtt"):
            expected.add(root / (STEM + ".zh.vtt"))
        assert set(root.iterdir()) == expected


def test_full_backfill_language_case_preserves_original(tmp_path, local_ydl):
    target = target_for(tmp_path, write_subtitles=True, subtitle_langs=["all"], subtitle_format="vtt")
    target.download_dir.mkdir(parents=True)
    original = target.download_dir / (STEM + ".ZH.vtt")
    original.write_bytes(b"original")
    stamp = original.stat().st_mtime_ns
    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=local_ydl)
    result = engine.sync_target(target, full=True)
    assert result.downloaded == 1 and not result.failed
    assert original.read_bytes() == b"original" and original.stat().st_mtime_ns == stamp
    assert set(target.download_dir.iterdir()) == {original, target.download_dir / (STEM + ".en.vtt")}


@pytest.mark.parametrize("conflict", [True, False])
def test_repair_configured_temp_video(tmp_path, local_ydl, conflict):
    temp = tmp_path / "scratch"
    temp.mkdir()
    target = replace(target_for(tmp_path, write_video=True), temp_dir=temp)
    video = temp / (STEM + ".mp4")
    video.touch()
    if conflict:
        video.with_suffix(".info.json").write_bytes(b'{"id":"BVother"}')
    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=local_ydl)
    result = engine.sync_target(target, full=True)
    if conflict:
        assert result.failed == 1 and video.read_bytes() == b""
    else:
        assert result.downloaded == 1, result.errors
        assert not video.exists()
        assert (target.download_dir / video.name).stat().st_size


@pytest.mark.parametrize("audio_only", [False, True])
def test_no_progress_preserves_media_while_adding_sidecars(tmp_path, local_ydl, sample_files, audio_only):
    target = target_for(tmp_path, write_audio=audio_only, write_video=not audio_only,
                        write_info_json=True, write_subtitles=True, subtitle_langs=["zh"])
    target.download_dir.mkdir(parents=True)
    media = target.download_dir / (STEM + (".m4a" if audio_only else ".mp4"))
    media.write_bytes(sample_files[int(audio_only)].read_bytes())
    stamp = media.read_bytes(), media.stat().st_mtime_ns
    state = StateStore(target.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    result = engine.sync_target(target)
    assert result.downloaded == 1 and not result.failed, result.errors
    assert (media.read_bytes(), media.stat().st_mtime_ns) == stamp
    assert media.with_suffix(".zh.srt").stat().st_size
    assert b"__biliyt_saved_media" not in media.with_suffix(".info.json").read_bytes()
    assert state.read_archive_video_ids(target.id) == {"BVdemo"}
    assert engine.sync_target(target).already_archived == 1


def test_nonempty_temporary_subtitle_is_not_a_finished_output(tmp_path, local_ydl):
    temp = tmp_path / "scratch"
    temp.mkdir()
    target = replace(target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh"],
                                subtitle_format="vtt"), temp_dir=temp)
    source = temp / (STEM + ".zh.srt")
    source.write_bytes(b"original")
    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=local_ydl)
    assert engine.sync_target(target, full=True).failed == 1
    assert source.read_bytes() == b"original"
    assert not list(target.download_dir.iterdir())


@pytest.mark.parametrize("location", ["temp", "outside", "directory"])
def test_whole_video_checks_part_id_and_temp_root(tmp_path, local_ydl, location):
    target = replace(target_for(tmp_path, write_video=True), temp_dir=tmp_path / "scratch")
    opts = build_download_opts(target, archive_path=None)
    if location == "outside":
        opts["paths"]["temp"] = str(tmp_path / "outside")
    info = {"id": "BVdemo_p1", "title": "demo", "upload_date": "20260101", "ext": "mp4"}
    with local_ydl(opts) as ydl:
        pp = ProtectOutputsPP(target, "BVdemo")
        ydl.add_post_processor(pp, when="video")
        path = (tmp_path / ("outside" if location == "outside" else "scratch")) / "2026-01-01 - demo [BVdemo_p1].mp4"
        path.parent.mkdir()
        if location == "directory":
            path.mkdir()
        else:
            path.touch()
        if location == "temp":
            pp.run(info)
            assert not path.exists()
        else:
            with pytest.raises(RuntimeError):
                pp.run(info)
            assert path.exists()
