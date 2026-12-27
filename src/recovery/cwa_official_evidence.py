"""Archive two official explanatory PDFs in a NEW directory, never overwrite."""
import argparse
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen
from pypdf import PdfReader


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    records = []
    for name in ('Readme', 'Instruction'):
        url = f'https://codis.cwa.gov.tw/pdf_data/{name}.pdf'
        record = dict(url=url, accessed_utc=datetime.now(timezone.utc).isoformat())
        try:
            with urlopen(url, timeout=60) as response:
                body = response.read(15_000_001)
                record.update(status=response.status, final_url=response.url)
            if len(body) > 15_000_000 or not body.startswith(b'%PDF'):
                raise ValueError('Not an acceptable PDF')
            path = args.output / f'{name}.pdf'
            with path.open('xb') as f:
                f.write(body)
            reader = PdfReader(path)
            text = '\n\n'.join(f'PAGE {i+1}\n{page.extract_text()}' for i, page in enumerate(reader.pages))
            with path.with_suffix('.txt').open('x', encoding='utf-8') as f:
                f.write(text)
            record.update(sha256=hashlib.sha256(body).hexdigest(), bytes=len(body),
                          metadata={k: str(v) for k, v in (reader.metadata or {}).items()})
        except Exception as exc:
            record['error'] = f'{type(exc).__name__}: {exc}'
        records.append(record)
        # No retry on HTTP blocks or failure; retain manifest and stop.
        if 'error' in record:
            break
        time.sleep(5)
    with (args.output / 'manifest.json').open('x', encoding='utf-8') as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
    print(json.dumps(records, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
