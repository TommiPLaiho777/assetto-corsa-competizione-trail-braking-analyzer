# Advanced Trail Braking v0.3.6.3p for Windows x64

Download **AdvancedTrailBraking-v0.3.6.3p-Windows-x64.exe**, close the previous version and double-click the new file. Python is bundled. The app waits for ACC in live mode. Use `--demo` for offline practice with synthetic data.

## Changes since v0.3.6.3o

- **Corner exits.** The dashboard now reports how you add throttle while unwinding the wheel. The new 1–5 score flags throttle lifts, extra steering lock and limited steering release. Open **Stint diagnostics → Exit coordination** to review individual events and the stint average. This experimental score is separate from the existing corner index and its E bar. A smooth exit can still be slow.
- **Repeatability.** The stint summary now displays the actual number of scored R events and their mean. The previous window always displayed “NOT SCORED”, even when the HUD had an R result.
- **Corner names and Line Coach.** The old RaceIQ links returned HTTP 404. The default source now points to a fixed revision with verified COTA and Nürburgring 24h files. Both older official URLs migrate automatically. Custom mirrors are preserved.
- **Offline track import.** In the track selector, check the tracks you want, choose **Import from previous version** and select the old program folder containing `data`. This fills missing track metadata. Keep the matching ACC `fastlane.ai` files available for position validation.

The independent current-corner label from 3o and its downshift-aware pedal warnings remain in place. If you are upgrading from 3l, brief pedal overlaps are recorded separately from sustained warnings. R can also compare braking by lap position while named corners are unavailable.

## Reading the results

The exit calculation uses up to 2.6 seconds after brake release. Short observations, a new brake input, direction changes or unclear acceleration can leave the score blank. Earlier log entries stay unscored for this metric. Existing line and braking history remains under `%LOCALAPPDATA%\AdvancedTrailBraking\PermanentHistory`.

## Verification

The Windows test run passed 334 tests and skipped two checks requiring external files. The packaged executable passed its offline self-test for demo and live-mode startup, independent corner labels, exit logging and chart display, and repeatability storage. Live driving with this particular executable still needs confirmation. The executable is unsigned.
