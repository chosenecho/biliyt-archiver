"""Repair CLI contracts exercised offline with real saved manifests."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from biliyt.artifacts import Artifact, ArtifactManifest, ArtifactStore
from biliyt.cli import app
from biliyt.config import AppConfig, resolve_target


@pytest.mark.parametrize("only,expected", [(None, 2), ("index", 0)])
def test_repair_reports_tasks_without_counting_them_as_downloads(tmp_path: Path, only: str | None, expected: int) -> None:
    data = {"paths": {"download_dir": str(tmp_path / "downloads"), "state_dir": str(tmp_path / "state")},
            "targets": [{"id": "creator", "source": "946974"}]}
    config = tmp_path / "config.yaml"
    config.write_text(json.dumps(data), encoding="utf-8")
    cfg = AppConfig.model_validate(data)
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    store = ArtifactStore(target.download_dir, target.id)
    metadata = store.root / "sample.info.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps({"id": "BVsample", "title": "Sample"}), encoding="utf-8")
    store.save(ArtifactManifest(target.id, "video", "BVsample", artifacts=[
        Artifact("metadata", "complete", "sample.info.json"), Artifact("media", "pending")],
        context={"metadata_path": "sample.info.json"}))
    args = ["repair", "--config", str(config), "--apply"]
    if only:
        args += ["--only", only]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == expected, result.output
    assert "媒体文件缺失" in result.output
    report = json.loads((target.state_dir / "last_run.json").read_text(encoding="utf-8"))["targets"][0]
    assert report["downloaded"] == 0
    assert report["repair_completed"] == 1
    assert report["repair_item_count"] == 1
    assert report["repair_unresolved_count"] == int(only is None)
    assert report["repair_unresolved"][0]["artifact_kind"] == "media"


def test_repair_invalid_limit_returns_configuration_error() -> None:
    result = CliRunner().invoke(app, ["repair", "--limit", "0"])
    assert result.exit_code == 1
