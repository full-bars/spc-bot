# v5.51.0: SPC Day 4-8 Twice-Daily & Warning/Image Reliability

> [!NOTE]
> These are upcoming release notes. No version tag or GitHub release exists yet. The version number is proposed, not approved.

This release updates the SPC Day 4-8 source for the twice-daily SWOD48 issuances. It also improves warning delivery, cancellation handling, image validation, outlook-cache pruning, Gemini model fallback and hodograph wind profiles.

🌤️ **Features & Capabilities**
- **SPC Day 4-8 source moved. Twice-daily issuances are supported.** SWOD48 moved from `/products/exper/day4-8/` to `/products/outlook/`. The aggregate graphic is `day48prob.gif`. The latest text page is `day48otlk.html`. SPC issues Day 4-8 at `0900 UTC` (daylight saving time), `1000 UTC` (standard time) and `2130 UTC` (daily). The 30-minute `auto_post_spc48` poll and content-hash deduplication catch both issuances. No duplicate posts occur.

> [!IMPORTANT]
> SPC moved SWOD48 to `/products/outlook/`. Older builds read the previous path and miss the new issuances.
- **The Gemini fallback model is configurable.** `GEMINI_MODEL` sets the first model. `GEMINI_FALLBACK_MODEL` sets a second model. The bot tries the second model when the first returns no usable result. Each model has its own circuit-breaker scope.

> [!TIP]
> `GEMINI_FALLBACK_MODEL` is empty by default. Nothing changes until it is set.

🌪️ **Hodographs**
- **Wind profiles and storm motion are improved.** Repeated wind-profile heights are handled. Equal heights keep a stable order. Surface-based storm motion availability is fixed.

☔ **Fixes & Patches**
- **Truncated PNG and JPEG images are rejected.** Partial outlook PNGs (for example, 16 KiB files from SPC) passed validation before, because only GIF `0x3B` trailers were checked. HTTP `ETag` and `Last-Modified` validators were also cached before validation. Python (`is_placeholder_image`) and Rust (`validate_image_cache_batch`) now check the PNG `IEND` trailer and the JPEG `0xFFD9` marker. Validators are stored only after validation passes. Partial files are retried on the next poll.
- **A failed send no longer silences a warning.** The product claim is released when no message returns. The claim is kept when the message was sent but later bookkeeping failed.
- **A failed update no longer hides a live warning from its cancellation.** A failed update releases only the product claim. The warning stays active until its end state arrives.
- **Cancellation handling is safer.** Each cancellation is claimed once. Failed sends are retried on later polls. `CAN`, `EXP` and disappeared warnings cannot double-post. Each warning has its own retry budget. Discord outages and unavailable guilds stay retryable. Cases that can never post are concluded.
- **Cancellation retries are bounded.** The limit is 30 attempts (about 15 minutes at 30 s polling). After that, the bot logs an error and the original warning stays visible. A warning that reappears gets a new budget.

> [!IMPORTANT]
> The old budget was 5 attempts (about 2.5 minutes). The new budget is 30 attempts, so a retried cancellation can take up to 15 minutes to give up.
- **Canadian products no longer waste retries on images that cannot exist.** IEM cannot plot these offices, so they are skipped. HTTP 400 is final. HTTP 404 stays retryable, because the map can still be in generation. Warning text is not delayed by image generation.
- **The outlook version cache is pruned daily.** `cache/outlook_versions` is pruned at 48 hours. The newest version of each product is always kept. The scan runs off the event loop and continues after per-file errors.

☁️ **Chores & Maintenance**
- Dependencies updated: `pyo3` 0.30.1, `rstar` 0.14.0, `rustls` 0.23.46, `pydantic` >=2.14.3, `aiohttp` 3.14.5, `pytz` 2026.6, `tenacity` >=9.2.1, `pytest` >=9.2.0, `pytest-asyncio` >=1.4.1.post1, `fakeredis[lua]` >=2.41.0, `mypy` >=2.4.1, `ruff` >=0.17.7, `sounderpy` >=3.3.0, cargo minor/patch group, and the `python:3.13-slim-trixie` digest.
- CI: ARM64 Docker builds now use the GitHub-hosted `ubuntu-24.04-arm` runner instead of the self-hosted runner.
- CI: Dependabot keeps the Python base image on 3.13 and accepts digest and patch updates only.
- Docs updated: SPC Day 4-8 schedule, source and archive; contributor auto-posting notes; Gemini environment examples; `CHANGELOG.md`.

--------

## What's Changed

• **Reject truncated PNG/JPEG images and defer validator caching** by @full-bars in https://github.com/full-bars/spc-bot/commit/bf78e9b
• **SPC Day 4-8 twice-daily updates** by @full-bars in https://github.com/full-bars/spc-bot/pull/732
• **Release unsent warning claims, skip unplottable images, prune outlook versions** by @full-bars in https://github.com/full-bars/spc-bot/pull/710
• **Configure Gemini model and fall through to a second one** by @full-bars in https://github.com/full-bars/spc-bot/pull/711
• **Prevent duplicate warning cancellations** by @full-bars in https://github.com/full-bars/spc-bot/pull/712
• **Give retried cancellations a realistic budget** by @full-bars in https://github.com/full-bars/spc-bot/pull/714
• **Hodograph wind profile and storm motion improvements** by @full-bars in https://github.com/full-bars/spc-bot/commit/ddd3249
• **Use GitHub-hosted ARM64 runner** by @full-bars in https://github.com/full-bars/spc-bot/pull/733
• **pyo3, rstar, pydantic, pytest, pytest-asyncio updates** by @full-bars in https://github.com/full-bars/spc-bot/pull/722
• **Dependency updates (python group, tenacity, fakeredis, mypy, cargo, rustls, python image, ruff, pytest-asyncio, pydantic, sounderpy)** by @app/dependabot in https://github.com/full-bars/spc-bot/pull/703, #705, #706, #707, #708, #713, #715, #721, #723, #724, #725, #727, #728, #729, #730, #731, #734, #735, #736

**Full Changelog**: https://github.com/full-bars/spc-bot/compare/v5.50.2...HEAD
