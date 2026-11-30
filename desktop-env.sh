# Shared desktop setup, sourced by run.sh and by the installed launcher.
#
# The two must not drift. A launcher that skips the requirements check keeps
# running an old .venv, where the bridge's lyrics and local-library imports
# fail while the rest of the app still starts.

ember_ensure_venv() {
    wanted=$(cat requirements.txt mobile/backend/requirements.txt | sha256sum | cut -d' ' -f1)
    if [ ! -x .venv/bin/python ]; then
        uv venv --python /usr/bin/python3 --system-site-packages .venv || return 1
    fi
    if [ "$(cat .venv/.requirements.sha256 2>/dev/null || true)" != "$wanted" ]; then
        printf 'Ember: refreshing the Python environment for this checkout.\n' >&2
        uv pip install --python .venv/bin/python -r requirements.txt -r mobile/backend/requirements.txt || return 1
        printf '%s\n' "$wanted" > .venv/.requirements.sha256
    fi
}
