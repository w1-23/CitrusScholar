#!/usr/bin/env python3
"""Validate the provider catalog and copy the same JSON into both app builds."""

import argparse
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ('web-app', 'desktop-app')


def catalog() -> str:
    source = (ROOT / 'model_providers/catalog.json').read_text(encoding='utf-8')
    providers = json.loads(source)
    seen = set()
    for provider in providers:
        identifier = provider['id']
        url = urlsplit(provider['baseUrl'])
        if not re.fullmatch(r'[a-z][a-z0-9-]*', identifier) or identifier in seen:
            raise ValueError(f'Invalid or repeated provider identifier: {identifier}')
        if (url.scheme != 'https' or not url.hostname or url.username or url.password or url.port
                or url.query or url.fragment or not url.path or url.path.endswith('/')):
            raise ValueError(f'Invalid provider base URL: {identifier}')
        if provider['protocol'] != 'openai-chat' or provider['modelDiscovery'] != 'models':
            raise ValueError(f'Unsupported adapter or discovery route: {identifier}')
        seen.add(identifier)
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    source = catalog()
    outputs = {
        ROOT / 'candidates' / target / 'src/lib/provider-catalog.json': source for target in TARGETS
    }
    outputs[ROOT / 'candidates/desktop-app/electron/provider-catalog.ts'] = (
        '/* Generated from model_providers/catalog.json. */\nexport const providers = '
        + source.strip() + ' as const;\n'
    )
    services = ROOT / 'candidates/web-api/app/services'
    outputs[services / 'catalog.json'] = source
    outputs[services / 'provider_discovery.py'] = (ROOT / 'model_providers/discovery.py').read_text(encoding='utf-8')
    for path, content in outputs.items():
        if args.check:
            if path.read_text(encoding='utf-8') != content:
                raise SystemExit(f'Catalog out of sync: {path}')
        else:
            path.write_text(content, encoding='utf-8')


if __name__ == '__main__':
    main()
