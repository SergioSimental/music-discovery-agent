"""Music Scout's version, and the names Windows knows it by.

Change VERSION for a release; the build (packaging/build.ps1) reads it from here, so the app, the installer and
the GitHub release always agree. Tag the release v<VERSION> (v1.0.0).
"""
VERSION = "1.0.0"

# Windows groups the app's windows, taskbar button and notifications under this name. The installer gives the
# Start menu shortcut the same one, which is how notifications say "Music Scout" with its icon.
APP_USER_MODEL_ID = "MusicScout.MusicScout"
APP_USER_MODEL_ID_TEST = "MusicScout.MusicScout.Test"

# Where new versions are published (GitHub Releases). The update check only reads this repository's latest
# release, and only opens links into it.
REPO = "SergioSimental/music-discovery-agent"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
