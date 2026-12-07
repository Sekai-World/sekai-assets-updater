"""CDN stream selection for Nuverse regions.

Nuverse CDNs key their asset streams by an ``appVersion`` path component, but
publish a stream only at ``X.Y.0`` app releases (for example only ``6.4.0``
while the live app reports ``6.4.1``). Every stream restarts its own ``assetver``
counter, so the wrong stream silently serves frozen or stale metadata.
"""

from typing import Any, Mapping

CDN_APP_VERSION_KEY = "cdnAppVersion"


def parse_version(version: str) -> tuple[int, ...] | None:
    parts = version.strip().split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def stream_candidates(app_version: str) -> list[str]:
    """Return CDN stream versions that may serve ``app_version``, newest first.

    Streams are published only at ``X.Y.0`` boundaries and clients keep using
    the boundary stream across patch releases, so the patch level is ignored:
    the ``X.Y.0`` of the live minor comes first, then ``X.Y.0`` of each earlier
    minor. Anything that is not a plain ``X.Y.Z`` version is used verbatim.
    """
    version = app_version.strip()
    parsed = parse_version(version)
    if parsed is None or len(parsed) != 3:
        return [version]
    major, minor, _patch = parsed
    return [f"{major}.{level}.0" for level in range(minor, -1, -1)]


def get_cdn_app_version(config: Any, game_version_json: Mapping[str, Any]) -> str | None:
    """Return the ``appVersion`` URL value: pin, resolved stream, or live version."""
    return (
        getattr(config, "APP_VERSION_OVERRIDE", None)
        or game_version_json.get(CDN_APP_VERSION_KEY)
        or game_version_json.get("appVersion")
    )


def ensure_stream_not_older(previous: str | None, resolved: str) -> None:
    """Refuse to move to an older stream than the one processed last run.

    A newer stream that transiently answers 404 would otherwise fall back to a
    frozen older stream, whose stale checksums look like changed bundles.
    """
    if not previous:
        return
    previous_key, resolved_key = parse_version(previous), parse_version(resolved)
    if previous_key is not None and resolved_key is not None and resolved_key < previous_key:
        raise RuntimeError(
            f"Resolved CDN stream {resolved} is older than the previously processed "
            f"stream {previous}; refusing to downgrade. Set APP_VERSION_OVERRIDE to "
            "pin an older stream deliberately."
        )
