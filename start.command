#!/bin/bash
# Mac: double-click to run the CRM on this computer (needs Python 3, which macOS offers to install).
cd "$(dirname "$0")/app"
mkdir -p ../data
CRM_DB="$(cd ..; pwd)/data/crm_data.db" exec python3 crm.py
