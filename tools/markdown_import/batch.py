"""桌面导入的逐篇结果，不依赖界面或 HTTP 客户端。"""

from dataclasses import dataclass, field
from enum import Enum
import os
from pathlib import Path


class ImportState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


def normalize_source_path(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


@dataclass
class BatchItemResult:
    source_path: str
    display_name: str
    state: ImportState = ImportState.PENDING
    stage: str = ""
    idempotency_key: str = ""
    input_digest: str = ""
    job_id: str = ""
    page_id: int | None = None
    revision_id: int | None = None
    draft_url: str = ""
    preview_only: bool = False
    error_code: str = ""
    safe_reason: str = ""
    safe_hint: str = ""
    retryable: bool = False
    frozen_edits: dict | None = field(default=None, repr=False)
    frozen_options: dict = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.source_path = normalize_source_path(self.source_path)


class ImportBatch:
    def __init__(self, items=()) -> None:
        self.items: list[BatchItemResult] = []
        self._index: dict[str, int] = {}
        for item in items:
            self.update_result(item)

    def get(self, source_path: str | Path) -> BatchItemResult | None:
        index = self._index.get(normalize_source_path(source_path))
        return self.items[index] if index is not None else None

    def update_result(self, result: BatchItemResult) -> BatchItemResult:
        result.source_path = normalize_source_path(result.source_path)
        index = self._index.get(result.source_path)
        if index is None:
            self._index[result.source_path] = len(self.items)
            self.items.append(result)
        else:
            self.items[index] = result
        return result

    def summary(self) -> dict[str, int]:
        counts = {state.value: 0 for state in ImportState}
        retryable_failed = 0
        for item in self.items:
            counts[item.state] += 1
            retryable_failed += item.state == ImportState.FAILED and item.retryable
        return {"total": len(self.items), **counts, "retryable_failed": retryable_failed}

    def retry_targets(self) -> list[BatchItemResult]:
        return [it for it in self.items if it.state == ImportState.FAILED and it.retryable]

    def unknown_targets(self) -> list[BatchItemResult]:
        return [it for it in self.items if it.state == ImportState.UNKNOWN]
