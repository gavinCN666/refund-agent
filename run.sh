#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
python -m tests.test_policy
python app.py
