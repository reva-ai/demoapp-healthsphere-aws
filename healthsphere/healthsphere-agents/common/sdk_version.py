"""Report which Reva SDK build is actually running, and whether it is current.

Ported from the SecureBank integration. The installed version is the only thing
that matters at runtime and it is not obvious from the dependency spec:
`reva-ai-authz >= 1.0.1` does NOT upgrade a package that already satisfies it, so
a warm build environment — a reused venv, a cached Docker layer — keeps the old
version and the build still goes green. Our Dockerfile installs dependencies in a
layer keyed on pyproject.toml, which is exactly that situation.

    [reva-sdk] reva-ai-authz 1.0.1 (python 3.13.1)
    [reva-sdk] up to date (latest on PyPI: 1.0.1)

or

    [reva-sdk] OUT OF DATE — running 1.0.1, latest on PyPI is 1.1.0.

This matters more here than in a normal integration: this codebase calls SDK
internals that AGENTS.md does not document as public API
(reva_ai.sdk.ai.auth.pdp_token_validation_sync,
reva_ai.sdk.ai.proxy.revaclient.pdp_token_enrichment), so a version change can
move the ground under it. Knowing which build is loaded is the first question.

Set REVA_SDK_VERSION_CHECK=0 to skip the network call. The local version line is
always printed — it costs nothing.
"""

import logging
import os
import sys
import threading

log = logging.getLogger(__name__)

DIST = "reva-ai-authz"
_PYPI = f"https://pypi.org/pypi/{DIST}/json"


def installed_version() -> str:
    """Version of the installed distribution, or "" if it cannot be determined."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version(DIST)
    except PackageNotFoundError:
        # The older private package name, or an editable/vendored install.
        try:
            return version("reva-ai")
        except Exception:  # noqa: BLE001
            return ""
    except Exception:  # noqa: BLE001
        return ""


def _parse(v: str):
    """Loose version tuple for comparison; unparseable parts sort as -1."""
    out = []
    for part in (v or "").split("."):
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits) if digits else -1)
    return tuple(out)


def _check_pypi(current: str) -> None:
    """Compare against the newest release. Never raises, never blocks boot."""
    try:
        import json
        from urllib.request import urlopen

        with urlopen(_PYPI, timeout=5) as r:
            latest = json.load(r)["info"]["version"]
    except Exception as e:  # noqa: BLE001
        log.info("[reva-sdk] version check skipped (%s)", type(e).__name__)
        return

    if not current:
        log.warning("[reva-sdk] latest on PyPI: %s", latest)
    elif _parse(latest) > _parse(current):
        log.warning("[reva-sdk] OUT OF DATE — running %s, latest on PyPI is %s. "
                    "Rebuild with a cleared layer cache.", current, latest)
    else:
        log.info("[reva-sdk] up to date (latest on PyPI: %s)", latest)


def report() -> str:
    """Log the running SDK version; check PyPI in the background. Returns it."""
    v = installed_version()
    py = ".".join(str(x) for x in sys.version_info[:3])
    if v:
        log.info("[reva-sdk] %s %s (python %s)", DIST, v, py)
    else:
        log.warning("[reva-sdk] %s NOT INSTALLED (python %s) — every hop will "
                    "fall back to direct evaluation", DIST, py)

    if os.getenv("REVA_SDK_VERSION_CHECK", "1").strip().lower() not in {
            "0", "false", "no", "off"}:
        # Background thread: a slow or blocked PyPI must never delay startup.
        threading.Thread(target=_check_pypi, args=(v,), daemon=True).start()
    return v
