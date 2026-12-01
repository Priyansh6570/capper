"""Publishing chapters the user approved to merge (Telegram's merge card): merge them, add the intro and outro, and
queue the video on the project's YouTube channel for approval."""
from __future__ import annotations

import threading

import projects
from publishing import enqueue, telegram
from publishing.labels import chapter_label
from services.common import Refused
from services.merging import merge_videos


def publish_in_background(slug: str, numbers: list[int]) -> None:
    threading.Thread(target=publish, args=(slug, numbers), daemon=True).start()


def publish(slug: str, numbers: list[int]) -> None:
    name, label = projects.load(slug)["name"], chapter_label(numbers)
    try:
        if not projects.load(slug)["settings"]["youtube"]["channel"]:
            raise Refused("the project has no YouTube channel")
        merged = merge_videos(slug, numbers, intro_outro=True)
        enqueue.full_video(slug, merged)
    except (Refused, RuntimeError) as e:
        telegram.notify(f"{name}: chapters {label} were not queued for YouTube - {e}.")
