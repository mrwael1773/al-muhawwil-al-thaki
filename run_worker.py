"""Worker entry point that enables file quality checks before handlers run."""
import asyncio

import bot
from quality import install_quality_guards

install_quality_guards(bot)

from worker import run_worker


if __name__ == "__main__":
    asyncio.run(run_worker())
