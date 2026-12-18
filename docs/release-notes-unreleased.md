# v5.51.0: SPC Day 4-8 Twice-Daily & Warning/Image Reliability

**Status:** upcoming release notes; no version tag or GitHub release has been cut. **Version number is proposed, not approved.**

This release updates SPC Day 4-8 sourcing for the December 1, 2026 SPC change to twice-daily SWOD48 issuances and hardens warning delivery/cancellation, warning-image handling, truncated PNG/JPEG detection, outlook-cache pruning, and Gemini model fallback.

🌤️ **Features & Capabilities**
- **SPC Day 4-8 source moved and twice-daily issuances are supported.** SWOD48 moved from `/products/exper/day4-8/` to `/products/outlook/`; aggregate graphic `day48prob.gif`; latest text page `day48otlk.html`. SPC issues Day 4-8 at `0900 UTC` during daylight saving time, `1000 UTC` during standard time, and `2130 UTC` daily. The `auto_post_spc48` 30-minute poll plus content-hash deduplication catches both issuances without duplicate posts.
- **Gemini fallback model is configurable.** `GEMINI_MODEL` names the first Gemini model; `GEMINI_FALLBACK_MODEL` names a second model tried if the first returns no usable result. Each model has its own circuit-breaker scope.

🌪️ **Hodographs**
- **Improved hodograph wind profiles and storm motion.** Repeated wind-profile heights are handled with stable ordering for equal heights, and surface-based storm motion availability is fixed.

☔ **Fixes & Patches**
- **Truncated PNG and JPEG images are rejected instead of posted.** Mid-write outlook PNGs (such as 16 KiB partial files from SPC) previously passed validation because only GIF `0x3B` trailers were checked, and HTTP `ETag`/`Last-Modified` validators were cached before validation ran. Both Python (`is_placeholder_image`) and Rust (`validate_image_cache_batch`) now verify the PNG `IEND` trailer and JPEG `0xFFD9` EOI marker, and validators are only stored after validation succeeds so partial files are retried on the next poll.
- **A failed send no longer silences a warning.** Product claims are released whenever no message is returned, while claims are kept when the message was sent but later bookkeeping failed.
- **Failed updates no longer hide a live warning from cancellation.** Failed update sends release only the product claim; the warning stays active until terminal processing.
- **Cancellation handling is safer.** A cancellation is claimed once, retried across later polls when sending fails, `CAN`/`EXP` and disappeared warnings cannot double-post, per-warning retry budgets are independent, Discord outage/unavailable-guild cases remain retryable, and permanently unpostable cases are concluded.
- **Cancellation retries are bounded.** Failed cancellation sends retry up to 30 attempts (~15 minutes at 30s polling), then give up loudly while leaving the original warning visible. A warning that reappears gets a fresh budget.
- **Canadian products no longer spend retry budget on unplottable images.** IEM-cannot-plot offices are skipped; permanent HTTP 400 is final; HTTP 404 remains retryable for not-yet-generated maps. Warning text is not delayed by image generation.
- **Outlook version cache is pruned daily.** `cache/outlook_versions` prunes at 48 hours, keeps newest versions, scans off-loop, and continues after per-file errors.

☁️ **Chores & Maintenance**
- Dependencies updated: `pyo3` 0.30.1, `rstar` 0.14.0, `rustls` 0.23.46, `pydantic` >=2.14.3, `aiohttp` 3.14.5, `pytz` 2026.6, `tenacity` >=9.2.1, `pytest` >=9.2.0, `pytest-asyncio` >=1.4.1.post1, `fakeredis[lua]` >=2.41.0, `mypy` >=2.4.1, `ruff` >=0.17.7, `sounderpy` >=3.3.0, cargo minor/patch group, `python:3.13-slim-trixie` digest refreshed. Dev dependency floors updated for `ruff`, `mypy`, `fakeredis`, `pytest`, `pytest-asyncio`, `pydantic`, `pytz`, `tenacity`.
- CI: ARM64 docker builds moved from the self-hosted runner to GitHub-hosted `ubuntu-24.04-arm`.\n- CI Dependabot keeps Python base image on 3.13; accepts digest/patch updates only.
- Docs updated: SPC Day 4-8 schedule/source/archive, contributor auto-posting notes, Gemini environment examples, `CHANGELOG.md`.

--------

## What's Changed

• **Reject truncated PNG/JPEG images and defer validator caching** by @full-bars in https://github.com/full-bars/spc-bot/commit/bf78e9b
• **SPC Day 4-8 twice-daily updates** by @full-bars in https://github.com/full-bars/spc-bot/pull/732
• **Release unsent warning claims, skip unplottable images, prune outlook versions** by @full-bars in https://github.com/full-bars/spc-bot/pull/710
• **Configure Gemini model and fall through to a second one** by @full-bars in https://github.com/full-bars/spc-bot/pull/711
• **Prevent duplicate warning cancellations** by @full-bars in https://github.com/full-bars/spc-bot/pull/712
• **Give retried cancellations a realistic budget** by @full-bars in https://github.com/full-bars/spc-bot/pull/714
• **Python minor/patch dependency updates** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/703
• **Tenacity requirement update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/705
• **fakeredis requirement update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/706
• **mypy requirement update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/707
• **Cargo minor/patch updates** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/708
• **Rustls update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/713
• **Python 3.13 slim image digest update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/715
• **Ruff requirement update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/721
• **pyo3, rstar, pydantic, pytest, pytest-asyncio updates** by @full-bars in https://github.com/full-bars/spc-bot/pull/722
• **Ruff requirement update** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/723
• **Hodograph wind profile and storm motion improvements** by @full-bars in https://github.com/full-bars/spc-bot/commit/ddd3249
• **Use GitHub-hosted ARM64 runner** by @full-bars in https://github.com/full-bars/spc-bot/pull/733
• **Dependabot updates: pytest-asyncio, pydantic, ruff, sounderpy, python digest, cargo group, fakeredis** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/724 #725 #727 #728 #729 #730 #731 #734 #735 #736

**Full Changelog**: https://github.com/full-bars/spc-bot/compare/v5.50.2...HEAD
