# Advanced Trail Braking 0.3.6.3o

The Mini HUD displays the current corner name based on validated car position,
including corners driven without braking. The name updates independently of
braking feedback, scoring and the R history. Old braking feedback cannot replace
the current location name. No name is shown between defined corner regions or
when live position is unavailable. Existing track metadata and fastlane setup
are required, as before.

Close the previous version and run the new EXE. Existing track settings and
collected R/line history stay in the same LocalAppData folders. Python is included.

Verified with 329 offline tests (327 passed, 2 skipped), and a frozen executable
self-test covering demo/live startup, independent corner labels and R JSON storage.
Live driving in ACC has not been tested in this environment.
