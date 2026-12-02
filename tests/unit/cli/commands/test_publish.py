"""Test secure publication of the configuration template."""

import argparse
from pathlib import Path
import stat

import pytest

from asynctasq.cli.commands import publish

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_publish_to_current_directory(tmp_path, monkeypatch, capsys, caplog) -> None:
    monkeypatch.chdir(tmp_path)

    with caplog.at_level("INFO"):
        await publish.run_publish(argparse.Namespace(output_dir=None, force=False))

    target = tmp_path / ".env.example"
    assert target.read_bytes() == publish._ENV_TEMPLATE.read_bytes()
    assert "ASYNCTASQ_TASK_MODULES" in target.read_text()
    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(publish._ENV_TEMPLATE.stat().st_mode)
    assert "Successfully published .env.example" in caplog.text
    assert "Copy .env.example to .env" in capsys.readouterr().out


async def test_publish_creates_output_directory(tmp_path: Path) -> None:
    directory = tmp_path / "new-project" / "config"
    await publish.run_publish(
        argparse.Namespace(output_dir=directory, force=False), config=object()
    )
    assert (directory / ".env.example").read_bytes() == publish._ENV_TEMPLATE.read_bytes()


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("target_kind", ["existing", "symlink", "dangling"])
async def test_publish_handles_existing_targets(
    tmp_path: Path, caplog, force: bool, target_kind: str
) -> None:
    target = tmp_path / ".env.example"
    other = tmp_path / "separate-file"
    if target_kind == "existing":
        target.write_text("existing content")
    else:
        if target_kind == "symlink":
            other.write_text("keep this content")
        target.symlink_to(other)
    args = argparse.Namespace(output_dir=tmp_path, force=force)

    if force:
        await publish.run_publish(args)
        assert target.is_file() and not target.is_symlink()
        assert target.read_bytes() == publish._ENV_TEMPLATE.read_bytes()
    else:
        with pytest.raises(FileExistsError, match=".env.example already exists"):
            await publish.run_publish(args)
        assert "Use --force" in caplog.text
        if target_kind == "existing":
            assert target.read_text() == "existing content"
        else:
            assert target.is_symlink()
    if target_kind == "symlink":
        assert other.read_text() == "keep this content"
    else:
        assert not other.exists()


async def test_missing_template_is_reported(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(publish, "_ENV_TEMPLATE", tmp_path / "missing")
    with pytest.raises(FileNotFoundError, match=".env.example file not found"):
        await publish.run_publish(argparse.Namespace(output_dir=tmp_path, force=False))
    assert ".env.example file not found" in caplog.text


async def test_copy_failure_leaves_no_partial_file(tmp_path: Path, monkeypatch, caplog) -> None:
    def fail_copy(source: Path, destination: Path) -> None:
        destination.write_text("partial content")
        raise OSError("simulated copy failure")

    monkeypatch.setattr(publish.shutil, "copy2", fail_copy)
    with pytest.raises(OSError, match="simulated copy failure"):
        await publish.run_publish(argparse.Namespace(output_dir=tmp_path, force=False))
    assert "Failed to copy .env.example" in caplog.text
    assert list(tmp_path.iterdir()) == []
