from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations


class Migration(migrations.Migration):
    """为 PublishedSearchChunk.normalized_text 并发创建 pg_trgm GIN 索引（零停机锁）。

    0001_initial 已启用 TrigramExtension()，此处不重复声明扩展。
    """

    atomic = False

    dependencies = [
        ("discovery", "0003_publishedsearchauthor"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="publishedsearchchunk",
            index=GinIndex(
                fields=["normalized_text"],
                opclasses=["gin_trgm_ops"],
                name="disc_chunk_norm_trgm_gin",
            ),
        ),
    ]
