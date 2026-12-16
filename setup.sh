#!/usr/bin/env bash

if [[ ! -d ".venv" ]]; then
    python -mvenv .venv
    source .venv/bin/activate
    
    pip install --upgrade pip
    
    pip install -r requirements.txt
    
    deactivate
fi

printf "\n\n\nRun 'source ./start'\n"
