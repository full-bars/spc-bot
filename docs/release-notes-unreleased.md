# v5.52.0: Rust Weather Wire, New Debris Score & Sounding Reliability

This release makes the Rust NWWS-OI client work and makes it the default. It rebuilds the experimental debris score on `/radar`, fixes sounding plots and auto-posting, and closes several gaps in warning delivery.

> [!IMPORTANT]
> After you pull, run `pip install -r requirements.txt`, rebuild the Rust extension (`pip install .`) and rebuild the radar renderer (`cargo build --release -p radar_gif`). The bot now warns at startup when installed packages are behind.

📡 **Weather Wire**
- **The Rust client receives products.** A malformed element from one room member ended the connection on every join. In a test on a live server, the old client received nothing and the fixed client received 61 products in about a minute.
- **One client runs at a time.** Rust is the default. Python takes over after 3 minutes of silence and stops when Rust recovers. `/status` shows which one is delivering.

🌪️ **Radar**
- **The PTDS debris score is rebuilt.** It looks for debris first and then needs a velocity couplet at the same place. It shows the location and the measured values. It is an index from 0 to 100, not a probability.

> [!WARNING]
> PTDS is experimental. A low score does not rule out a tornado. Follow National Weather Service warnings.

🎈 **Soundings**
- **Plots work again.** Aircraft soundings that stop below about 6 km crashed the plot. With SounderPy 3.3, every plot would have failed.
- **Automatic soundings are no longer lost.** A sounding counts as posted only after Discord accepts it.
- **No more bursts of old soundings** when a watch or a risk area appears.
- **More complete data.** IEM profiles keep all temperature levels, and the AI analysis gets STP, SCP, DCAPE, ECAPE, LFC and the effective inflow layer.
- **Better placement.** Watch soundings are chosen around the whole watch.
- **`/sounding` works in areas with many airports**, and one crashed plot no longer stops all plots.

☔ **Warnings & Delivery**
- **Missing channel permissions are visible** in `/displaysetup` and `/status`, with an alert.
- **Warning follow-ups, partial cancellations and subscriber alerts are delivered.**
- **Tropical products from NWWS reach the tracker.**
- **Tornado watches are no longer labelled severe thunderstorm.**
- **Environment Canada statements are readable.**

☁️ **Chores & Maintenance**
- The Docker image no longer carries a vulnerable vendored `msgpack` (CVE-2026-114613). This was prepared as 5.51.1 and ships here.
- CI: a slow VirusTotal analysis no longer stops the tests. A real detection still fails the build.
- Proxy credentials are masked in logs.
- `CHANGELOG.md` lists every change.

--------

## What's Changed

• **Upgrade pip in the runtime stage to clear the vendored msgpack CVE** by @full-bars in https://github.com/full-bars/spc-bot/commit/33315f1
• **Show and alert on posting permissions; keep alerts and dedup working** by @full-bars in https://github.com/full-bars/spc-bot/commit/b5f6d4c
• **Deliver warning revisions, partial cancellations and subscriber alerts** by @full-bars in https://github.com/full-bars/spc-bot/commit/b81bb4d
• **Tropical routing, watch type, event matching, IEM alert and log redaction** by @full-bars in https://github.com/full-bars/spc-bot/commit/5120627
• **Readable Environment Canada bulletins** by @full-bars in https://github.com/full-bars/spc-bot/commit/3ee9e9d
• **Radar velocity cut, sounding layer maths, parser crash and feed status** by @full-bars in https://github.com/full-bars/spc-bot/commit/8836c81
• **Keep the Rust NWWS feed connected; Python only as a fallback** by @full-bars in https://github.com/full-bars/spc-bot/commit/971ebfe
• **Rebuild the PTDS debris score** by @full-bars in https://github.com/full-bars/spc-bot/commit/747b29c
• **Give PTDS its own embed field** by @full-bars in https://github.com/full-bars/spc-bot/commit/703bb53
• **Plot shallow profiles and work with SounderPy 3.3** by @full-bars in https://github.com/full-bars/spc-bot/commit/b9969b0
• **Replace dead and stuck plot workers** by @full-bars in https://github.com/full-bars/spc-bot/commit/82ab998
• **Keep full profiles and compute all AI parameters** by @full-bars in https://github.com/full-bars/spc-bot/commit/f95a24c
• **Do not cache failed availability checks** by @full-bars in https://github.com/full-bars/spc-bot/commit/cb63b59
• **Find the watch centre from every office's counties** by @full-bars in https://github.com/full-bars/spc-bot/commit/2de9739
• **Bound the aircraft search and use the newest profiles** by @full-bars in https://github.com/full-bars/spc-bot/commit/403dee4
• **Fit all buttons and report failed plots** by @full-bars in https://github.com/full-bars/spc-bot/commit/ecc3795
• **Save a sounding as posted only after it was sent** by @full-bars in https://github.com/full-bars/spc-bot/commit/677f618
• **Compute hodograph parameters off the event loop** by @full-bars in https://github.com/full-bars/spc-bot/commit/d32bcd6
• **Run VirusTotal after the tests and tolerate a slow analysis** by @full-bars in https://github.com/full-bars/spc-bot/commit/a45b94f

**Full Changelog**: https://github.com/full-bars/spc-bot/compare/v5.51.0...v5.52.0
