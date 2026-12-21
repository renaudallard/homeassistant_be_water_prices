#!/usr/bin/env bash
# Install requirements-dev.txt under the package constraints of the Home
# Assistant release it pins, as an installation of that release resolves
# them. Unconstrained, pip takes whatever a loose requirement of Home
# Assistant allows: home-assistant-bluetooth asks for habluetooth>=4.0, and
# habluetooth 10 broke the harness's bluetooth fixture.
#
# usage: install_dev.sh [python] [pip arguments...]
#
# Run it from the checkout's top folder; python is the interpreter whose pip
# installs (default: python).
set -eu

python=${1:-python}
[ $# -gt 0 ] && shift

ha=$(sed -n 's/^homeassistant==//p' requirements-dev.txt)
case $ha in
  '' | *[!0-9.]*) echo "no homeassistant== pin in requirements-dev.txt" >&2; exit 1 ;;
esac

"$python" -m pip install --disable-pip-version-check -r requirements-dev.txt \
  -c "https://raw.githubusercontent.com/home-assistant/core/$ha/homeassistant/package_constraints.txt" \
  "$@"
