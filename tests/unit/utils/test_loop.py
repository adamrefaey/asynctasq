"""Tests for asynctasq.utils.loop module."""

import asyncio
from contextlib import closing
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from asynctasq.utils import loop as loop_utils
from asynctasq.utils.loop import _cleanup_asynctasq, run


class TestCleanupAsyncTasq:
    """Test _cleanup_asynctasq function."""

    @pytest.mark.asyncio
    async def test_cleanup_successful(self):
        """Test successful cleanup of AsyncTasQ resources."""
        with patch("asynctasq.core.dispatcher.cleanup", new_callable=AsyncMock) as mock_cleanup:
            await _cleanup_asynctasq()
            mock_cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleanup_timeout_error(self):
        """Test cleanup with timeout error."""
        with patch("asynctasq.core.dispatcher.cleanup", side_effect=TimeoutError()):
            with patch("asynctasq.utils.loop.logger") as mock_logger:
                await _cleanup_asynctasq()
                mock_logger.warning.assert_called_once_with("AsyncTasQ cleanup timed out")

    @pytest.mark.asyncio
    async def test_cleanup_dispatcher_exception(self):
        """Test cleanup with dispatcher exception."""
        with patch("asynctasq.core.dispatcher.cleanup", side_effect=Exception("Test error")):
            # Should not raise
            await _cleanup_asynctasq()

    @pytest.mark.asyncio
    async def test_cleanup_sqlalchemy_engine(self):
        """Test cleanup of SQLAlchemy engine."""
        mock_engine = AsyncMock()
        mock_config = MagicMock()
        mock_config.sqlalchemy_engine = mock_engine

        with patch("asynctasq.config.Config.get", return_value=mock_config):
            # Patch isinstance specifically for the _cleanup_asynctasq function
            with patch("asynctasq.utils.loop.isinstance", return_value=True):
                await _cleanup_asynctasq()
                mock_engine.dispose.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleanup_sqlalchemy_engine_exception(self):
        """Test cleanup of SQLAlchemy engine with exception."""
        mock_engine = AsyncMock()
        mock_engine.dispose.side_effect = Exception("Dispose error")
        mock_config = MagicMock()
        mock_config.sqlalchemy_engine = mock_engine

        with patch("asynctasq.config.Config.get", return_value=mock_config):
            with patch("asynctasq.utils.loop.isinstance", return_value=True):
                # Should not raise
                await _cleanup_asynctasq()

    @pytest.mark.asyncio
    async def test_cleanup_sqlalchemy_no_engine(self):
        """Test cleanup when no SQLAlchemy engine is configured."""
        mock_config = MagicMock()
        mock_config.sqlalchemy_engine = None

        with patch("asynctasq.config.Config.get", return_value=mock_config):
            await _cleanup_asynctasq()

    @pytest.mark.asyncio
    async def test_cleanup_sqlalchemy_import_error(self):
        """Test cleanup with SQLAlchemy import error."""
        with patch("asynctasq.config.Config.get", side_effect=ImportError()):
            await _cleanup_asynctasq()

    @pytest.mark.asyncio
    async def test_cleanup_sqlalchemy_config_exception(self):
        """Test cleanup with config exception."""
        with patch("asynctasq.config.Config.get", side_effect=Exception("Config error")):
            await _cleanup_asynctasq()


class TestRunFunction:
    @pytest.mark.parametrize(
        ("platform", "accelerator"), [("linux", "uvloop"), ("win32", "winloop")]
    )
    def test_run_uses_the_platform_accelerator(self, monkeypatch, platform, accelerator):
        factory = Mock(side_effect=asyncio.new_event_loop)
        monkeypatch.setattr(loop_utils, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setitem(sys.modules, accelerator, SimpleNamespace(new_event_loop=factory))

        async def current_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        assert run(current_loop()).is_closed()
        factory.assert_called_once_with()

    def test_run_uses_asyncio_when_the_accelerator_is_absent(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "uvloop", None)
        monkeypatch.setitem(sys.modules, "winloop", None)

        async def current_loop() -> asyncio.AbstractEventLoop:
            return asyncio.get_running_loop()

        loop = run(current_loop())
        assert type(loop).__module__.startswith("asyncio.")
        assert loop.is_closed()

    def test_run_surfaces_a_broken_accelerator_installation(self, monkeypatch):
        error = ModuleNotFoundError("accelerator dependency is missing", name="dependency")
        monkeypatch.setattr(loop_utils, "import_module", Mock(side_effect=error))

        with closing(asyncio.sleep(0)) as coro:
            with pytest.raises(ModuleNotFoundError, match="accelerator dependency is missing"):
                run(coro)

    @pytest.mark.asyncio
    async def test_run_rejects_an_already_running_loop(self):
        with closing(asyncio.sleep(0)) as coro:
            with pytest.raises(RuntimeError, match="cannot be called from a running event loop"):
                run(coro)

    def test_run_preserves_application_import_error_and_cleans_up(self, monkeypatch):
        cleanup = AsyncMock()
        monkeypatch.setattr(loop_utils, "_cleanup_asynctasq", cleanup)

        async def task() -> None:
            raise ImportError("application import failed")

        with pytest.raises(ImportError, match="application import failed"):
            run(task())
        cleanup.assert_awaited_once_with()

    def test_run_preserves_the_result_if_cleanup_fails(self, monkeypatch):
        cleanup = AsyncMock(side_effect=RuntimeError("cleanup failed"))
        monkeypatch.setattr(loop_utils, "_cleanup_asynctasq", cleanup)

        assert run(asyncio.sleep(0, result="success")) == "success"
        cleanup.assert_awaited_once_with()
