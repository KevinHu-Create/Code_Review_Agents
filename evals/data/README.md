# Shared upstream source

`scrapy.bundle` is the existing complete Scrapy Git archive retained from the
earlier collection, byte-for-byte, not a modified or synthetic target repository.
Upstream: https://github.com/scrapy/scrapy. Upstream licence text remains in its
versioned Git tree; this bundle does not change the source licence.

SHA256: `808fe39b0148403848127b1fe9bfe229bd1bfd47bc669b43a368dcd4b6b8f51e`.

One copy serves both business-window and independent tool evaluations. This
archive contains history later than the questions: **trusted collector only**.
Use `evals/business/windowset.py export` or `annotation-pack` to create a
cutoff-restricted bundle. Never expose this full file to a contender model.

The source bundle and eval code/data are not automatically uploaded by any
command. Offline checks require this file; no live source is silently substituted.
