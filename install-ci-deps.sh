#!/bin/bash
# Install the Python and Ansible dependencies used by CI and reviews.
set -e

python -m pip install -U pip wheel setuptools
python -m pip install -r requirements-test.txt
cache=${CI_DEPS_CACHE:-"$HOME/.cache/ci-deps"}/ansible-collections
mkdir -p "$cache"
# Install into the cache even when the collection is already available elsewhere.
ANSIBLE_COLLECTIONS_PATH="$cache" ansible-galaxy collection install -r molecule/resources/requirements.yml -p "$cache"
