# Sourced by the hooks: set $python to a Python 3, or stop the hook.
for python in "${PYTHON:-}" python3 python; do
    # Python 2 cannot run the checks. The python.exe of the Microsoft Store starts the store and prints nothing.
    # The probe must not read stdin: git gives the pre-push lines there.
    [ -n "$python" ] && [ "$("$python" -c 'import sys; print(sys.version_info[0])' </dev/null 2>/dev/null)" = 3 ] && break
    python=
done
[ -n "$python" ] || { echo "$(basename "$0"): no Python 3 on PATH, so the checks did not run. Set PYTHON to its path." >&2; exit 1; }
