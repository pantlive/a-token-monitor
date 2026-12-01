"""本地提问索引：把各 agent 的历史提问脱敏后写入 prompts.sqlite3。"""

from .indexer import PromptIndexer
from .search import (
    content_disabled_payload,
    indexer_unavailable_payload,
    search_prompts,
)

__all__ = [
    "PromptIndexer",
    "content_disabled_payload",
    "indexer_unavailable_payload",
    "search_prompts",
]
