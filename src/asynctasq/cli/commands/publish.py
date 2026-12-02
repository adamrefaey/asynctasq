"""Publish command implementation."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

logger = logging.getLogger(__name__)
_ENV_TEMPLATE = Path(__file__).resolve().parents[2] / ".env.example"


async def run_publish(args: argparse.Namespace, config: object | None = None) -> None:
    """Publish .env.example file to the consumer project root.

    Args:
        args: Parsed command-line arguments
        config: Configuration object (unused for publish command)
    """
    target_dir = Path(args.output_dir or Path.cwd())
    target_file = target_dir / ".env.example"

    if not _ENV_TEMPLATE.is_file():
        message = f".env.example file not found at: {_ENV_TEMPLATE}"
        logger.error(message)
        raise FileNotFoundError(message)

    # Create target directory if it doesn't exist
    target_dir.mkdir(parents=True, exist_ok=True)

    try:
        with TemporaryDirectory(dir=target_dir) as staging_dir:
            staged_file = Path(staging_dir) / ".env.example"
            shutil.copy2(_ENV_TEMPLATE, staged_file)
            if args.force:
                staged_file.replace(target_file)
            else:
                target_file.hardlink_to(staged_file)
        logger.info(f"Successfully published .env.example to: {target_file}")
        print(f"✓ Published .env.example to: {target_file}")
        print("\nNext steps:")
        print("  1. Copy .env.example to .env")
        print("  2. Update the values in .env with your configuration")
    except FileExistsError as e:
        message = f".env.example already exists at: {target_file}. Use --force to overwrite."
        logger.error(message)
        raise FileExistsError(message) from e
    except OSError as e:
        logger.error(f"Failed to copy .env.example: {e}")
        raise
