#!/bin/bash
# Launches the C++ tracer server with the right Python (the one lldb was
# built against — macOS system Python, not Homebrew).
cd "$(dirname "$0")"
exec xcrun python3 cpp_server.py "$@"
